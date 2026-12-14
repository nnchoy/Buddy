"""插件：本地文件 / 文件夹查找（严格只读）。

设计约束（用户 2026-12-14 定的范围）：
- 只要"找得到"，不读内容、不改、不删、不执行；
- 所有访问路径必须落在 permissions.read_dirs 内，越界直接拒绝，不做"警告后继续"；
- 遍历有硬上限（条目数 / 耗时 / 深度），避免一句"找一下报告"把整块磁盘翻一遍。

为什么不用 os.walk 全量递归：C:\\Users\\Admin 下面有 AppData、.workbuddy 的
Electron 缓存、各种 site-packages，动辄几十万文件。必须先剪枝再匹配，否则
一次查找要几十秒，语音链路直接超时。
"""

from __future__ import annotations

import fnmatch
import os
import re
import time
from typing import Any, Iterable

from core.models import InvokeContext, PluginError, PluginManifest

from .base import BasePlugin
from .tools import _fn

# 这些目录进去几乎必然一无所获，却能吃掉 90% 的时间
_SKIP_DIR_NAMES = {
    # AppData 是实测结论：它占了 C:\Users\Admin 一半条目却几乎不含用户资料，
    # 不跳的话一次查找要跑 4 秒，语音场景等不起。按目录名精确匹配，不误伤同名文件。
    "AppData",
    "node_modules", "__pycache__", ".git", ".svn", ".hg", ".idea", ".vscode",
    "site-packages", "dist-info", "Cache", "Code Cache", "GPUCache", "ShaderCache",
    "DawnGraphiteCache", "DawnWebGPUCache", "IndexedDB", "Local Storage",
    "Service Worker", "Crashpad", "Temp", "tmp", "cache", "logs", "Blob_storage",
    "$Recycle.Bin", "System Volume Information", "Windows", "WinSxS",
    "ProgramData", "Recovery", "PerfLogs", "packages", "Camera Roll",
    "Saved Games", "Searches", "Links", "Contacts", "Favorites",
}
# 相对路径片段命中即跳过：这些是纯缓存/依赖，不是用户资料
# AppData 整体跳过是实测结论：它占了 C:\Users\Admin 一半条目却几乎不含用户资料，
# 不跳的话一次查找要跑 4 秒，语音场景等不起。
_SKIP_PATH_PARTS = (
    os.path.join(".workbuddy", "blobs"),
    os.path.join(".workbuddy", "cache"),
    os.path.join(".workbuddy", "binaries"),
    os.path.join(".workbuddy", "app", "session"),
    os.path.join(".workbuddy", "logs"),
)

_MAX_ENTRIES = 120_000      # 单次遍历条目上限
_TIME_BUDGET_S = 8.0        # 单次遍历耗时上限
_MAX_DEPTH = 8

_EXT_ALIAS = {
    "文档": (".doc", ".docx", ".pdf", ".txt", ".md", ".rtf", ".wps"),
    "图片": (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".svg"),
    "表格": (".xls", ".xlsx", ".csv", ".tsv"),
    "视频": (".mp4", ".mov", ".mkv", ".avi", ".webm"),
    "音频": (".mp3", ".wav", ".m4a", ".flac"),
    "代码": (".py", ".js", ".ts", ".html", ".css", ".json", ".yaml", ".yml", ".sh", ".ps1"),
}


