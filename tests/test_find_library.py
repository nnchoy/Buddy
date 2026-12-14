#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""资料库镜像与本地文件查找的回归测试。

覆盖三件容易回归的事：
1. 越界路径必须被拒（这是权限红线，不能靠"提醒"）；
2. 多关键词要取并集，否则"我电脑上的分镜脚本"这种口语提不出有效词；
3. 资料库镜像为空时必须明说没同步，不能编内容。

运行：python tests/test_find_library.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.permissions import Permissions          # noqa: E402
from plugins.builtin.files import FileFindPlugin  # noqa: E402
from plugins.builtin.library import LibrarySearchPlugin  # noqa: E402

results: list[tuple[str, bool, str]] = []


def ctx_for(read_dirs: list[str]):
    perms = Permissions.from_config({"read_dirs": read_dirs})
    return types.SimpleNamespace(permissions=perms, check_cancel=lambda: None,
                                 task=None, emit=None, extra={})


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail and not ok else ""))


def test_find_files() -> None:
    print("\n== find_files ==")
    tmp = tempfile.mkdtemp(prefix="buddy_find_")
    sub = os.path.join(tmp, "项目", "docs")
    os.makedirs(sub, exist_ok=True)
    for fn in ("分镜脚本-第一版.md", "预算表.xlsx", "random.txt"):
        with open(os.path.join(sub, fn), "w", encoding="utf-8") as f:
            f.write("x" * 10)
    os.makedirs(os.path.join(tmp, "分镜脚本归档"), exist_ok=True)

    plugin = FileFindPlugin()
    ctx = ctx_for([tmp])

    r = asyncio.run(plugin.invoke({"args": {"query": "分镜", "limit": 10}}, ctx))["text"]
    case("子串能命中文件", "分镜脚本-第一版.md" in r, r[:120])
    case("子串能命中目录", "分镜脚本归档" in r, r[:120])

    # 多关键词并集：两个词只有第一个存在于文件名里，也要能出结果
    r = asyncio.run(plugin.invoke({"args": {"query": "我电脑上的 分镜脚本", "limit": 10}}, ctx))["text"]
    case("多关键词取并集", "分镜脚本-第一版.md" in r, r[:150])

    r = asyncio.run(plugin.invoke({"args": {"query": "*.xlsx", "limit": 10}}, ctx))["text"]
    case("通配符过滤", "预算表.xlsx" in r and "random.txt" not in r, r[:150])

    r = asyncio.run(plugin.invoke({"args": {"query": "项目", "kind": "dir", "limit": 10}}, ctx))["text"]
    case("kind=dir 只返回目录", "项目" in r and "random.txt" not in r, r[:150])

    # 权限红线：授权 tmp 之外的一切都要拒
    r = asyncio.run(plugin.invoke(
        {"args": {"query": "win.ini", "root": r"C:\Windows"}}, ctx))["text"]
    case("越界目录被拒", "不在授权范围内" in r, r[:120])

    r = asyncio.run(plugin.invoke({"args": {"query": "x"}}, ctx_for([])))["text"]
    case("无授权时明说没授权", "还没有授权目录" in r, r[:120])

    r = asyncio.run(plugin.invoke({"args": {"query": "绝不可能存在的名字zzz"}}, ctx))["text"]
    case("无结果时给换词建议", "没找到" in r and "换个关键词" in r, r[:120])


def test_library() -> None:
    print("\n== library_search ==")
    # 1) 空镜像
    empty = tempfile.mkdtemp(prefix="buddy_lib_empty_")
    p = LibrarySearchPlugin(empty)
    ctx = ctx_for([])
    r = asyncio.run(p.invoke({"args": {"query": "人物档案"}}, ctx))["text"]
    case("空镜像明说没同步", "还是空的" in r, r[:120])

    # 2) 造一个两节点镜像
    mirror = tempfile.mkdtemp(prefix="buddy_lib_")
    nodes = os.path.join(mirror, "nodes")
    os.makedirs(nodes, exist_ok=True)

    def put(node_id: str, title: str, body: str, updated: int) -> None:
        with open(os.path.join(nodes, f"{node_id}.md"), "w", encoding="utf-8") as f:
            f.write(body)
        import json
        with open(os.path.join(nodes, f"{node_id}.json"), "w", encoding="utf-8") as f:
            json.dump({"nodeId": node_id, "title": title, "kind": "doc",
                       "url": f"https://example/{node_id}", "updatedAt": updated,
                       "file": f"nodes/{node_id}.md", "chars": len(body),
                       "syncedAt": 1797206000000}, f, ensure_ascii=False)

    put("n1", "01_人物档案与灵感库.md",
        "# 人物档案\n\n这是我的外置记忆，记录基本画像、核心矛盾、灵感库。", 1791735599206)
    put("n2", "02_股票估值工作台_说明.md",
        "# 估值说明\n\n重资产用 P/B 法，轻资产用 P/E 法，每股净资产取最近一期财报。", 1791735700000)

    p = LibrarySearchPlugin(mirror)
    r = asyncio.run(p.invoke({"args": {"query": "人物档案"}}, ctx))["text"]
    case("按标题命中并给出链接", "人物档案" in r and "https://example/n1" in r, r[:200])
    case("结果带片段", "片段" in r or "外置记忆" in r, r[:200])

    r = asyncio.run(p.invoke({"args": {"query": "净资产 P/B"}}, ctx))["text"]
    case("正文关键词命中", "股票估值" in r, r[:200])

    r = asyncio.run(p.invoke({"args": {"query": "*"}}, ctx))["text"]
    case("星号列全量", "共 2 个节点" in r, r[:150])

    r = asyncio.run(p.invoke({"args": {"query": "量子计算取暖器"}}, ctx))["text"]
    case("无命中时给现有标题", "没有匹配" in r and "人物档案" in r, r[:150])

    r = asyncio.run(p.invoke({"args": {"query": "人物档案", "full": True}}, ctx))["text"]
    case("full=true 返回正文", "外置记忆" in r and "正文" in r, r[:150])


def main() -> int:
    test_find_files()
    test_library()
    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
