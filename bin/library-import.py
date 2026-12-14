"""把 WorkBuddy 导出的资料库节点批量落进本地镜像。

分工：WorkBuddy 侧负责"调 MCP 拿 download_url + 元数据"，本脚本负责
"下载、转纯文本、写镜像、重建索引"。这样自动化里不用写下载逻辑。

清单格式（JSON 数组）：
    [{"nodeId": "...", "title": "...", "kind": "doc", "url": "https://www.workbuddy.cn/space/d/...",
      "spaceId": "...", "updatedAt": 1791552500881, "download_url": "https://..."}]

用法：
    python bin/library-import.py data/library-import.json
"""

from __future__ import annotations

import html as html_mod
import importlib.util
import io
import json
import os
import re
import sys
import zipfile
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _default_mirror() -> str:
    """和 library-sync.py 保持同一套兜底顺序，避免两边指向不同目录。"""
    env = os.environ.get("BUDDY_LIBRARY_MIRROR")
    if env:
        return env
    try:
        import yaml
        with open(os.path.join(BASE, "config.yaml"), encoding="utf-8") as f:
            d = (yaml.safe_load(f) or {}).get("library", {}) or {}
        m = str(d.get("mirror_dir") or "").strip()
        if m:
            return m if os.path.isabs(m) else os.path.join(BASE, m)
    except Exception:
        pass
    return os.path.join(BASE, "data", "library-mirror")


MIRROR = _default_mirror()


def _load_sync_module():
    path = os.path.join(BASE, "bin", "library-sync.py")
    spec = importlib.util.spec_from_file_location("library_sync", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _download(url: str, timeout: int = 90) -> bytes:
    req = Request(url, headers={"User-Agent": "Buddy/0.1 (+local mirror sync)"})
    with urlopen(req, timeout=timeout) as r:
        return r.read()


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?is)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", raw)
    text = html_mod.unescape(text)
    text = re.sub(r"[ \t\u00a0]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _from_zip(blob: bytes) -> tuple[str, str]:
    """返回 (正文字符串, 后缀)。取压缩包里最大的 .md。"""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        mds = [n for n in z.namelist() if n.lower().endswith((".md", ".txt", ".html"))]
        if not mds:
            return "", ""
        name = max(mds, key=lambda n: z.getinfo(n).file_size)
        data = z.read(name).decode("utf-8", "replace")
        if name.lower().endswith(".html"):
            data = _html_to_text(data)
        return data, os.path.splitext(name)[1].lower()


def _guess_kind_from_url(url: str) -> str:
    ext = os.path.splitext(unquote(urlparse(url).path))[0]
    ext = os.path.splitext(unquote(urlparse(url).path))[1].lower()
    if ext in (".html", ".htm"):
        return "web"
    return "doc"


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python bin/library-import.py <清单.json>", file=sys.stderr)
        return 2
    manifest_path = sys.argv[1]
    with open(manifest_path, encoding="utf-8") as f:
        items = json.load(f)
    if not isinstance(items, list):
        items = [items]

    sync = _load_sync_module()
    os.makedirs(os.path.join(MIRROR, "nodes"), exist_ok=True)
    ok = fail = 0

    for it in items:
        node_id = str(it.get("nodeId") or "").strip()
        url = str(it.get("download_url") or "").strip()
        if not node_id or not url:
            print(f"[skip] 缺字段: {it.get('title') or node_id}")
            fail += 1
            continue
        try:
            blob = _download(url)
        except Exception as e:
            print(f"[fail] {it.get('title')}: 下载失败 {type(e).__name__}: {e}")
            fail += 1
            continue

        head = blob[:4]
        if head.startswith(b"PK"):
            body, suffix = _from_zip(blob)
            if not body:
                print(f"[fail] {it.get('title')}: 压缩包里没有可读文档")
                fail += 1
                continue
        elif head[:1] in (b"<",) or b"<html" in blob[:400].lower():
            body = _html_to_text(blob.decode("utf-8", "replace"))
            suffix = ".html"
        else:
            body = blob.decode("utf-8", "replace")
            suffix = ".md"

        if not body.strip():
            print(f"[fail] {it.get('title')}: 正文为空")
            fail += 1
            continue

        ns = type("A", (), {})()
        ns.mirror = MIRROR
        ns.node_id = node_id
        ns.title = str(it.get("title") or node_id)
        kind = it.get("kind") or _guess_kind_from_url(url)
        ns.kind = "web" if suffix == ".html" else kind
        ns.space_id = str(it.get("spaceId") or "")
        ns.url = str(it.get("url") or "")
        ns.updated_at = int(it.get("updatedAt") or 0)
        ns.body_file = ""
        ns.body_stdin = False
        ns.body = body
        if sync.cmd_put(ns) == 0:
            ok += 1
        else:
            fail += 1

    print(f"\n导入完成：成功 {ok}，失败 {fail}")
    sync.cmd_rebuild(type("A", (), {"mirror": MIRROR})())
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