def _human_size(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
    return f"{n:.1f}GB"


def _parse_ext(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    raw = raw.strip()
    if raw in _EXT_ALIAS:
        return _EXT_ALIAS[raw]
    parts = [p.strip().lower() for p in raw.replace("，", ",").split(",") if p.strip()]
    out = []
    for p in parts:
        out.append(p if p.startswith(".") else "." + p)
    return tuple(out)


def _match_tokens(basename_lower: str, tokens: list[str]) -> int:
    """多关键词取并集：任一命中即算候选，命中越多分越高。

    为什么用并集而不是交集："我电脑上的分镜脚本"剥完会剩两个词，
    文件名里未必都有；交集会把正确答案筛掉，并集只是排序靠后。
    """
    total = 0
    for t in tokens:
        ok, score = _match_name(basename_lower, t)
        if ok:
            total += score
    return total


def _match_name(basename_lower: str, pattern: str) -> tuple[bool, int]:
    """返回 (是否匹配, 相关度)。相关度：完全相等 3 / 前缀 2 / 包含 1 / 通配 1。"""
    p = pattern.lower()
    if any(ch in p for ch in "*?[]"):
        return fnmatch.fnmatch(basename_lower, p), 1
    if basename_lower == p:
        return True, 3
    stem = os.path.splitext(basename_lower)[0]
    if stem == p:
        return True, 3
    if basename_lower.startswith(p):
        return True, 2
    if p in basename_lower:
        return True, 1
    return False, 0


def _walk(root: str, deadline: float, counter: list[int]) -> Iterable[tuple[str, int]]:
    """产出 (dirpath, depth)，边剪枝边计数；超时或超量就停。"""
    root = os.path.abspath(root)
    stack: list[tuple[str, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        if counter[0] > _MAX_ENTRIES or time.time() > deadline:
            return
        try:
            entries = list(os.scandir(cur))
        except (PermissionError, OSError):
            continue
        for e in entries:
            counter[0] += 1
            if counter[0] > _MAX_ENTRIES or time.time() > deadline:
                return
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                name = e.name
                if name in _SKIP_DIR_NAMES or name.startswith("."):
                    continue
                full = e.path
                if any(part in full for part in _SKIP_PATH_PARTS):
                    continue
                if depth + 1 <= _MAX_DEPTH:
                    stack.append((e.path, depth + 1))
            yield e.path, depth


class FileFindPlugin(BasePlugin):
    def __init__(self) -> None:
        self.tool_name = "find_files"
        self.tool_schemas = [_fn(
            "find_files",
            "在用户授权的本地目录里查找文件或文件夹，返回路径、大小、修改时间。"
            "只查位置，不读内容、不修改。用于'XX文件在哪''找一下XX'这类问题。",
            {
                "query": {"type": "string",
                          "description": "文件名关键词，可用通配符，如 分镜、*.md、报告*",
                          "_required": True},
                "root": {"type": "string",
                         "description": "可选：只在某个目录下找，如 E:\\workbuddy\\auto-motion"},
                "kind": {"type": "string", "description": "file / dir / any，默认 any"},
                "ext": {"type": "string",
                        "description": "可选扩展名过滤，如 .md 或 '文档'（支持 文档/图片/表格/视频）"},
                "days": {"type": "integer", "description": "可选：只看最近 N 天修改过的"},
                "limit": {"type": "integer", "description": "默认 20", "default": 20},
            },
        )]
        self.manifest = PluginManifest(
            plugin_id="tool.find_files", name="find_files", version="0.1.0",
            capabilities=["find_files"], description="本地文件/文件夹查找（只读）",
            permissions=["read"], supports_streaming=False, supports_cancel=False,
            timeout_s=20.0,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        args = payload.get("args") or {}
        ctx.check_cancel()
        text = self._run(args, ctx)
        ctx.check_cancel()
        return {"text": text, "tool": self.tool_name}

    # ---------- 主体 ----------
    def _run(self, args: dict[str, Any], ctx: InvokeContext) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return "没说找什么。"
        perms = ctx.permissions
        roots = list(getattr(perms, "read_dirs", []) or [])
        if not roots:
            return ("本地查找还没有授权目录。请在 config.yaml 的 "
                    "permissions.read_dirs 里加上要查的目录。")

        want_root = str(args.get("root") or "").strip()
        if want_root:
            want_root = os.path.abspath(want_root)
            if not perms.can_read(want_root):
                return f"目录 {want_root} 不在授权范围内，不能查。"

        kind = str(args.get("kind") or "any").lower()
        if kind not in ("file", "dir", "any"):
            kind = "any"
        exts = _parse_ext(args.get("ext"))
        try:
            days = int(args.get("days") or 0)
        except Exception:
            days = 0
        try:
            limit = max(1, min(int(args.get("limit") or 20), 60))
        except Exception:
            limit = 20

        scan_roots = [want_root] if want_root else roots
        tokens = [t for t in re.split(r"[\s，,、/]+", query) if t] or [query]
        deadline = time.time() + _TIME_BUDGET_S
        counter = [0]
        now = time.time()
        hits: list[tuple[int, float, str, bool, int]] = []

        for r in scan_roots:
            if not os.path.isdir(r):
                continue
            for path, _depth in _walk(r, deadline, counter):
                try:
                    is_dir = os.path.isdir(path)
                except OSError:
                    continue
                if kind == "file" and is_dir:
                    continue
                if kind == "dir" and not is_dir:
                    continue
                base = os.path.basename(path)
                score = _match_tokens(base.lower(), tokens)
                if score <= 0:
                    continue
                if exts and not is_dir:
                    if not base.lower().endswith(exts):
                        continue
                try:
                    st = os.stat(path)
                    mtime = st.st_mtime
                    size = 0 if is_dir else st.st_size
                except OSError:
                    continue
                if days and (now - mtime) > days * 86400:
                    continue
                hits.append((score, mtime, path, is_dir, size))
                if len(hits) >= 400:      # 候选够多了，先停，后面再排序截断
                    break
            if len(hits) >= 400:
                break

        elapsed = _TIME_BUDGET_S - max(0.0, deadline - time.time())
        truncated = counter[0] > _MAX_ENTRIES or time.time() > deadline
        if not hits:
            hint = "" if not truncated else "（目录太大，只扫了一部分）"
            return f"没找到匹配「{query}」的文件或文件夹{hint}。换个关键词试试，或指定 root 缩小范围。"

        hits.sort(key=lambda h: (-h[0], -h[1]))
        lines = [f"找到 {len(hits)} 项匹配「{query}」"
                 f"（扫描 {counter[0]} 个条目，{elapsed:.1f}s"
                 f"{'，已达上限提前结束' if truncated else ''}）："]
        for i, (score, mtime, path, is_dir, size) in enumerate(hits[:limit], 1):
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
            tag = "目录" if is_dir else _human_size(size)
            lines.append(f"{i}. {path}  [{tag}, {ts}]")
        if len(hits) > limit:
            lines.append(f"……另有 {len(hits) - limit} 项未列出，可加 limit 或指定 root。")
        lines.append("\n（以上仅为位置信息。要读某个文件内容，直接说文件路径。）")
        return "\n".join(lines)


def build_file_plugins() -> list[BasePlugin]:
    return [FileFindPlugin()]
