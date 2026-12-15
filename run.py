#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地私人 AI 助手 —— 启动入口。

用法：
    python run.py                 # 真实模型 + 语音闭环
    python run.py --mock          # 不接模型，用模拟插件验证骨架
    python run.py --no-voice      # 只开文字对话与 API
    python run.py --port 8766
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

# 后台重定向时 Windows 控制台默认 GBK，日志里的非 GBK 字符会直接抛异常
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import yaml  # noqa: E402

logger = logging.getLogger("buddy")


def setup_logging(log_dir: str, verbose: bool = False) -> None:
    os.makedirs(log_dir, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
                            "%H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    root.addHandler(console)

    file_handler = logging.FileHandler(os.path.join(log_dir, "buddy.log"),
                                       encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


def load_config(path: str) -> dict:
    """读配置，并把其中的相对路径解析成相对应用根目录的绝对路径。

    这样 config.yaml 不再绑死 C:\\Users\\Admin\\...：整个目录拷到别处、
    或换个用户名，只要 assets/ 跟着走就还能用。
    """
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    def resolve(p):
        if not isinstance(p, str) or not p.strip():
            return p
        return p if os.path.isabs(p) else os.path.normpath(os.path.join(BASE_DIR, p))

    asr = cfg.setdefault("asr", {})
    if asr.get("model_dir"):
        asr["model_dir"] = resolve(asr["model_dir"])
    tts = cfg.setdefault("tts", {})
    if tts.get("ref_audio"):
        tts["ref_audio"] = resolve(tts["ref_audio"])
    return cfg


async def build_and_run(args) -> None:
    from adapters.asr_whisper import WhisperAdapter
    from adapters.llm_llama import LlamaAdapter
    from adapters.tts_local import TTSAdapter
    from audio.io import MicCapture, Player, describe_default_devices
    from core.api import ApiServer
    from core.events import EventBus, HotkeyHelper
    from core.models import Event
    from core.orchestrator import Orchestrator
    from core.permissions import Permissions
    from core.plugins import PluginRegistry
    from core.store import Store
    from plugins.builtin.llm_local import LocalLLMPlugin
    from plugins.builtin.mock import MockLLMPlugin, MockToolPlugin
    from plugins.builtin.tools import build_search_plugins
    from voice.loop import VoiceLoop

    cfg = load_config(args.config)
    if args.port:
        cfg.setdefault("server", {})["port"] = args.port

    data_dir = os.path.join(BASE_DIR, "data")
    store = Store(os.path.join(data_dir, "buddy.db"))
    bus = EventBus(log_path=os.path.join(data_dir, "events.jsonl"))
    registry = PluginRegistry()
    permissions = Permissions.from_config(cfg.get("permissions"))

    # ---------- 能力装配 ----------
    llm_cfg = cfg.get("llm", {})
    llm_adapter = LlamaAdapter(llm_cfg.get("base_url", "http://127.0.0.1:52741/v1"),
                               llm_cfg.get("model", "local"),
                               float(llm_cfg.get("timeout_s", 180)),
                               disable_thinking=bool(llm_cfg.get("disable_thinking", True)))
    tts_cfg = cfg.get("tts", {})
    tts_adapter = TTSAdapter(tts_cfg)
    asr_adapter = WhisperAdapter(cfg.get("asr", {}))

    async def _warm_asr() -> None:
        try:
            await asr_adapter.ensure_loaded()
        except Exception as e:
            logger.warning("ASR 预加载失败（首句时会再试）: %s: %s", type(e).__name__, e)

    if not args.mock:
        asyncio.create_task(_warm_asr(), name="asr-warmup")

    if args.mock:
        registry.register(MockLLMPlugin(mode=args.mock_mode, delay=0.01))
        registry.register(MockToolPlugin())
        logger.info("*** 模拟模式：不调用真实模型 ***")
    else:
        registry.register(LocalLLMPlugin(llm_adapter))
        if not args.no_tools:
            for plugin in build_search_plugins():
                registry.register(plugin)
            # 本地文件查找（只读，受 permissions.read_dirs 限制）
            from plugins.builtin.files import build_file_plugins
            for plugin in build_file_plugins():
                registry.register(plugin)
            # 云端资料库（查本地镜像；镜像由 WorkBuddy 侧每日导出）
            from plugins.builtin.library import build_library_plugins
            mirror = cfg.get("library", {}).get("mirror_dir", "data/library-mirror")
            mirror = mirror if os.path.isabs(mirror) else os.path.join(BASE_DIR, mirror)
            for plugin in build_library_plugins(mirror):
                registry.register(plugin)
            logger.info("本地文件查找 + 资料库镜像已装载（read_dirs=%s, mirror=%s）",
                        permissions.read_dirs, mirror)

    # ---------- 编排器 ----------
    orch = Orchestrator(store, bus, registry, cfg, permissions)
    session_id = orch.start_session("语音会话")

    # ---------- 语音 ----------
    voice = None
    if not args.no_voice:
        player = Player(cfg.get("audio", {}).get("output_match") or [],
                        cfg.get("audio", {}).get("prefer_hostapi", "MME"))
        mic = MicCapture(cfg.get("audio", {}).get("input_match", []),
                        cfg.get("audio", {}).get("prefer_hostapi", "MME"),
                        rate=int(cfg.get("audio", {}).get("capture_rate", 44100)),
                        chunk_ms=int(cfg.get("audio", {}).get("chunk_ms", 30)))
        voice = VoiceLoop(orch, asr_adapter, tts_adapter, player, mic, bus,
                          {"vad": cfg.get("audio", {}).get("vad", {}),
                           "clarify": cfg.get("clarify", {}),
                           "followup": cfg.get("followup", {}),
                           "feedback": cfg.get("feedback", {})}, session_id)

    # ---------- API ----------
    stop_event = asyncio.Event()          # 提前建好，供界面「退出」按钮触发
    api = ApiServer(orch, bus, registry, voice, cfg,
                    os.path.join(BASE_DIR, "apps", "web"),
                    on_shutdown=lambda: stop_event.set())
    await api.start()
    port = cfg.get("server", {}).get("port", 8765)
    print(f"\n  界面: http://127.0.0.1:{port}\n  日志: {data_dir}\\buddy.log\n"
          f"  音频设备: {describe_default_devices()}\n")

    # ---------- 语音启动 ----------
    if voice is not None:
        hotkey = HotkeyHelper(cfg.get("voice", {}).get("hotkey", "ctrl+alt+f9"),
                              callback=voice.interrupt, loop=asyncio.get_running_loop())
        hotkey.start()
        auto = bool(cfg.get("voice", {}).get("auto_start", False)) or args.voice_auto
        if auto:
            voice.request_start()
            logger.info("语音闭环自动启动")
        else:
            logger.info("语音待命：点界面「开始语音对话」或 POST /api/voice/start")

    # ---------- 健康巡检 ----------
    async def watchdog() -> None:
        while True:
            await asyncio.sleep(60)
            try:
                health = await registry.health()
                bad = {k: v for k, v in health.items() if not v["healthy"]}
                await bus.publish(Event(event_type="system.health", source="run",
                                        payload={"plugins": health, "unhealthy": list(bad)}))
                if bad:
                    logger.warning("组件异常: %s", bad)
            except Exception:
                logger.exception("巡检异常")

    asyncio.create_task(watchdog(), name="watchdog")

    def _request_stop(*_a):
        stop_event.set()

    if hasattr(asyncio, "get_running_loop"):
        try:
            import signal
            for sig in (signal.SIGINT, signal.SIGTERM):
                asyncio.get_running_loop().add_signal_handler(sig, _request_stop)
        except (NotImplementedError, RuntimeError):
            pass

    logger.info("Buddy 已启动（session=%s, mock=%s, voice=%s）",
                session_id, args.mock, voice is not None)
    try:
        await stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        logger.info("正在关闭…")
        if voice:
            await voice.stop()
        await api.stop()
        await llm_adapter.close()
        await tts_adapter.close()
        store.close()
        logger.info("已退出")


def bootstrap_config(path: str) -> None:
    """首次运行没有 config.yaml 时，从 config.example.yaml 复制一份。

    config.yaml 不入库（存的是本机路径和个人偏好），克隆下来直接跑必须先有这个
    兜底，否则 load_config 就是一句 FileNotFoundError。
    """
    if os.path.exists(path):
        return
    example = os.path.join(BASE_DIR, "config.example.yaml")
    if not os.path.exists(example):
        return
    import shutil
    shutil.copyfile(example, path)
    print(f"  首次运行：已从 config.example.yaml 生成 {os.path.basename(path)}\n"
          f"  请按本机情况改 llm.base_url / asr.model_dir / audio.input_match。")


def main() -> None:
    parser = argparse.ArgumentParser(description="本地私人 AI 助手")
    parser.add_argument("--config", default=os.path.join(BASE_DIR, "config.yaml"))
    parser.add_argument("--mock", action="store_true", help="用模拟插件，不接真实模型")
    parser.add_argument("--mock-mode", default="normal",
                        choices=["normal", "slow", "hang", "error", "tool"])
    parser.add_argument("--no-voice", action="store_true", help="不启动语音闭环")
    parser.add_argument("--voice-auto", action="store_true",
                        help="启动后立即开麦（默认等界面按钮）")
    parser.add_argument("--no-tools", action="store_true", help="不加载联网工具")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    bootstrap_config(args.config)
    setup_logging(os.path.join(BASE_DIR, "data", "logs"), args.verbose)
    try:
        asyncio.run(build_and_run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
