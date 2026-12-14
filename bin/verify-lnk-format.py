#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按 MS-SHLLINK 规范把生成的 .lnk 解析回来做自检。

本机安全策略禁掉了 COM / ShellExecute，没法用系统 API 验证快捷方式，
所以退一步：把文件当二进制读回，逐字段对照规范检查自洽性。
能查出的问题：头部长度、flags 与 StringData 是否对应、LinkInfo 各偏移、
字符串长度是否与实际正文一致等。

用法：python bin/verify-lnk-format.py
"""
import os
import struct
import sys

LNK = os.path.join(os.path.expanduser("~"), "Desktop", "Buddy.lnk")

FLAG_NAMES = {
    0x00000002: "HasLinkInfo",
    0x00000004: "HasName",
    0x00000008: "HasRelativePath",
    0x00000010: "HasWorkingDir",
    0x00000020: "HasArguments",
    0x00000040: "HasIconLocation",
    0x00000080: "IsUnicode",
}


def main() -> int:
    if not os.path.exists(LNK):
        print("找不到快捷方式:", LNK)
        return 1

    data = open(LNK, "rb").read()
    print(f"文件: {LNK}\n大小: {len(data)} 字节")

    problems: list[str] = []

    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != 0x4C:
        problems.append(f"HeaderSize 应为 0x4C，实际 0x{header_size:X}")
    clsid = data[4:20].hex().upper()
    if clsid != "0114020000000000C000000000000046":
        problems.append(f"CLSID 不对: {clsid}")

    flags = struct.unpack_from("<I", data, 20)[0]
    names = [n for bit, n in FLAG_NAMES.items() if flags & bit]
    print(f"HeaderSize: 0x{header_size:X}   LinkFlags: 0x{flags:08X} -> {', '.join(names)}")

    pos = 0x4C

    # ---------------- LinkInfo ----------------
    if flags & 0x02:
        li_size, li_hdr, li_flags = struct.unpack_from("<III", data, pos)
        vol_off, base_off, cnrl_off, suffix_off = struct.unpack_from("<IIII", data, pos + 12)
        print(f"LinkInfo: size={li_size} header={li_hdr} flags=0x{li_flags:X} "
              f"vol@{vol_off} base@{base_off} cnrl@{cnrl_off} suffix@{suffix_off}")
        if li_hdr != 0x1C:
            problems.append(f"LinkInfoHeaderSize 应为 0x1C，实际 0x{li_hdr:X}")
        if not (li_size <= len(data) - pos):
            problems.append("LinkInfo 尺寸越界")
        base_abs = pos + base_off
        raw = data[base_abs:data.index(b"\x00", base_abs)]
        print(f"  LocalBasePath: {raw.decode('mbcs', errors='replace')}")
        if not os.path.exists(raw.decode("mbcs", errors="replace")):
            problems.append("LocalBasePath 指向的文件不存在")
        pos += li_size

    # ---------------- StringData（顺序固定） ----------------
    order = [(0x04, "NAME_STRING"), (0x08, "RELATIVE_PATH"), (0x10, "WORKING_DIR"),
             (0x20, "COMMAND_LINE_ARGUMENTS"), (0x40, "ICON_LOCATION")]
    unicode_mode = bool(flags & 0x80)
    for bit, label in order:
        if not (flags & bit):
            continue
        count = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        if unicode_mode:
            text = data[pos:pos + count * 2].decode("utf-16-le").rstrip("\x00")
            pos += count * 2
        else:
            text = data[pos:pos + count].decode("mbcs", errors="replace").rstrip("\x00")
            pos += count
        print(f"{label}: {text!r} ({count} 单位)")
        if label == "ICON_LOCATION" and not os.path.exists(text):
            problems.append("ICON_LOCATION 指向的图标不存在")

    # ---------------- ExtraData 终止符 ----------------
    if pos + 4 <= len(data):
        terminal = struct.unpack_from("<I", data, pos)[0]
        if terminal != 0:
            problems.append(f"ExtraData 终止符应为 0，实际 {terminal}")
        pos += 4
    if pos != len(data):
        problems.append(f"解析到 {pos} 字节，文件 {len(data)} 字节，存在未解释的尾巴")

    print()
    if problems:
        print("发现问题：")
        for p in problems:
            print("  -", p)
        return 1
    print("结构自检通过：头部/偏移/字符串长度全部自洽")
    return 0


if __name__ == "__main__":
    sys.exit(main())
