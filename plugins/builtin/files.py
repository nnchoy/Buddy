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


_RE_WIN_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def _clean_path(raw: str) -> str:
    """去掉模型爱加的双引号/反引号和尾部标点，再展开 ~ 与环境变量。"""
    p = (raw or "").strip().strip("\"'`").strip()
    p = p.rstrip("，。？！,.;；:：")
    p = os.path.expandvars(os.path.expanduser(p))
    return p


def _looks_like_path(q: str) -> bool:
    """判断是不是"用户直接给的路径"而不是"关键词"。

    为什么必须区分：这类查询原来会把整条 `C:\\...\\library-mirror` 当成一个
    文件名去比，而反斜杠不是分词符，于是必然 0 命中 —— 2026-12-14 实测，
    用户说"打开 C:\\...\\library-mirror"直接拿到"没找到"。
    """
    p = _clean_path(q)
    if len(p) < 3:
        return False
    if _RE_WIN_PATH.match(p):
        return True
    # 像 a\b\c 这种多段相对路径
    return "\\" in p and "/" not in p and p.count("\\") >= 1 and len(p.split("\\")) >= 3


def _bigram_hit_ratio(name: str, pattern: str) -> float:
    """相邻字对覆盖率，用来兜底中文"词序不连续"的匹配。

    中文没有空格，用户说"国际媒体Top3汇总"，文件叫"国际媒体Top3新闻汇总_2026-12-14.md"，
    严格的 substring 直接判不中（实测 0 命中）。这里按二元组算重合度，
    8/9 的字对都在，就该算相关，而不是"没找到"。
    """
    p = re.sub(r"[\s_\-—·.,，。]+", "", pattern.lower())
    if len(p) < 3:
        return 0.0
    grams = [p[i:i + 2] for i in range(len(p) - 1)]
    hit = sum(1 for g in grams if g in name)
    return hit / len(grams)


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
    # 日期/编号对不上就不是同一份：问"_2026-12"不能拿"_2026-11"顶上，
    # 这说明"没找到"是事实，该给近名建议而不是硬凑一个答案。
    digits_q = re.sub(r"\D", "", p)
    if len(digits_q) >= 4 and digits_q not in re.sub(r"\D", "", basename_lower):
        return False, 0
    # 中文词序不连续兜底：70% 相邻字对命中就算相关，排序上低于精确命中。
    if _bigram_hit_ratio(basename_lower, p) >= 0.7:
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
    def _describe_path(self, raw: str, perms) -> str:
        """给了一条真实存在的路径：直接回答它是什么，顺带指路该用哪个工具。

        返回 "" 表示路径不存在，交给调用方退化成关键词搜索。
        """
        ap = os.path.abspath(_clean_path(raw))
        if not perms.can_read(ap):
            return f"{ap} 不在授权范围内（permissions.read_dirs），不能访问。"
        if os.path.isdir(ap):
            try:
                n = len(os.listdir(ap))
            except OSError as e:
                return f"目录 {ap} 打不开：{e}"
            try:
                ts = time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(os.stat(ap).st_mtime))
            except OSError:
                ts = "未知"
            return (f"{ap} 是目录，存在，修改于 {ts}，直接子项约 {n} 个。\n"
                    f"要看里面有什么，用 list_dir(path=…)；要读其中某个文件，"
                    f"用 read_local_file(path=…)。")
        if os.path.isfile(ap):
            st = os.stat(ap)
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
            return (f"{ap} 是文件，{_human_size(st.st_size)}，修改于 {ts}。\n"
                    f"要读内容，用 read_local_file(path=…)。")
        return ""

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
            want_root = os.path.abspath(_clean_path(want_root))
            if not perms.can_read(want_root):
                return f"目录 {want_root} 不在授权范围内，不能查。"

        # 用户直接甩路径过来时，先按路径回答，别再拿它当关键词空扫一遍。
        if _looks_like_path(query):
            described = self._describe_path(query, perms)
            if described:
                return described
            # 路径不存在：退化为"拿末段当关键词"
            ap = os.path.abspath(_clean_path(query))
            tail = os.path.basename(ap.rstrip("\\/"))
            parent = os.path.dirname(ap)
            if len(tail) >= 2:
                query = tail
                if not want_root and os.path.isdir(parent) and perms.can_read(parent):
                    want_root = parent   # 后面 scan_roots 会自动只扫这个父目录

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
        near: list[tuple[float, str]] = []   # 0 命中时留几个"最像的"，避免干巴巴一句没找到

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
                    if len(near) < 200:
                        r = max((_bigram_hit_ratio(base.lower(), t) for t in tokens),
                                default=0.0)
                        if r >= 0.45:
                            near.append((r, path))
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
            if near:
                near.sort(key=lambda x: -x[0])
                picked: list[tuple[float, str]] = []
                for r, p_ in near:
                    if all(p_ != q for _r, q in picked):
                        picked.append((r, p_))
                    if len(picked) >= 3:
                        break
                lines = [f"没找到完全匹配「{query}」的，最接近的是："]
                for i, (r, p_) in enumerate(picked, 1):
                    lines.append(f"{i}. {p_}（相似 {int(r * 100)}%）")
                lines.append("其中某个就是你要的话直接用；都不像就换个关键词。")
                return "\n".join(lines) + hint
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
        readable = next((p for (_sc, _mt, p, d, _sz) in hits
                         if not d and p.lower().endswith(tuple(_TEXT_EXT))), None)
        if readable:
            lines.append(f"\n（以上仅为位置信息。要读内容，下一步直接调用 "
                         f'read_local_file(path="{readable}")，不要再用 find_files 重搜。）')
        else:
            lines.append("\n（以上仅为位置信息。要读某个文件内容，用 read_local_file。）")
        return "\n".join(lines)


