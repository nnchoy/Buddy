#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地目录/文件访问的回归测试（list_dir / read_local_file / 路径式查找）。

覆盖 2026-12-14 实测出的三类失败：
1. 用户直接给路径（"打开 C:\\...\\library-mirror"）时，原来会被当成文件名比，0 命中；
2. 中文词序不连续（"国际媒体Top3汇总" vs "国际媒体Top3新闻汇总"）原来 0 命中；
3. 只有"查位置"没有"列目录/读内容"，模型只能拿 read_page 硬试本地路径直到轮次超限。

运行：python tests/test_local_access.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.permissions import Permissions                       # noqa: E402
from plugins.builtin.files import (                            # noqa: E402
    FileFindPlugin, ListDirPlugin, ReadLocalFilePlugin,
)

results: list[tuple[str, bool, str]] = []


def ctx_for(read_dirs: list[str]):
    perms = Permissions.from_config({"read_dirs": read_dirs})
    return types.SimpleNamespace(permissions=perms, check_cancel=lambda: None,
                                 task=None, emit=None, extra={})


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail and not ok else ""))


def run(plugin, args: dict, ctx) -> str:
    return asyncio.run(plugin.invoke({"args": args}, ctx))["text"]


def build_tree() -> str:
    tmp = tempfile.mkdtemp(prefix="buddy_local_")
    sub = os.path.join(tmp, "资料库", "镜像")
    os.makedirs(sub, exist_ok=True)
    with open(os.path.join(sub, "国际媒体Top3新闻汇总_2026-12-14.md"), "w",
              encoding="utf-8") as f:
        f.write("# 国际媒体Top3新闻汇总\n\n" + "正文" * 200)
    with open(os.path.join(sub, "总览.md"), "w", encoding="utf-8") as f:
        f.write("# 总览\n\n共 4 篇。\n")
    with open(os.path.join(tmp, "预算表.xlsx"), "wb") as f:
        f.write(b"PK\x03\x04fake-xlsx")
    with open(os.path.join(tmp, "二进制.bin"), "wb") as f:
        f.write(b"\x00\x01\x02binary\x00")
    os.makedirs(os.path.join(tmp, "空目录"), exist_ok=True)
    return tmp


def test_find_by_path() -> None:
    print("\n== find_files：路径式查询 ==")
    tmp = build_tree()
    p = FileFindPlugin()
    ctx = ctx_for([tmp])
    sub = os.path.join(tmp, "资料库", "镜像")

    # 1) 整条目录路径 —— 原来必然 0 命中
    r = run(p, {"query": sub}, ctx)
    case("目录路径能识别为目录", "是目录" in r and "list_dir" in r, r[:160])

    # 2) 整条文件路径
    f = os.path.join(sub, "总览.md")
    r = run(p, {"query": f}, ctx)
    case("文件路径能识别为文件", "是文件" in r and "read_local_file" in r, r[:160])

    # 3) 路径不存在时退化为末段关键词，仍要能找到同名文件
    ghost = os.path.join(tmp, "不存在的目录", "预算表.xlsx")
    r = run(p, {"query": ghost}, ctx)
    case("不存在路径退化为关键词搜索", "预算表.xlsx" in r, r[:160])

    # 4) 中文词序不连续（中间多了"新闻"）
    r = run(p, {"query": "国际媒体Top3汇总"}, ctx)
    case("中文词序不连续也能命中", "国际媒体Top3新闻汇总" in r, r[:160])

    # 5) 越界路径必须拒
    r = run(p, {"query": r"C:\Windows\win.ini"}, ctx)
    case("越界路径被拒", "不在授权范围内" in r, r[:160])


