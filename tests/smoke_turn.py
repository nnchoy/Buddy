#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""整轮语音自检：拿一段 wav 当作"用户说的话"，跑完整轮：
ASR -> 核心编排流式 -> 分句 TTS -> 扬声器播放。会真的出声。

用法：python tests/smoke_turn.py [wav路径]
"""
import asyncio, os, sys, time
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import yaml
from scipy.io import wavfile

from adapters.asr_whisper import WhisperAdapter
from adapters.llm_llama import LlamaAdapter
from adapters.tts_local import TTSAdapter
from audio.io import MicCapture, Player, to_16k_float
from core.events import EventBus
from core.models import EventType
from core.orchestrator import Orchestrator
from core.permissions import Permissions
from core.plugins import PluginRegistry
from core.store import Store
from plugins.builtin.llm_local import LocalLLMPlugin
from plugins.builtin.tools import build_search_plugins
from voice.loop import VoiceLoop


async def main():
    cfg = yaml.safe_load(open(os.path.join(BASE, "config.yaml"), encoding="utf-8"))
    wav_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(BASE, "data", "smoke-tts.wav")
    sr, data = wavfile.read(wav_path)
    if data.ndim > 1:
        data = data.mean(axis=1)
    audio = to_16k_float(data.astype("int16"), sr)

    store = Store(os.path.join(BASE, "data", "smoke.db"))
    bus = EventBus()
    registry = PluginRegistry()
    llm = LlamaAdapter(cfg["llm"]["base_url"], cfg["llm"].get("model", "local"))
    registry.register(LocalLLMPlugin(llm))
    for p in build_search_plugins():
        registry.register(p)
    orch = Orchestrator(store, bus, registry, cfg, Permissions.from_config(cfg.get("permissions")))
    session = orch.start_session("smoke")

    tts = TTSAdapter(cfg["tts"])
    asr = WhisperAdapter(cfg["asr"])
    player = Player([])
    mic = MicCapture([])          # 不开流，仅用于状态接口
    voice = VoiceLoop(orch, asr, tts, player, mic, bus, cfg["audio"], session)

    for etype in (EventType.ASSISTANT_RESPONSE_DELTA, EventType.TASK_CANCELLED,
                  EventType.ASSISTANT_TURN_COMPLETED, EventType.TASK_FAILED):
        bus.subscribe(voice._on_event, str(etype))

    def log(e):
        if e.event_type == EventType.ASSISTANT_TURN_COMPLETED:
            print("指标:", {k: v for k, v in (e.payload.get("metrics") or {}).items()
                            if k.endswith("_ms")})
    bus.subscribe(log)

    try:
        print(f"输入音频: {wav_path} ({len(audio)/16000:.2f}s)")
        t0 = time.time()
        await voice._handle_utterance(audio)
        print(f"整轮完成 {time.time()-t0:.2f}s，TTS 后端={tts.last_backend}")
        for t in store.list_turns(session, 1):
            print("用户:", t["user_text"])
            print("回答:", (t["assistant_text"] or "")[:200])
    finally:
        await tts.close(); await llm.close(); store.close()

asyncio.run(main())
