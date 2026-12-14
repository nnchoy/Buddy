#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""助手守护进程 —— 【当前未启用，保留备查】

结论先行：在多层 detached 嵌套下这个方案跑不通。
实测：由 launch-detached.py 以 DETACHED_PROCESS 启动本文件后，本文件再
Popen run.py，子进程会在同一秒退出 code=5（ERROR_ACCESS_DENIED），
连一行输出都没有。去掉 CREATE_NO_WINDOW 也一样。

所以常驻与保活改由 `C:\\Users\\Admin\\.workbuddy\\autostart\\run-voice.cmd`
（单层：直接 exec run.py）+ 登录自启（startup\\buddy-stack.vbs ->
start-buddy-stack.ps1）承担。单实例由 run.py 绑定 8765 保证。

如果以后能拿到管理员权限，最正统的保活是 Windows 计划任务
（登录时 + 每 3 分钟运行 ensure-assistant.ps1），本文件可删。

为什么不用 .cmd 做守护：
cmd 里的 `netstat | findstr` 管道在 detached / 无控制台环境下会挂住
（实测 findstr 子进程永不退出，守护循环卡死，表现为服务一直不启动），
`timeout /t` 在 stdin 被重定向时又会立即失败变成忙循环。
这些坑在 Python 里都不存在：socket 探测端口 + time.sleep 退避，行为确定。

设计要点：
  1. 端口 8765 是唯一的单实例锁。端口已被监听 = 已有实例在跑，等待而不启动，
     这从机制上杜绝"两个助手同时回答"。
  2. run.py 崩溃后等 20 秒重启，日志单文件追加，不刷屏。
  3. 本进程自身不含音频/模型逻辑，可以随时杀掉，杀掉后由启动器重新拉起。
"""
import os
import socket
import subprocess
import sys
import time
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
PY = r"C:\Users\Admin\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not os.path.exists(PY):
    PY = sys.executable

LOG_DIR = r"C:\Users\Admin\.workbuddy\autostart\logs"
os.makedirs(LOG_DIR, exist_ok=True)
LOG = os.path.join(LOG_DIR, "assistant.out.log")
ERR_LOG = os.path.join(LOG_DIR, "assistant.run.log")

APP_PORT = 8765
RETRY_S = 20
POLL_S = 30


def log(msg: str) -> None:
    # 只写文件：调用方（cmd 重定向 / detached 启动）的 stdout 去向不一致，
    # 再 print 一份会造成重复写入。
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex((host, port)) == 0


def main() -> int:
    log(f"daemon 启动 cwd={BASE} python={PY}")
    while True:
        if port_in_use(APP_PORT):
            log(f"端口 {APP_PORT} 已被占用，助手应已在运行，{POLL_S}s 后再看")
            time.sleep(POLL_S)
            continue

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        log("启动 run.py")
        try:
            with open(ERR_LOG, "ab") as ef:
                proc = subprocess.Popen(
                    [PY, "-u", "run.py"],
                    cwd=BASE, env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=ef,
                    stderr=subprocess.STDOUT,
                )
                code = proc.wait()
        except OSError as e:
            log(f"启动失败: {e}，{RETRY_S}s 后重试")
            time.sleep(RETRY_S)
            continue

        log(f"run.py 退出 code={code}，{RETRY_S}s 后重启")
        time.sleep(RETRY_S)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