_TEXT_EXT = {
    ".md", ".markdown", ".txt", ".text", ".json", ".yaml", ".yml", ".csv", ".tsv",
    ".log", ".ini", ".cfg", ".conf", ".toml", ".xml", ".html", ".htm", ".css",
    ".js", ".ts", ".py", ".pyw", ".ps1", ".bat", ".cmd", ".vbs", ".sql", ".sh",
    ".srt", ".ass", ".vtt", ".tex", ".rst",
}
_MAX_READ_BYTES = 1_000_000     # 超过 1MB 不整篇塞给模型


def _decode_text(raw: bytes) -> tuple[str, str]:
    """按 UTF-8 → GB18030 顺序试，最后用替换符兜底，保证永不抛异常。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(有替换)"


class ListDirPlugin(BasePlugin):
    """列某个目录的直接子项。

    为什么单独做一个工具：find_files 的定位是"查名字找位置"，返回的是命中的
    路径；用户说"打开这个文件夹"要的是"里面有什么"。两者语义不同，之前只有
    前者，模型只能拿 read_page 硬试本地路径，白烧轮次（2026-12-14 实测）。
    """

    def __init__(self) -> None:
        self.tool_name = "list_dir"
        self.tool_schemas = [_fn(
            "list_dir",
            "列出某个本地目录的直接子项（名称、类型、大小、修改时间，目录优先）。"
            "用于'打开XX文件夹''XX目录里有什么''列一下XX'。只读，不递归太深。",
            {
                "path": {"type": "string", "description": "要列的目录绝对路径",
                          "_required": True},
                "limit": {"type": "integer", "description": "默认 60", "default": 60},
                "all": {"type": "boolean",
                        "description": "是否包含隐藏项（默认不含，. 开头跳过）",
                        "default": False},
            },
        )]
        self.manifest = PluginManifest(
            plugin_id="tool.list_dir", name="list_dir", version="0.1.0",
            capabilities=["list_dir"], description="本地目录列举（只读）",
            permissions=["read"], supports_streaming=False, supports_cancel=False,
            timeout_s=15.0,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        args = payload.get("args") or {}
        ctx.check_cancel()
        text = self._run(args, ctx)
        ctx.check_cancel()
        return {"text": text, "tool": self.tool_name}

    def _run(self, args: dict[str, Any], ctx: InvokeContext) -> str:
        perms = ctx.permissions
        raw = str(args.get("path") or "").strip()
        if not raw:
            roots = list(getattr(perms, "read_dirs", []) or [])
            if not roots:
                return ("还没有授权目录，请在 config.yaml 的 permissions.read_dirs "
                        "里加上要访问的目录。")
            return "没说列哪个目录。已授权的根目录有：" + "；".join(roots)
        ap = os.path.abspath(_clean_path(raw))
        if not perms.can_read(ap):
            return f"目录 {ap} 不在授权范围内（permissions.read_dirs），不能列出。"
        if not os.path.exists(ap):
            return f"目录 {ap} 不存在。"
        if not os.path.isdir(ap):
            return (f"{ap} 是文件不是目录。列目录用 list_dir，读文件用 "
                    f"read_local_file。")
        try:
            limit = max(1, min(int(args.get("limit") or 60), 200))
        except Exception:
            limit = 60
        show_all = bool(args.get("all"))
        try:
            entries = list(os.scandir(ap))
        except OSError as e:
            return f"目录 {ap} 打不开：{e}"

        rows: list[tuple[int, str, str, str, int]] = []
        hidden = 0
        for e in entries:
            if not show_all and e.name.startswith("."):
                hidden += 1
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
            tag = "目录" if is_dir else _human_size(st.st_size)
            rows.append((0 if is_dir else 1, e.name, tag, ts,
                         0 if is_dir else st.st_size))

        rows.sort(key=lambda r: (r[0], r[1].lower()))
        shown = rows[:limit]
        lines = [f"{ap} 里有 {len(rows)} 项"
                 f"{f'（已略过 {hidden} 个隐藏项）' if hidden else ''}"
                 f"{f'，下面列前 {len(shown)} 项：' if len(rows) > len(shown) else '：'}"]
        for i, (_kind, name, tag, ts, _size) in enumerate(shown, 1):
            lines.append(f"{i}. {name}  [{tag}, {ts}]")
        if len(rows) > len(shown):
            lines.append(f"……另有 {len(rows) - len(shown)} 项未列出，可加 limit。")
        lines.append(f"\n（路径前缀：{ap}\\）要读其中某个文件，用 read_local_file。")
        return "\n".join(lines)


class ReadLocalFilePlugin(BasePlugin):
    """读本地文本文件内容（只读、有体积和字符上限）。

    和 read_page 的区别：read_page 只能取 http(s)。之前模型想"打开"本地文件
    只能拿 read_page 硬试，必然拿到"无效的网址"，然后重试到轮次超限。
    """

    def __init__(self) -> None:
        self.tool_name = "read_local_file"
        self.tool_schemas = [_fn(
            "read_local_file",
            "读取本地文本文件的内容（md/txt/json/yaml/csv/代码/字幕等），"
            "默认最多返回 3000 字。只读，不能改。二进制文件会被拒绝。",
            {
                "path": {"type": "string", "description": "文件绝对路径",
                          "_required": True},
                "max_chars": {"type": "integer",
                              "description": "最多返回多少字，默认 3000，上限 8000",
                              "default": 3000},
                "start": {"type": "integer",
                          "description": "从第几个字符开始（用于接着读），默认 0",
                          "default": 0},
            },
        )]
        self.manifest = PluginManifest(
            plugin_id="tool.read_local_file", name="read_local_file", version="0.1.0",
            capabilities=["read_local_file"], description="本地文本文件读取（只读）",
            permissions=["read"], supports_streaming=False, supports_cancel=False,
            timeout_s=15.0,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        args = payload.get("args") or {}
        ctx.check_cancel()
        text = self._run(args, ctx)
        ctx.check_cancel()
        return {"text": text, "tool": self.tool_name}

    def _run(self, args: dict[str, Any], ctx: InvokeContext) -> str:
        perms = ctx.permissions
        raw = str(args.get("path") or "").strip()
        if not raw:
            return "没说读哪个文件。"
        ap = os.path.abspath(_clean_path(raw))
        if not perms.can_read(ap):
            return f"{ap} 不在授权范围内（permissions.read_dirs），不能读。"
        if os.path.isdir(ap):
            return f"{ap} 是目录，列目录请用 list_dir。"
        if not os.path.isfile(ap):
            return f"文件 {ap} 不存在。"
        try:
            size = os.path.getsize(ap)
        except OSError as e:
            return f"读不到 {ap}：{e}"
        if size > _MAX_READ_BYTES:
            return (f"{ap} 有 {_human_size(size)}，超过 {_human_size(_MAX_READ_BYTES)} 的读取上限，"
                    f"不整篇返回。可以指定更小的文件，或用 start 分段读。")
        ext = os.path.splitext(ap)[1].lower()
        try:
            with open(ap, "rb") as fh:
                raw_bytes = fh.read()
        except OSError as e:
            return f"读不到 {ap}：{e}"
        if b"\x00" in raw_bytes[:4096]:
            return f"{ap} 像是二进制文件（含空字节），不当文本读。"
        if ext and ext not in _TEXT_EXT and b"\x00" in raw_bytes[:4096]:
            return f"{ap}（{ext}）不是支持的文本类型。"
        text, enc = _decode_text(raw_bytes)
        try:
            start = max(0, int(args.get("start") or 0))
        except Exception:
            start = 0
        try:
            max_chars = max(200, min(int(args.get("max_chars") or 3000), 8000))
        except Exception:
            max_chars = 3000
        total = len(text)
        piece = text[start:start + max_chars]
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.stat(ap).st_mtime))
        head = (f"【{os.path.basename(ap)}】{_human_size(size)}，修改于 {ts}，"
                f"编码 {enc}，全文 {total} 字，本次返回第 {start + 1}"
                f"–{start + len(piece)} 字：")
        if start + len(piece) < total:
            head += f"\n……后面还有 {total - start - len(piece)} 字，可加 start={start + len(piece)} 接着读。"
        return head + "\n\n" + piece


def build_file_plugins() -> list[BasePlugin]:
    return [FileFindPlugin(), ListDirPlugin(), ReadLocalFilePlugin()]
