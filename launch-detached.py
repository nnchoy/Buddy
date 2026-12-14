#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""以完全分离的方式启动助手 watchdog。

为什么需要这个文件：
在工具/终端会话里直接启动 python 或 cmd，子进程会挂在父进程的作业对象上，
父会话一结束，助手就被一起杀掉 —— 表现为"刚启动时能用，过一会儿就没了"。
DETACHED_PROCESS + BREAKAWAY_FROM_JOB 让 watchdog 脱离作业对象独立存活，
之后由它的 :loop 保活，崩溃自动重启。
"""
import os
import subprocess
import sys

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

BASE = r"C:\Users\Admin\.workbuddy\autostart"
CMD = os.path.join(BASE, "run-voice.cmd")
PY = r"C:\Users\Admin\.workbuddy\binaries\python\versions\3.13.12\python.exe"
ASSISTANT_DIR = r"C:\Users\Admin\personal-ai"

LOG_DIR = os.path.join(BASE, "logs")
if not os.path.isdir(LOG_DIR):
    os.makedirs(LOG_DIR)


def _popen(cmdline: list[str], flags: int, cwd: str = BASE) -> subprocess.Popen:
    return subprocess.Popen(
        cmdline, cwd=cwd, creationflags=flags,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True,
    )


def main() -> int:
    # CREATE_NO_WINDOW 与 DETACHED_PROCESS 同时用会导致子进程
    # 启动即失败（Windows ERROR_ACCESS_DENIED, exit code 5）。二选一。
    base_flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    # 直接拉起 daemon.py，不经 cmd：少一层壳，也就没有 cmd 侧管道的坑。
    target = [PY, "-u", "daemon.py"]
    try:
        proc = _popen(target, base_flags | CREATE_BREAKAWAY_FROM_JOB, ASSISTANT_DIR)
    except OSError:
        # 当前作业对象不允许 breakaway，退化为纯 detached（通常也够用）
        proc = _popen(target, base_flags, ASSISTANT_DIR)
    print(f"daemon 已分离启动，PID={proc.pid}")
    print(f"  守护: {os.path.join(ASSISTANT_DIR, 'daemon.py')}")
    print(f"  日志: {os.path.join(LOG_DIR, 'assistant.out.log')}")
    print(f"  服务: http://127.0.0.1:8765")
    return 0


if __name__ == "__main__":
    sys.exit(main())
