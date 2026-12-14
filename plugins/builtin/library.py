"""插件：云端资料库检索（读本地镜像）。

为什么是镜像而不是直连：WorkBuddy 资料库（workbuddy.cn/space）挂在他自己的
账号下，MCP 的鉴权只活在 WorkBuddy 进程里，Buddy 作为独立进程既拿不到 token
也没有 CLI 入口。硬接私有接口要动他的登录态，接口一变就崩，不值当。

所以分工：
- WorkBuddy 侧每天把资料库导出到 data/library-mirror/（nodes/*.md + 元数据）
- Buddy 这边只查镜像，命中后给出标题、更新时间、原始链接、正文片段

代价说清楚：延迟最多一天。要绝对最新，就点链接回 WorkBuddy 看。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from core.models import InvokeContext, PluginManifest

from .base import BasePlugin
from .tools import _fn

_KIND_LABEL = {"doc": "文档", "table": "表格", "web": "网页", "sheet": "在线表格",
               "drive": "文件", "folder": "文件夹"}
# 提问里对检索没用的词，留着反而拉低命中
_QUERY_STOP = re.compile(
    r"资料库里|资料库|知识库里|知识库|我的文档|帮我|帮忙|查一下|查下|查询|查|找一下|找找|找|"
    r"搜一下|搜搜|搜|看看|看下|看一下|有没有|有什么|什么|关于|那个|那份|那份儿|"
    r"内容|里面|里|的|吗|呢|啊|吧|了|请"
)


def _tokens(query: str) -> list[str]:
    q = _QUERY_STOP.sub(" ", query)
    q = re.sub(r"[，。？！、,.!?；;：:（）()【】\[\]\"'“”‘’\s]+", " ", q).strip()
    out: list[str] = []
    for seg in q.split():
        seg = seg.strip()
        if len(seg) < 2:
            continue
        out.append(seg)
        # 长词补 2-gram，避免"股票估值工作台"整串失配
        if len(seg) >= 4 and re.search(r"[\u4e00-\u9fa5]", seg):
            for i in range(len(seg) - 1):
                bg = seg[i:i + 2]
                if bg not in out:
                    out.append(bg)
    return out or ([query.strip()] if query.strip() else [])


def _score(text_lower: str, toks: list[str], weight: int) -> tuple[int, int]:
    """返回 (分数, 首个命中位置)。"""
    score = 0
    first = -1
    for t in toks:
        tl = t.lower()
        n = text_lower.count(tl)
        if n:
            score += weight * min(n, 5)
            p = text_lower.find(tl)
            if first < 0 or p < first:
                first = p
    return score, first


def _snippet(body: str, toks: list[str], width: int = 120) -> str:
    low = body.lower()
    pos = -1
    for t in toks:
        p = low.find(t.lower())
        if p >= 0 and (pos < 0 or p < pos):
            pos = p
    if pos < 0:
        pos = 0
    start = max(0, pos - width // 3)
    seg = body[start:start + width].replace("\n", " ").strip()
    seg = re.sub(r"\s{2,}", " ", seg)
    return ("…" if start > 0 else "") + seg + ("…" if len(body) > start + width else "")


class LibrarySearchPlugin(BasePlugin):
    def __init__(self, mirror_dir: str) -> None:
        self.mirror_dir = mirror_dir
        self.nodes_dir = os.path.join(mirror_dir, "nodes")
        self.index_path = os.path.join(mirror_dir, "index.json")
        self.tool_name = "library_search"
        self.tool_schemas = [_fn(
            "library_search",
            "检索用户的云端资料库（本地镜像）。里面有用户的人物档案、股票估值工作台、"
            "auto-motion 文档、海报图片等。用于'资料库里关于XX''我之前存的那份XX'这类问题。",
            {
                "query": {"type": "string", "description": "检索关键词", "_required": True},
                "limit": {"type": "integer", "description": "默认 8", "default": 8},
                "full": {"type": "boolean",
                         "description": "true 时返回正文前 2500 字（只在摘要不够时用）",
                         "default": False},
            },
        )]
        self.manifest = PluginManifest(
            plugin_id="tool.library_search", name="library_search", version="0.1.0",
            capabilities=["library_search"], description="云端资料库检索（本地镜像）",
            permissions=["read"], supports_streaming=False, supports_cancel=False,
            timeout_s=15.0,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        args = payload.get("args") or {}
        ctx.check_cancel()
        text = self._run(args, ctx)
        ctx.check_cancel()
        return {"text": text, "tool": self.tool_name}

    # ---------- 索引 ----------
    def _load_index(self) -> list[dict[str, Any]]:
        if os.path.isfile(self.index_path):
            try:
                with open(self.index_path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data = data.get("nodes") or []
                if isinstance(data, list):
                    return [n for n in data if isinstance(n, dict)]
            except Exception:
                pass
        return self._scan_meta()

    def _scan_meta(self) -> list[dict[str, Any]]:
        """没有 index.json 时退化扫 nodes/*.json，保证镜像刚写完就能用。"""
        out: list[dict[str, Any]] = []
        if not os.path.isdir(self.nodes_dir):
            return out
        for fn in os.listdir(self.nodes_dir):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.nodes_dir, fn), encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict) and meta.get("nodeId"):
                    out.append(meta)
            except Exception:
                continue
        return out

    def _body(self, node: dict[str, Any]) -> str:
        rel = node.get("file") or ""
        if not rel:
            return ""
        path = rel if os.path.isabs(rel) else os.path.join(self.mirror_dir, rel)
        if not os.path.isfile(path):
            return ""
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read()
        except Exception:
            return ""

    # ---------- 检索 ----------
    def _run(self, args: dict[str, Any], ctx: InvokeContext) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return "没说查什么。"
        try:
            limit = max(1, min(int(args.get("limit") or 8), 20))
        except Exception:
            limit = 8
        want_full = bool(args.get("full"))

        index = self._load_index()
        if not index:
            return ("资料库镜像还是空的（data/library-mirror 里没有节点）。"
                    "需要先跑一次同步：WorkBuddy 侧把资料库导出过来之后就能查了。")

        if query == "*":          # "资料库里都有什么" —— 列全量标题
            index.sort(key=lambda n: -float(n.get("updatedAt") or 0))
            lines = [f"资料库镜像里共 {len(index)} 个节点："]
            for i, node in enumerate(index[:40], 1):
                kind = _KIND_LABEL.get(str(node.get("kind") or ""), "文档")
                upd = ""
                try:
                    ts = float(node.get("updatedAt") or 0) / 1000.0
                    if ts > 0:
                        upd = time.strftime("%m-%d", time.localtime(ts))
                except Exception:
                    pass
                lines.append(f"{i}. 《{node.get('title') or '?'}》 {kind}"
                             + (f" · {upd}" if upd else ""))
            if len(index) > 40:
                lines.append(f"……另有 {len(index) - 40} 个未列出。")
            return "\n".join(lines)

        toks = _tokens(query)
        scored: list[tuple[int, dict[str, Any], str]] = []
        for node in index:
            title = str(node.get("title") or "")
            body = self._body(node)
            s_title, _ = _score(title.lower(), toks, 5)
            s_body, _ = _score(body[:20000].lower(), toks, 1) if body else (0, -1)
            total = s_title * 3 + s_body
            if total > 0:
                scored.append((total, node, body))

        if not scored:
            titles = "、".join(str(n.get("title") or "?")[:20] for n in index[:12])
            return (f"资料库镜像里没有匹配「{query}」的内容（共 {len(index)} 个节点）。\n"
                    f"现有节点示例：{titles}…\n换个关键词，或者说「列一下资料库里都有什么」。")

        scored.sort(key=lambda x: -x[0])
        top = scored[:limit]

        # 上次同步时间
        synced = ""
        try:
            stamp = max(float(n.get("syncedAt") or 0) for n in index) / 1000.0
            if stamp > 0:
                synced = time.strftime("%m-%d %H:%M", time.localtime(stamp))
        except Exception:
            pass

        head = f"资料库镜像命中 {len(scored)} 条（共 {len(index)} 个节点"
        head += f"，上次同步 {synced}）：" if synced else "）："
        lines = [head]
        for i, (score, node, body) in enumerate(top, 1):
            title = str(node.get("title") or "(无标题)")
            kind = _KIND_LABEL.get(str(node.get("kind") or ""), str(node.get("kind") or "文档"))
            upd = ""
            try:
                ts = float(node.get("updatedAt") or 0) / 1000.0
                if ts > 0:
                    upd = time.strftime("%Y-%m-%d", time.localtime(ts))
            except Exception:
                pass
            lines.append(f"{i}. 《{title}》 {kind}" + (f" · {upd} 更新" if upd else ""))
            if node.get("url"):
                lines.append(f"   {node['url']}")
            if want_full and body:
                lines.append("   正文：" + re.sub(r"\n{2,}", "\n", body)[:2500])
            elif body:
                lines.append("   片段：" + _snippet(body, toks))
        if not want_full:
            lines.append("\n（要某一份的正文，用 full=true 再查一次，或让用户点链接看。）")
        lines.append("（内容来自每日镜像，可能不是最新版本；链接指向原文。）")
        return "\n".join(lines)


def build_library_plugins(mirror_dir: str) -> list[BasePlugin]:
    return [LibrarySearchPlugin(mirror_dir)]
