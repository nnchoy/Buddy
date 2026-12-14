"""资料库镜像管理：把 WorkBuddy 导出的节点整理成可检索的本地镜像。

分工（不要搞混）：
- **导出**（调 space-library MCP、拿正文）只能由 WorkBuddy 侧完成，Buddy 没凭证；
- **落盘后的整理**归这里：校验元数据、重建 index.json、统计、清孤儿。

用法：
    python bin/library-sync.py put --node-id ID --title "标题" --kind doc \
        --url https://... --updated-at 1791552500881 --body-file tmp.md
    python bin/library-sync.py rebuild
    python bin/library-sync.py stats
    python bin/library-sync.py prune          # 删掉正文缺失的索引条目
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _default_mirror() -> str:
    """镜像位置三级兜底：环境变量 → config.yaml → 老默认目录。

    必须和 Buddy 读的是同一处，否则会出现"同步成功但查不到"这种最难查的故障。
    """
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


DEFAULT_MIRROR = _default_mirror()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _paths(mirror: str) -> tuple[str, str, str]:
    return mirror, os.path.join(mirror, "nodes"), os.path.join(mirror, "index.json")


def _read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def cmd_put(args) -> int:
    mirror, nodes, index_path = _paths(args.mirror)
    os.makedirs(nodes, exist_ok=True)

    node_id = (args.node_id or "").strip()
    if not node_id:
        print("缺少 --node-id", file=sys.stderr)
        return 2

    body = ""
    if getattr(args, "body", ""):
        body = args.body
    elif args.body_file:
        with open(args.body_file, encoding="utf-8", errors="replace") as f:
            body = f.read()
    elif args.body_stdin:
        body = sys.stdin.read()
    if not body.strip():
        print("正文为空，跳过（避免把空壳写进索引）", file=sys.stderr)
        return 3

    md_name = f"nodes/{node_id}.md"
    with open(os.path.join(mirror, md_name), "w", encoding="utf-8") as f:
        f.write(body)

    meta = {
        "nodeId": node_id,
        "title": (args.title or node_id).strip().replace("\n", " ")[:200],
        "kind": (args.kind or "doc").strip(),
        "spaceId": (args.space_id or "").strip(),
        "url": (args.url or "").strip(),
        "updatedAt": int(args.updated_at or 0),
        "file": md_name,
        "chars": len(body),
        "syncedAt": _now_ms(),
    }
    _write_json(os.path.join(nodes, f"{node_id}.json"), meta)
    print(f"ok {node_id} {meta['title'][:40]} ({meta['chars']} 字)")
    return 0


def _write_overview(mirror: str, items: list[dict]) -> None:
    """额外产出一份人可读的总览。index.json 是给程序看的，这份是给人和模型看的。"""
    total = sum(int(n.get("chars") or 0) for n in items)
    lines = [
        "# 资料库镜像总览",
        "",
        f"- 节点数：{len(items)}",
        f"- 正文总量：{total / 1000:.1f} 千字",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime())}",
        "",
        "> 由 WorkBuddy 每晚 22:00 从云端资料库同步。这里的正文只是快照，",
        "> 需要看最新版请点每条的原文链接。",
        "",
        "| 标题 | 类型 | 字数 | 内容更新时间 | 原文 |",
        "|---|---|---|---|---|",
    ]
    for n in items:
        ts = int(n.get("updatedAt") or 0) / 1000
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"
        url = n.get("url") or ""
        link = f"[打开]({url})" if url.startswith("http") else "—"
        title = str(n.get("title") or n.get("nodeId")).replace("|", "\\|")
        lines.append(f"| {title} | {n.get('kind') or '?'} | {int(n.get('chars') or 0)} "
                     f"| {when} | {link} |")
    lines += ["", "## 怎么用", "",
              "- 问 Buddy「资料库里关于 XX 有什么」，它会检索这里的标题和正文。",
              "- 每个节点的全文在 `nodes/<nodeId>.md`，可直接打开阅读。",
              "- 镜像不覆盖图片和网盘文件（导出不了正文）。", ""]
    with open(os.path.join(mirror, "总览.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def cmd_rebuild(args) -> int:
    mirror, nodes, index_path = _paths(args.mirror)
    if not os.path.isdir(nodes):
        print(f"没有 {nodes}，先跑同步")
        return 1

    items: list[dict] = []
    bad = 0
    for fn in sorted(os.listdir(nodes)):
        if not fn.endswith(".json"):
            continue
        p = os.path.join(nodes, fn)
        try:
            meta = _read_json(p)
        except Exception as e:
            print(f"[skip] {fn}: {e}")
            bad += 1
            continue
        if not isinstance(meta, dict) or not meta.get("nodeId"):
            bad += 1
            continue
        body_path = os.path.join(mirror, meta.get("file") or "")
        if not os.path.isfile(body_path):
            print(f"[skip] {fn}: 正文缺失")
            bad += 1
            continue
        if not meta.get("syncedAt"):
            meta["syncedAt"] = int(os.path.getmtime(body_path) * 1000)
        items.append(meta)

    items.sort(key=lambda n: -int(n.get("updatedAt") or 0))
    _write_json(index_path, {"version": 1, "builtAt": _now_ms(), "nodes": items})
    _write_overview(mirror, items)
    print(f"index.json 重建完成：{len(items)} 个节点"
          + (f"，跳过 {bad} 个异常" if bad else ""))
    return 0


def cmd_stats(args) -> int:
    mirror, nodes, index_path = _paths(args.mirror)
    index = _read_json(index_path) if os.path.isfile(index_path) else {"nodes": []}
    items = index.get("nodes") or []
    if not items:
        print("镜像为空")
        return 1
    total = sum(int(n.get("chars") or 0) for n in items)
    newest = max(int(n.get("updatedAt") or 0) for n in items) / 1000
    synced = max(int(n.get("syncedAt") or 0) for n in items) / 1000
    print(f"节点 {len(items)} 个，正文 {total / 1000:.1f} 千字")
    print(f"内容最新更新时间 {time.strftime('%Y-%m-%d %H:%M', time.localtime(newest))}")
    print(f"上次同步 {time.strftime('%Y-%m-%d %H:%M', time.localtime(synced))}")
    kinds: dict[str, int] = {}
    for n in items:
        kinds[str(n.get("kind") or "?")] = kinds.get(str(n.get("kind") or "?"), 0) + 1
    print("类型分布：" + "，".join(f"{k} {v}" for k, v in sorted(kinds.items())))
    return 0


def cmd_prune(args) -> int:
    mirror, nodes, index_path = _paths(args.mirror)
    if not os.path.isdir(nodes):
        return 1
    removed = 0
    for fn in os.listdir(nodes):
        p = os.path.join(nodes, fn)
        if fn.endswith(".json"):
            try:
                meta = _read_json(p)
                body = os.path.join(mirror, meta.get("file") or "")
                if not os.path.isfile(body):
                    os.remove(p)
                    removed += 1
            except Exception:
                pass
        elif fn.endswith(".md"):
            stem = fn[:-3]
            if not os.path.isfile(os.path.join(nodes, stem + ".json")) \
                    and args.drop_orphan_md:
                os.remove(p)
                removed += 1
    print(f"清理 {removed} 个孤儿文件")
    return cmd_rebuild(args)


def main() -> int:
    ap = argparse.ArgumentParser(description="资料库镜像管理")
    ap.add_argument("--mirror", default=DEFAULT_MIRROR)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("put", help="写入/覆盖一个节点")
    p.add_argument("--node-id", required=True)
    p.add_argument("--title", default="")
    p.add_argument("--kind", default="doc")
    p.add_argument("--space-id", default="")
    p.add_argument("--url", default="")
    p.add_argument("--updated-at", type=int, default=0)
    p.add_argument("--body-file", default="")
    p.add_argument("--body-stdin", action="store_true")
    p.set_defaults(func=cmd_put)

    sub.add_parser("rebuild", help="重建 index.json").set_defaults(func=cmd_rebuild)
    sub.add_parser("stats", help="统计").set_defaults(func=cmd_stats)
    q = sub.add_parser("prune", help="清理孤儿")
    q.add_argument("--drop-orphan-md", action="store_true")
    q.set_defaults(func=cmd_prune)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
