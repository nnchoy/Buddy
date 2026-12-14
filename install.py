#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Buddy 安装脚本 —— 把应用"装"到桌面。

做的事情：
  1. 前置自检（启动器、图标、配置、模型、参考音、Python 运行时）
  2. 在桌面创建 Buddy 快捷方式（图标 + 无控制台启动）
  3. 按需处理开机自启：
       --autostart off（默认）→ 移除登录自启，改成双击才启动，省显存
       --autostart on         → 保留/恢复登录自启，开机就待命

卸载：python install.py --uninstall

设计取舍：不做 exe 打包。模型 464MB、还要连 llama-server 和 GPT-SoVITS，
打成单文件 exe 只会又慢又容易误报毒；保持"目录即安装"，想改哪一层就改哪一层，
这是"紧密整装"和"方便调整"之间更实际的平衡。
"""
from __future__ import annotations

import os
import shutil
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "bin"))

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
STARTUP = os.path.join(os.path.expanduser("~"),
                       "AppData", "Roaming", "Microsoft", "Windows",
                       "Start Menu", "Programs", "Startup")
AUTOSTART_VBS = os.path.join(STARTUP, "buddy-stack.vbs")
AUTOSTART_BACKUP = os.path.join(BASE, "data", "backup", "buddy-stack.vbs")

REQUIRED = [
    ("Python 运行时", PYTHONW),
    ("启动器", os.path.join(BASE, "bin", "buddy-launcher.pyw")),
    ("应用图标", os.path.join(BASE, "assets", "buddy.ico")),
    ("配置文件", os.path.join(BASE, "config.yaml")),
    ("Whisper 模型", os.path.join(BASE, "assets", "models", "whisper", "model.bin")),
    ("参考音频", os.path.join(BASE, "assets", "voice", "ref_s2.wav")),
]


def ok(msg: str) -> None:
    print(f"  [ok]   {msg}")


def bad(msg: str) -> None:
    print(f"  [缺失] {msg}")


def check() -> bool:
    print("1) 前置检查")
    all_ok = True
    for label, path in REQUIRED:
        if os.path.exists(path):
            ok(f"{label}: {path}")
        else:
            bad(f"{label}: {path}")
            all_ok = False
    return all_ok


def set_autostart(enable: bool) -> None:
    print(f"2) 开机自启：{'开启（登录即待命）' if enable else '关闭（双击才启动）'}")
    if enable:
        if os.path.exists(AUTOSTART_BACKUP) and not os.path.exists(AUTOSTART_VBS):
            os.makedirs(STARTUP, exist_ok=True)
            shutil.copy2(AUTOSTART_BACKUP, AUTOSTART_VBS)
            ok("已从备份恢复登录自启")
        elif os.path.exists(AUTOSTART_VBS):
            ok("登录自启已存在，保持不动")
        else:
            bad("找不到自启脚本备份，无法开启（可手动运行 start-buddy-stack.ps1 验证）")
    else:
        if os.path.exists(AUTOSTART_VBS):
            os.makedirs(os.path.dirname(AUTOSTART_BACKUP), exist_ok=True)
            shutil.copy2(AUTOSTART_VBS, AUTOSTART_BACKUP)
            os.remove(AUTOSTART_VBS)
            ok(f"已移除登录自启（备份在 {AUTOSTART_BACKUP}）")
        else:
            ok("本来就没有登录自启")


def install_shortcut() -> bool:
    """用系统 COM（WScript.Shell）创建快捷方式。

    不要再用 bin/make-shortcut.py 手写 .lnk：缺少 LinkTargetIDList 的快捷方式
    会被 shell 拒绝执行（ShellExecute 返回 1155 “没有应用程序与此操作的指定文件有关联”），
    双击没反应。dialog 型 VBS 已经禁掉 Echo，不会弹窗阻塞。
    """
    print("3) 桌面快捷方式")
    vbs = os.path.join(BASE, "bin", "fix-shortcut.vbs")
    if not os.path.exists(vbs):
        bad(f"缺少 {vbs}")
        return False
    lnk = os.path.join(os.path.expanduser("~"), "Desktop", "Buddy.lnk")
    before = os.path.getmtime(lnk) if os.path.exists(lnk) else 0
    os.startfile(vbs)                      # 走 shell 关联，等价于双击
    for _ in range(40):
        time.sleep(0.25)
        if os.path.exists(lnk) and os.path.getmtime(lnk) > before:
            size = os.path.getsize(lnk)
            # 系统生成的快捷方式带 ItemIDList，明显大于手写的 600 字节
            if size > 1000:
                ok(f"快捷方式已创建: {lnk} ({size} bytes)")
                return True
            bad(f"快捷方式异常偏小（{size} bytes），可能又被写成了无 ItemIDList 版本")
            return False
    bad("等待快捷方式生成超时")
    return False


def uninstall() -> int:
    print("卸载 Buddy 桌面入口（不会删除你的对话数据和配置）")
    sys.argv = [sys.argv[0], "--remove"]
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "make_shortcut", os.path.join(BASE, "bin", "make-shortcut.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main()

    if os.path.exists(AUTOSTART_VBS):
        os.makedirs(os.path.dirname(AUTOSTART_BACKUP), exist_ok=True)
        shutil.copy2(AUTOSTART_VBS, AUTOSTART_BACKUP)
        os.remove(AUTOSTART_VBS)
        print("  已移除登录自启")
    print("\n完成。应用目录和 data/ 里的数据都还在，重装直接再跑一次 install.py。")
    return 0


def main() -> int:
    if "--uninstall" in sys.argv:
        return uninstall()

    mode = "off"
    for i, a in enumerate(sys.argv):
        if a == "--autostart" and i + 1 < len(sys.argv):
            mode = sys.argv[i + 1].lower()
    enable = mode in ("on", "1", "true", "yes")

    print(f"Buddy 安装程序\n应用目录: {BASE}\n")
    healthy = check()
    print()
    set_autostart(enable)
    print()
    made = install_shortcut()

    print("\n" + "=" * 52)
    if healthy and made:
        print("安装完成。")
        print("  双击桌面「Buddy」图标即可打开：")
        print("    - 首次启动约 20-60 秒（要加载模型），窗口里会显示进度")
        print("    - 进入界面后点右上角「开始语音对话」才开麦")
        print("    - 右上角「退出」会停掉服务；直接关窗口则服务继续待命")
        return 0
    print("安装未完成，请先解决上面标记为 [缺失] 的项。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
