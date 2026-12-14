#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""语音链路自检：TTS 合成 -> 存 wav -> Whisper 识别回来。

不依赖麦克风，用来验证 TTS/ASR 两个适配器与 SoVITS/Whisper 服务是否正常。
"""
import asyncio, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np, yaml
from adapters.tts_local import TTSAdapter
from adapters.asr_whisper import WhisperAdapter
from audio.io import to_16k_float

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

async def main():
    cfg = yaml.safe_load(open(os.path.join(BASE, "config.yaml"), encoding="utf-8"))
    tts = TTSAdapter(cfg["tts"]); asr = WhisperAdapter(cfg["asr"])
    try:
        text = "你好，我是巴迪，运行在本地电脑上的助手。"
        t0 = time.time()
        sr, data = await tts.synthesize(text)
        print(f"TTS: backend={tts.last_backend} sr={sr} 时长={len(data)/sr:.2f}s 耗时={(time.time()-t0)*1000:.0f}ms")

        # 保存一份，方便用户直接听
        out = os.path.join(BASE, "data", "smoke-tts.wav")
        from scipy.io import wavfile
        wavfile.write(out, sr, data)
        print("已保存:", out)

        audio = to_16k_float(data, sr)
        t1 = time.time()
        res = await asr.transcribe(audio)
        print(f"ASR: {res['text']} ({res['ms']:.0f}ms, 总 {(time.time()-t1):.2f}s)")
        ok = ("巴迪" in res["text"]) or ("buddy" in res["text"].lower())
        print("往返一致 ✅" if ok else "识别有偏差，请核对")
    finally:
        await tts.close()

asyncio.run(main())
