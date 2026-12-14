#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Buddy 桌面启动器。

双击桌面图标时跑的就是这个文件（由 pythonw.exe 执行，无控制台窗口）。

流程：
  1. 127.0.0.1:8765 已通 → 直接开应用窗口（服务本来就在跑）。
  2. 不通 → 先用 Edge 应用模式打开一个本地占位页（8766），页面上显示
     "正在唤醒 Buddy…"；同时后台拉起 start-buddy-stack.ps1。
     占位页轮询 /ready，服务就绪后自己跳到 http://127.0.0.1:8765。
     这样用户双击后立刻就有一个窗口，不需要对着空桌面等 40 秒。
  3. 用 Edge --app + 独立 user-data-dir：没有地址栏、没有标签栏，
     任务栏是独立的 Buddy 图标，观感等同桌面应用，且不污染日常浏览器。

为什么不用 tkinter：内置的 Python 发行版没带 tkinter（ImportError 实测）。
为什么不用 Electron / pywebview：都要额外安装运行时，而 --app 零依赖。

启动器自己退出后服务继续后台待命，下次双击秒开。
"""

from __future__ import annotations

import http.server
import json
import os
import runpy
import socket
import subprocess
import sys
import textwrap
import threading
import time
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8765
SPLASH_PORT = 8766
URL = f"http://127.0.0.1:{PORT}"
SPLASH_URL = f"http://127.0.0.1:{SPLASH_PORT}"
PS1 = os.path.join(BASE, "start-buddy-stack.ps1")   # 旧多进程方案的存量，仅日志用
# 说明：单进程方案下 launcher 自己就是服务，不再起任何 python 子进程，
# 所以这里没有 PYW / SUPERVISOR 之类的解释器路径要维护 —— 整个目录搬到哪都能跑。
# 唯一允许的子进程是 msedge（开窗口）。

# Windows 上 venv 的已知坑：解释器会设置 __PYVENV_LAUNCHER__（以及可能残留
# PYTHONPATH / PYTHONHOME / PYTHONEXECUTABLE）。这些被继承到子 Python 进程时
# 会让子进程按错误的位置找解释器/标准库，CreateProcess 直接 ERROR_ACCESS_DENIED
# (returncode 5)。实测：本 launcher 起 msedge 正常，唯独起任何 python 都 5，
# 就是这个原因。起子进程前必须把这几个变量摘掉。
_STRIP_ENV = ("PYTHONPATH", "PYTHONHOME", "PYVENV_LAUNCHER",
              "PYTHONEXECUTABLE", "PYTHONSTARTUP")


def clean_env() -> dict:
    return {k: v for k, v in os.environ.items()
            if k.upper().strip("_") not in _STRIP_ENV}
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PROFILE = os.path.join(BASE, "data", "webprofile")
LOG = os.path.join(BASE, "data", "logs", "launcher.log")
WAIT_MAX_S = 240

SPLASH_HTML = textwrap.dedent("""\
<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>Buddy</title>
<style>
  html,body{height:100%;margin:0;background:#0f1115;color:#e6e9ef;
    font:14px/1.6 "Microsoft YaHei","Segoe UI",system-ui;overflow:hidden}
  .wrap{height:100%;display:flex;flex-direction:column;align-items:center;
    justify-content:center;gap:18px}
  .dot{width:74px;height:74px;border-radius:50%;
    background:linear-gradient(135deg,#4f7cff,#7e4dff);
    box-shadow:0 0 0 0 rgba(79,124,255,.55);animation:pulse 1.7s infinite}
  @keyframes pulse{
    0%{box-shadow:0 0 0 0 rgba(79,124,255,.55);transform:scale(1)}
    70%{box-shadow:0 0 0 26px rgba(79,124,255,0);transform:scale(1.04)}
    100%{box-shadow:0 0 0 0 rgba(79,124,255,0);transform:scale(1)}}
  .title{font-size:19px;font-weight:600;letter-spacing:.5px}
  .hint{color:#8b93a4;font-size:13px;min-height:20px}
  .bar{width:220px;height:3px;border-radius:2px;background:#1e222b;overflow:hidden}
  .bar i{display:block;height:100%;width:0;border-radius:2px;
    background:linear-gradient(90deg,#4f7cff,#7e4dff);transition:width .4s}
</style></head><body>
<div class="wrap">
  <div class="dot"></div>
  <div class="title">Buddy</div>
  <div class="hint" id="hint">正在唤醒…</div>
  <div class="bar"><i id="bar"></i></div>
</div>
<script>
const t0 = Date.now();
const hint = document.getElementById('hint');
const bar  = document.getElementById('bar');
// 占位页只活几秒，不做切换按钮：按浏览器语言自动选中英
const EN = (navigator.language || '').toLowerCase().startsWith('en');
const TXT = EN
  ? {ready:'Ready, entering…', first:'First start loads the model, about 20-60 s', wait:'Still starting, please wait'}
  : {ready:'已就绪，正在进入…', first:'首次启动要加载模型，约 20-60 秒', wait:'还在启动，请稍候'};
if (EN) hint.textContent = 'Waking up…';
async function tick(){
  try{
    const r = await fetch('/ready', {cache:'no-store'});
    const d = await r.json();
    if (d.ready){ hint.textContent = TXT.ready; bar.style.width='100%';
                  setTimeout(()=>location.replace(d.url), 400); return; }
    const s = Math.floor((Date.now()-t0)/1000);
    hint.textContent = s < 60 ? TXT.first : TXT.wait;
    bar.style.width = Math.min(92, 4 + s*1.6) + '%';
  }catch(e){ /* 占位页自己也刚起来，忽略 */ }
  setTimeout(tick, 700);
}
tick();
</script></body></html>
""")


def log(msg: str) -> None:
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex(("127.0.0.1", port)) == 0


class SplashHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a) -> None:      # 静默，别往 stdout 写
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.startswith("/ready"):
            payload = json.dumps({"ready": port_open(PORT), "url": URL}).encode()
            self._send(200, payload, "application/json; charset=utf-8")
            return
        self._send(200, SPLASH_HTML.encode("utf-8"), "text/html; charset=utf-8")


def start_splash() -> http.server.ThreadingHTTPServer | None:
    """在 8766 起一个只读的占位页服务；端口被占说明有别的程序，跳过。"""
    if port_open(SPLASH_PORT):
        log(f"端口 {SPLASH_PORT} 已被占用，放弃占位页")
        return None
    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", SPLASH_PORT), SplashHandler)
    except OSError as e:
        log(f"占位页启动失败: {e}")
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"占位页已就绪 {SPLASH_URL}")
    return srv


def run_service_inprocess() -> int:
    """在本进程主线程里直接跑 run.py。

    ============ 为什么是单进程（2026-12-14 故障复盘）============
    原链路：.lnk -> pythonw(本文件) -> powershell -> cmd -> python run.py。
    一天里断两次，症状都是"占位页出来了，8765 永远不就绪"：

    1) WorkBuddy 升级内置 Python：versions\\3.13.12 目录里实际变成 3.13.14，
       site-packages 被清空，yaml/numpy 全丢，run.py 第一句 import 就炸，
       cmd 里 15s 一轮重试把日志刷到 600KB。
    2) 更要命的一条：**解释器与依赖都换对了，子进程仍然秒退 returncode=5
       (ERROR_ACCESS_DENIED)**。同一个 launcher 起 msedge 完全正常，
       唯独起任何 python.exe / pythonw.exe 一律被拒 —— 限制只落在
       "python 起 python" 这条链上（job object / 安全软件拦截）。
       清 PYTHONPATH/__PYVENV_LAUNCHER__、换 CREATE_NO_WINDOW、换
       pythonw 全试过，都是 5。

    结论：别再让 Python 去创建 Python 子进程。把服务放回当前进程跑，
    只保留"起 msedge 开窗口"这一个子进程（那条路是通的）。
    """
    sys.path.insert(0, BASE)
    os.chdir(BASE)

    # pythonw 下 sys.stdout/stderr 是 None，任何未加保护的 print() 都会抛
    # AttributeError。run.py 自己做了 reconfigure 但兜不住 None，这里补上。
    # 指向文件而不是 devnull：崩溃堆栈必须留痕，静默失败是这次故障最难查的点。
    if sys.stdout is None or sys.stderr is None:
        try:
            _sink = open(os.path.join(BASE, "data", "logs", "service.out.log"),
                         "a", encoding="utf-8", buffering=1)
            sys.stdout = sys.stdout or _sink
            sys.stderr = sys.stderr or _sink
        except OSError:
            pass

    run_py = os.path.join(BASE, "run.py")
    log("在本进程内启动 run.py")
    try:
        runpy.run_path(run_py, run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 0
        log(f"服务进程退出 code={code}")
        return code
    except Exception:
        log("服务异常:\n" + traceback.format_exc())
        return 1
    log("服务正常结束")
    return 0


def open_app(url: str) -> None:
    os.makedirs(PROFILE, exist_ok=True)
    args = [
        f"--app={url}",
        f"--user-data-dir={PROFILE}",
        "--window-size=1180,820",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=TranslateUI",
    ]
    if os.path.exists(EDGE):
        subprocess.Popen([EDGE, *args], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log(f"已用 Edge 应用模式打开 {url}")
        return
    log("未找到 Edge，改用默认浏览器")
    import webbrowser
    webbrowser.open(url)


def watch_splash_then_close(srv) -> None:
    """服务就绪后关掉占位页。

    单进程模式下 launcher 一直活着（它自己就是服务），占位页线程会跟着
    活一辈子 —— 那 8766 就永久被占，用户顺手访问会看到"正在唤醒"。
    这里起个监视线程，8765 一通就收掉。
    """
    def watch() -> None:
        for _ in range(180):
            if port_open(PORT):
                time.sleep(3)          # 留时间给页面自己 location.replace
                try:
                    srv.shutdown()
                    srv.server_close()   # shutdown 只停 accept 循环，不关 socket
                except Exception:
                    pass
                log("服务就绪，占位页已关闭")
                return
            time.sleep(1)
        log("占位页等待超时，保留（不影响服务）")

    threading.Thread(target=watch, daemon=True).start()


def main() -> int:
    log("启动器启动")          # 即使后面异常早退，也要留一行痕迹
    try:
        if port_open(PORT):
            log("服务已在运行，直接开窗")
            open_app(URL)
            return 0

        # 8766 被占用 = 另一个启动器正在唤醒服务。此时不能再起一套，
        # 也不能直接开 8765（服务还没起来，会看到错误页），只跟着开占位页。
        if port_open(SPLASH_PORT):
            log("另一个启动器正在唤醒，跟随其占位页")
            open_app(SPLASH_URL)
            return 0

        srv = start_splash()
        if srv:
            watch_splash_then_close(srv)
        open_app(SPLASH_URL if srv else URL)   # 占位页不可用时退回直开

        # 主线程跑服务。占位页由后台线程继续服务，前端 JS 发现 8765 通了
        # 会自己 location.replace 过去，所以这里不需要再等端口。
        rc = run_service_inprocess()

        if srv:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        return rc
    except Exception:
        log("启动器异常:\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
