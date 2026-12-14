"""事件总线：进程内 pub/sub，订阅者故障不影响其他订阅者。

实施方案 3.2 要求事件带完整字段并可版本化。这里额外做两件事：
1. 每个事件写 JSONL 审计日志（data/events.jsonl），便于回溯"为什么它那样回答"；
2. 分发时逐订阅者 try/except，单个订阅者崩溃不会带走核心。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from typing import Awaitable, Callable, Union

from .models import Event

logger = logging.getLogger("core.events")

Handler = Callable[[Event], Union[Awaitable[None], None]]


class EventBus:
    def __init__(self, log_path: str | None = None, ring_size: int = 500):
        self._subs: list[tuple[str | None, Handler]] = []
        self._ring: deque[dict] = deque(maxlen=ring_size)
        self._log_path = log_path
        self._lock = asyncio.Lock()
        self._count = 0
        self._error_count = 0
        if log_path:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)

    # ---------- 订阅 ----------
    def subscribe(self, handler: Handler, event_type: str | None = None):
        """event_type=None 表示订阅全部。返回取消订阅函数。"""
        entry = (event_type, handler)
        self._subs.append(entry)

        def unsubscribe() -> None:
            try:
                self._subs.remove(entry)
            except ValueError:
                pass

        return unsubscribe

    # ---------- 发布 ----------
    async def publish(self, event: Event) -> None:
        self._count += 1
        self._ring.append(event.to_dict())
        self._write_log(event)

        targets = [(et, h) for et, h in list(self._subs)
                   if et is None or et == event.event_type]
        for _et, handler in targets:
            try:
                result = handler(event)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                self._error_count += 1
                logger.exception("事件订阅者异常（已隔离）type=%s", event.event_type)

    # ---------- 观测 ----------
    def recent(self, limit: int = 50) -> list[dict]:
        return list(self._ring)[-limit:]

    def stats(self) -> dict:
        return {
            "published": self._count,
            "handler_errors": self._error_count,
            "subscribers": len(self._subs),
            "recent": len(self._ring),
        }

    def _write_log(self, event: Event) -> None:
        if not self._log_path:
            return
        try:
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
        except OSError:
            logger.debug("事件日志写入失败", exc_info=True)


class HotkeyHelper:
    """Windows 全局热键（Phase 3 的 barge-in），失败不影响主流程。"""

    MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x1, 0x2, 0x4, 0x8
    WM_HOTKEY = 0x0312

    def __init__(self, spec: str = "ctrl+alt+f9", callback: Callable[[], None] | None = None,
                 loop: asyncio.AbstractEventLoop | None = None):
        self.spec = spec
        self.callback = callback
        self.loop = loop
        self._thread: "threading.Thread | None" = None
        self._ok = False

    def _parse(self) -> tuple[int, int]:
        mods, vk = 0, 0
        for part in self.spec.lower().split("+"):
            part = part.strip()
            if part == "ctrl":
                mods |= self.MOD_CONTROL
            elif part == "alt":
                mods |= self.MOD_ALT
            elif part == "shift":
                mods |= self.MOD_SHIFT
            elif part == "win":
                mods |= self.MOD_WIN
            elif part.startswith("f") and part[1:].isdigit():
                vk = 0x70 + int(part[1:]) - 1
            elif len(part) == 1:
                vk = ord(part.upper())
        return mods, vk

    def start(self) -> bool:
        mods, vk = self._parse()
        if not vk:
            logger.warning("热键解析失败: %s", self.spec)
            return False
        try:
            import ctypes
            import threading
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            if not user32.RegisterHotKey(None, 1, mods, vk):
                logger.warning("全局热键注册失败（可能已被占用）: %s", self.spec)
                return False

            def _pump() -> None:
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                    if msg.message == self.WM_HOTKEY and self.callback:
                        try:
                            if self.loop and self.loop.is_running():
                                self.loop.call_soon_threadsafe(self.callback)
                            else:
                                self.callback()
                        except Exception:
                            logger.exception("热键回调异常")

            self._thread = threading.Thread(target=_pump, name="hotkey", daemon=True)
            self._thread.start()
            self._ok = True
            logger.info("全局热键已注册: %s", self.spec)
            return True
        except Exception:
            logger.warning("全局热键不可用（继续运行）", exc_info=True)
            return False

    @property
    def active(self) -> bool:
        return self._ok
