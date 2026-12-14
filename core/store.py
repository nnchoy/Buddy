"""本地存储（SQLite）：会话、轮次、消息。

只做事实保存，不做业务判断。所有写操作走单连接 + 线程锁，
读放大时再考虑连接池（单机没必要）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any

from .models import Turn, new_id

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    title      TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS turns (
    turn_id    TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    idx        INTEGER NOT NULL,
    task_id    TEXT,
    user_text  TEXT,
    assistant_text TEXT,
    origin     TEXT,
    status     TEXT,
    created_at REAL,
    metrics    TEXT
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, idx);
CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    turn_id    TEXT,
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, created_at);
"""


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    # ---------- 会话 ----------
    def ensure_session(self, session_id: str | None = None, title: str = "") -> str:
        session_id = session_id or new_id("sess")
        now = time.time()
        cur = self._conn.execute("SELECT session_id FROM sessions WHERE session_id=?", (session_id,))
        if cur.fetchone() is None:
            self._conn.execute(
                "INSERT INTO sessions(session_id,title,created_at,updated_at) VALUES(?,?,?,?)",
                (session_id, title or "默认会话", now, now))
        self._conn.commit()
        return session_id

    def touch_session(self, session_id: str) -> None:
        self._conn.execute("UPDATE sessions SET updated_at=? WHERE session_id=?",
                           (time.time(), session_id))
        self._conn.commit()

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]

    # ---------- 轮次 ----------
    def next_turn_index(self, session_id: str) -> int:
        cur = self._conn.execute(
            "SELECT COALESCE(MAX(idx), -1) FROM turns WHERE session_id=?", (session_id,))
        return int(cur.fetchone()[0]) + 1

    def create_turn(self, session_id: str, user_text: str, origin: str = "text",
                    task_id: str = "") -> Turn:
        turn = Turn(session_id=session_id, index=self.next_turn_index(session_id),
                    user_text=user_text, origin=origin, task_id=task_id)
        self.save_turn(turn)
        self.add_message(session_id, "user", user_text, turn.turn_id)
        return turn

    def save_turn(self, turn: Turn) -> None:
        self._conn.execute(
            """INSERT INTO turns(turn_id,session_id,idx,task_id,user_text,assistant_text,
                                 origin,status,created_at,metrics)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(turn_id) DO UPDATE SET
                 assistant_text=excluded.assistant_text,
                 status=excluded.status, metrics=excluded.metrics""",
            (turn.turn_id, turn.session_id, turn.index, turn.task_id, turn.user_text,
             turn.assistant_text, turn.origin, turn.status, turn.created_at,
             json.dumps(turn.metrics, ensure_ascii=False)))
        self._conn.commit()

    def finish_turn(self, turn: Turn, status: str) -> None:
        turn.status = status
        self.save_turn(turn)

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        cur = self._conn.execute("SELECT * FROM turns WHERE turn_id=?", (turn_id,))
        row = cur.fetchone()
        return dict(row) if row else None

    def list_turns(self, session_id: str, limit: int = 30) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT * FROM turns WHERE session_id=? ORDER BY idx DESC LIMIT ?",
            (session_id, limit))
        return [dict(r) for r in reversed(cur.fetchall())]

    # ---------- 消息 / 上下文 ----------
    def add_message(self, session_id: str, role: str, content: str,
                    turn_id: str = "") -> None:
        self._conn.execute(
            "INSERT INTO messages(message_id,session_id,turn_id,role,content,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (new_id("msg"), session_id, turn_id, role, content, time.time()))
        self._conn.commit()

    def recent_messages(self, session_id: str, max_chars: int = 4000) -> list[dict[str, str]]:
        """按字符预算从新到旧取历史，返回时间正序。

        字符预算只是 token 预算的粗代理——中文约 1 字 ≈ 1 token，
        够用且不需要额外 tokenizer。
        """
        cur = self._conn.execute(
            "SELECT role, content FROM messages WHERE session_id=? ORDER BY created_at DESC",
            (session_id,))
        picked: list[dict[str, str]] = []
        used = 0
        for row in cur.fetchall():
            content = row["content"] or ""
            if used + len(content) > max_chars and picked:
                break
            picked.append({"role": row["role"], "content": content})
            used += len(content)
        return list(reversed(picked))
