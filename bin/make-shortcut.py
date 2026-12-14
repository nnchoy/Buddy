#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""创建桌面快捷方式（纯 Python 手写 .lnk，不依赖 pywin32 / COM）。

!! 已弃用（2026-12-13）!!
实测这种"无 LinkTargetIDList"的 .lnk 会被 shell 直接拒绝：双击返回 1155
“没有应用程序与此操作的指定文件有关联”，等于点了没反应。结构自检能过，
但 Explorer / ShellExecute 不认。真正能用的做法是让系统自己写 —— 见
bin/fix-shortcut.vbs（WScript.Shell COM），install.py 已改为调用它。
本文件保留仅作结构参考与 --remove 用。

为什么要自己拼二进制：本机的安全策略禁掉了 COM 实例化和 csc/Add-Type，
winshell / pywin32 也没装。ShellLink 结构是公开且稳定的，直接按规范写即可。

生成的快捷方式：
    目标      pythonw.exe（无控制台）
    参数      bin\\buddy-launcher.pyw
    工作目录  应用根目录
    图标      assets\\buddy.ico
    显示名    Buddy

用法：
    python bin/make-shortcut.py            # 建桌面快捷方式
    python bin/make-shortcut.py --remove   # 删除
"""
from __future__ import annotations

import os
import struct
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def _pythonw() -> str:
    """当前解释器同目录的 pythonw.exe（无控制台）；找不到就退回 sys.executable。

    不写死路径：谁装的依赖、哪个 venv，就用那个环境跑 —— 目录搬走也能用。
    必须优先 pythonw：launcher 自己无控制台，控制台子进程会被系统拒绝
    （returncode 5 / ERROR_ACCESS_DENIED，实测过）。
    """
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


PYTHONW = _pythonw()
LAUNCHER = os.path.join(BASE, "bin", "buddy-launcher.pyw")
ICON = os.path.join(BASE, "assets", "buddy.ico")

DESKTOP_CANDIDATES = [
    os.path.join(os.path.expanduser("~"), "Desktop"),
    os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop"),
]


def desktop_dir() -> str:
    for d in DESKTOP_CANDIDATES:
        if os.path.isdir(d):
            return d
    raise SystemExit("找不到桌面目录")


def u16(s: str) -> bytes:
    """Unicode StringData 条目：2 字节字符数（含结尾 null）+ UTF-16LE 正文。"""
    data = s.encode("utf-16-le") + b"\x00\x00"
    return struct.pack("<H", len(data) // 2) + data


def ansi_z(s: str) -> bytes:
    return s.encode("mbcs", errors="replace") + b"\x00"


def build_lnk(target: str, arguments: str, workdir: str, icon: str, name: str,
              icon_index: int = 0) -> bytes:
    """按 MS-SHLLINK 规范拼一个最小但完整的快捷方式。

    包含：ShellLinkHeader + LinkInfo(LocalBasePath) + 5 个 StringData。
    刻意不含 LinkTargetIDList（LinkInfo 已足以定位目标），这样不用去
    构造 Shell Item ID 那种容易出错的结构。
    """
    # ---------------- Header (76 bytes) ----------------
    HAS_LINK_INFO = 0x00000002
    HAS_NAME = 0x00000004
    HAS_RELATIVE_PATH = 0x00000008
    HAS_WORKING_DIR = 0x00000010
    HAS_ARGUMENTS = 0x00000020
    HAS_ICON_LOCATION = 0x00000040
    IS_UNICODE = 0x00000080
    flags = (HAS_LINK_INFO | HAS_NAME | HAS_RELATIVE_PATH | HAS_WORKING_DIR
             | HAS_ARGUMENTS | HAS_ICON_LOCATION | IS_UNICODE)

    clsid = bytes.fromhex("0114020000000000C000000000000046")
    header = struct.pack("<I", 0x4C) + clsid
    header += struct.pack("<I", flags)
    header += struct.pack("<I", 0x00000020)        # FILE_ATTRIBUTE_ARCHIVE
    header += struct.pack("<QQQ", 0, 0, 0)         # creation/access/write FILETIME
    header += struct.pack("<I", 0)                 # file size
    header += struct.pack("<I", icon_index)
    header += struct.pack("<I", 1)                 # SW_SHOWNORMAL
    header += struct.pack("<H", 0)                 # hotkey
    header += struct.pack("<H", 0)                 # reserved
    header += struct.pack("<I", 0)                 # reserved2
    header += struct.pack("<I", 0)                 # reserved3
    assert len(header) == 0x4C, len(header)

    # ---------------- LinkInfo ----------------
    volume_label = ansi_z("")
    base_path = ansi_z(target)
    suffix = ansi_z("")

    header_size = 0x1C
    volume_id_size = 0x10 + len(volume_label)
    volume_id_offset = header_size
    base_path_offset = volume_id_offset + volume_id_size
    common_suffix_offset = base_path_offset + len(base_path)
    link_info_size = common_suffix_offset + len(suffix)

    volume_id = struct.pack("<I", volume_id_size)
    volume_id += struct.pack("<I", 3)              # DRIVE_FIXED
    volume_id += struct.pack("<I", 0)              # serial
    volume_id += struct.pack("<I", 0x10)           # label offset
    volume_id += volume_label

    link_info_payload = (
        struct.pack("<I", link_info_size)
        + struct.pack("<I", header_size)
        + struct.pack("<I", 0x1)                   # VolumeIDAndLocalBasePath
        + struct.pack("<I", volume_id_offset)
        + struct.pack("<I", base_path_offset)
        + struct.pack("<I", 0)                     # CommonNetworkRelativeLinkOffset
        + struct.pack("<I", common_suffix_offset)
        + volume_id + base_path + suffix
    )

    # ---------------- StringData（顺序固定） ----------------
    string_data = u16(name) + u16(target) + u16(workdir) + u16(arguments) + u16(icon)

    # ---------------- ExtraData 结束符 ----------------
    terminal = struct.pack("<I", 0)

    return header + link_info_payload + string_data + terminal


def main() -> int:
    target_path = os.path.join(desktop_dir(), "Buddy.lnk")
    if "--remove" in sys.argv:
        if os.path.exists(target_path):
            os.remove(target_path)
            print(f"已删除 {target_path}")
        else:
            print("桌面快捷方式本来就不存在")
        return 0

    missing = [p for p in (PYTHONW, LAUNCHER, ICON) if not os.path.exists(p)]
    if missing:
        print("缺少文件，无法创建：")
        for m in missing:
            print("  -", m)
        return 1

    blob = build_lnk(
        target=PYTHONW,
        arguments=f'"{LAUNCHER}"',
        workdir=BASE,
        icon=ICON,
        name="Buddy",
    )
    with open(target_path, "wb") as f:
        f.write(blob)
    print(f"已创建 {target_path}  ({len(blob)} bytes)")
    print(f"  目标: {PYTHONW}")
    print(f"  参数: {LAUNCHER}")
    print(f"  图标: {ICON}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
