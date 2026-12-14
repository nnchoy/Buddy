#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""验证桌面快捷方式可用：真的执行一次 .lnk，确认它拉起了启动器。

因为这台机器上 COM 和 csc 都被安全策略禁掉，无法用 WScript.Shell 读取
快捷方式做静态校验，只能实际执行来验证——这是最直接的证据。

执行后会把这次新开的 Edge 应用窗口关掉，不在桌面上留垃圾。
"""
import ctypes
import os
import subprocess
import sys
import time

LNK = os.path.join(os.path.expanduser("~"), "Desktop", "Buddy.lnk")
LAUNCH_LOG = r"C:\Users\Admin\personal-ai\data\logs\launcher.log"

SW_SHOWNORMAL = 1


def app_pids() -> set[int]:
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
         "Where-Object { $_.CommandLine -match '--app=' } | "
         "ForEach-Object { $_.ProcessId }"],
        capture_output=True, text=True, timeout=25)
    return {int(x) for x in out.stdout.split() if x.strip().isdigit()}


def main() -> int:
    if not os.path.exists(LNK):
        print("快捷方式不存在:", LNK)
        return 1

    before = app_pids()
    log_lines_before = 0
    if os.path.exists(LAUNCH_LOG):
        with open(LAUNCH_LOG, encoding="utf-8", errors="replace") as f:
            log_lines_before = len(f.readlines())

    # ShellExecuteW 等价于在资源管理器里双击
    rc = ctypes.windll.shell32.ShellExecuteW(None, "open", LNK, None, None, SW_SHOWNORMAL)
    print(f"ShellExecuteW 返回 {rc}（>32 表示成功）")
    if rc <= 32:
        print("快捷方式执行失败")
        return 1

    time.sleep(9)
    after = app_pids()
    new = after - before

    with open(LAUNCH_LOG, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    new_logs = [l.strip() for l in lines[log_lines_before:]]

    print("启动器新日志:", new_logs if new_logs else "(无)")
    print("新开的 Edge 应用窗口:", sorted(new) if new else "(无)")

    ok = bool(new_logs) and any("已在运行" in l or "打开" in l for l in new_logs)
    print("快捷方式可用" if ok else "未能确认快捷方式已拉起启动器")

    for pid in new:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=15)
        print(f"已关闭测试窗口 PID {pid}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