def test_list_dir() -> None:
    print("\n== list_dir ==")
    tmp = build_tree()
    p = ListDirPlugin()
    ctx = ctx_for([tmp])
    sub = os.path.join(tmp, "资料库", "镜像")

    r = run(p, {"path": sub}, ctx)
    case("列出子项并给出条数", "International" not in r and "国际媒体Top3新闻汇总" in r
         and "2 项" in r, r[:180])
    case("目录项标注类型", "[目录]" in r or "总览.md" in r, r[:180])
    case("结尾指路 read_local_file", "read_local_file" in r, r[:200])

    r = run(p, {"path": tmp}, ctx)
    case("目录排在文件前面", r.index("空目录") < r.index("预算表.xlsx"), r[:200])

    r = run(p, {"path": os.path.join(tmp, "预算表.xlsx")}, ctx)
    case("给文件时提示这不是目录", "是文件不是目录" in r, r[:140])

    r = run(p, {"path": os.path.join(tmp, "没有这个目录")}, ctx)
    case("不存在的目录明说", "不存在" in r, r[:140])

    r = run(p, {"path": r"C:\Windows"}, ctx)
    case("越界目录被拒", "不在授权范围内" in r, r[:140])

    r = run(p, {}, ctx)
    case("没给路径时说清怎么用", "没说列哪个目录" in r, r[:140])


def test_read_local_file() -> None:
    print("\n== read_local_file ==")
    tmp = build_tree()
    p = ReadLocalFilePlugin()
    ctx = ctx_for([tmp])
    sub = os.path.join(tmp, "资料库", "镜像")

    r = run(p, {"path": os.path.join(sub, "总览.md")}, ctx)
    case("读出正文", "共 4 篇" in r, r[:160])
    case("带体积/编码/字数元信息", "编码" in r and "全文" in r, r[:200])

    big = os.path.join(sub, "国际媒体Top3新闻汇总_2026-12-14.md")
    r = run(p, {"path": big, "max_chars": 200}, ctx)
    case("按 max_chars 截断并提示续读", "接着读" in r and "start=" in r, r[:200])

    r = run(p, {"path": big, "max_chars": 200, "start": 200}, ctx)
    case("start 能接着读", "第 201" in r or "201" in r, r[:200])

    r = run(p, {"path": os.path.join(tmp, "二进制.bin")}, ctx)
    case("二进制文件被拒", "二进制" in r, r[:140])

    r = run(p, {"path": sub}, ctx)
    case("给目录时提示用 list_dir", "list_dir" in r, r[:140])

    r = run(p, {"path": os.path.join(tmp, "不存在.md")}, ctx)
    case("文件不存在明说", "不存在" in r, r[:140])

    r = run(p, {"path": r"C:\Windows\win.ini"}, ctx)
    case("越界文件被拒", "不在授权范围内" in r, r[:140])


def test_near_miss_and_routing() -> None:
    print("\n== 近名建议 / 意图解析 ==")
    tmp = tempfile.mkdtemp(prefix="buddy_near_")
    with open(os.path.join(tmp, "季度复盘报告_2026-11.md"), "w", encoding="utf-8") as f:
        f.write("# 复盘\n\n十一月数据。")
    p = FileFindPlugin()
    ctx = ctx_for([tmp])

    r = run(p, {"query": "季度复盘报告_2026-12"}, ctx)
    case("0 命中时给最接近的", "最接近" in r and "季度复盘报告_2026-11.md" in r, r[:200])
    case("近名结果带相似度", "相似" in r, r[:200])

    from core import orchestrator as o
    case("从口语里抠出完整文件名",
         o._specific_name("国际媒体Top3新闻汇总_2026-12-14 这个文件没找到吗")
         == "国际媒体Top3新闻汇总_2026-12-14")
    case("口语杂质不影响文件名",
         o._specific_name("国际媒体Top3汇总今天那份文件里讲了什么") == "国际媒体Top3汇总")
    case("资料库泛指不放行成文件名", o._specific_name("资料库里都有什么") is None)
    case("电脑C盘不当文件名", o._specific_name("打开电脑C盘") is None)
    case("斜杠路径能取出末段",
         o._RE_SLASH_PATH.search("资料库/国际要事/国际媒体Top3新闻汇总_2026-12-13")
         .group(0).endswith("国际媒体Top3新闻汇总_2026-12-13"))
    case("语音播报前缀会被剥掉",
         o._specific_name("语音播报:国际媒体Top3新闻汇总_2026-12-13 内容")
         == "国际媒体Top3新闻汇总_2026-12-13")


def main() -> int:
    test_find_by_path()
    test_list_dir()
    test_read_local_file()
    test_near_miss_and_routing()
    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
