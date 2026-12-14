"""生成候选发音试听样本，供用户挑。

对比对象：
  00 当前 SoVITS 克隆（吐字不清的基线）
  01-04 edge-tts 各男声（含语速/音高微调）

用法：python bin/make-voice-samples.py
输出：data/voice-samples/*.wav（44.1kHz 单声道，与播放链路一致）
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import aiohttp

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, "data", "voice-samples")

# 两句：一句数字密集（最考验吐字），一句常规口语
TEXT_A = "你好，腾讯控股现在报三百四十七点二港元，跌了百分之零点六三，成交额三十八亿。"
TEXT_B = "关于这个项目的未来走向，我觉得先把眼前这一步走稳，再谈三年之后的事。"
FULL = TEXT_A + TEXT_B


async def edge_render(name: str, voice: str, rate: str, pitch: str, path: str) -> None:
    import edge_tts
    mp3 = path.replace(".wav", ".mp3")
    kwargs = {"rate": rate, "pitch": pitch}
    await edge_tts.Communicate(FULL, voice, **kwargs).save(mp3)
    subprocess.run(["ffmpeg", "-y", "-i", mp3, "-ar", "44100", "-ac", "1",
                    "-sample_fmt", "s16", path],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    os.unlink(mp3)
    print(f"  [ok] {name} → {os.path.basename(path)}")


async def sovits_render(path: str) -> None:
    import yaml
    with open(os.path.join(BASE, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    t = cfg["tts"]
    payload = {
        "text": FULL, "text_lang": "zh",
        "ref_audio_path": os.path.join(BASE, t["ref_audio"]),
        "prompt_text": t["prompt_text"], "prompt_lang": t["prompt_lang"],
        "text_split_method": "cut5", "batch_size": 1, "media_type": "wav",
        "speed_factor": 1.0, "streaming_mode": False,
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
        async with s.post("http://127.0.0.1:9880/tts", json=payload) as r:
            body = await r.read()
            if r.status != 200:
                print(f"  [skip] SoVITS HTTP {r.status}")
                return
    raw = os.path.join(OUT, "_sovits_raw.wav")
    with open(raw, "wb") as f:
        f.write(body)
    subprocess.run(["ffmpeg", "-y", "-i", raw, "-ar", "44100", "-ac", "1",
                    "-sample_fmt", "s16", path],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    os.unlink(raw)
    print(f"  [ok] 当前 SoVITS → {os.path.basename(path)}")


async def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    print("生成试听样本…")
    jobs = [
        ("云希 Yunxi（活泼青年）", "zh-CN-YunxiNeural", "+0%", "+0Hz", "01_yunxi.wav"),
        ("云扬 Yunyang（沉稳播音）", "zh-CN-YunyangNeural", "+0%", "+0Hz", "02_yunyang.wav"),
        ("云扬 Yunyang 语速-5%（更接近对话助手）", "zh-CN-YunyangNeural", "-5%", "+0Hz", "03_yunyang_slow.wav"),
        ("云健 Yunjian（激情体育）", "zh-CN-YunjianNeural", "+0%", "+0Hz", "04_yunjian.wav"),
        ("云希 Yunxi 语速-6% 音高-6Hz（压沉一点）", "zh-CN-YunxiNeural", "-6%", "-6Hz", "05_yunxi_low.wav"),
    ]
    await sovits_render(os.path.join(OUT, "00_sovits_current.wav"))
    for name, voice, rate, pitch, fn in jobs:
        try:
            await edge_render(name, voice, rate, pitch, os.path.join(OUT, fn))
        except Exception as e:
            print(f"  [fail] {name}: {type(e).__name__}: {e}")
    print(f"\n输出目录: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
