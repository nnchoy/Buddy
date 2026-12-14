"""TTS 适配器：GPT-SoVITS 本地零样本克隆为主，edge-tts 联网兜底。

实测：SoVITS /tts 支持 streaming_mode / gpt_streaming / streaming_chunk_seconds，
本文件先按"整句合成"接口实现（分段由上层按句子切），
后续要压首音延迟只需在这里改成分块读，接口不变。
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
import time
from typing import Any

import aiohttp
import numpy as np

logger = logging.getLogger("adapters.tts")


class TTSAdapter:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.backend = cfg.get("backend", "sovits")
        self.fallback = cfg.get("fallback", "edge")
        self.url = cfg.get("url", "http://127.0.0.1:9880").rstrip("/")
        self.ref_audio = cfg.get("ref_audio", "")
        self.prompt_text = cfg.get("prompt_text", "")
        self.prompt_lang = cfg.get("prompt_lang", "zh")
        self.speed = float(cfg.get("speed", 1.0))
        self.timeout_s = float(cfg.get("timeout_s", 60))
        self.edge_voice = cfg.get("edge_voice", "zh-CN-YunxiNeural")
        self.edge_rate = cfg.get("edge_rate", "+0%")
        self.edge_pitch = cfg.get("edge_pitch", "+0Hz")
        self._session: aiohttp.ClientSession | None = None
        self.last_backend = ""

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_s))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def health(self) -> tuple[bool, str]:
        if self.backend != "sovits":
            return True, f"backend={self.backend}"
        try:
            session = await self._get_session()
            async with session.get(f"{self.url}/docs",
                                   timeout=aiohttp.ClientTimeout(total=4)) as r:
                return (r.status == 200), f"HTTP {r.status}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 对外统一接口 ----------
    async def synthesize(self, text: str) -> tuple[int, np.ndarray]:
        """返回 (sample_rate, int16 mono)。失败自动回退。"""
        text = (text or "").strip()
        if not text:
            raise ValueError("空文本")

        if self.backend == "sovits":
            t0 = time.time()
            try:
                sr, data = await self._sovits(text)
                self.last_backend = "sovits"
                logger.info("SoVITS 合成 %.2fs / %s", time.time() - t0, text[:24])
                return sr, data
            except Exception as e:
                logger.warning("SoVITS 不可用（%s: %s），回退 %s",
                               type(e).__name__, str(e)[:120], self.fallback)
        if self.fallback == "edge" or self.backend == "edge":
            t0 = time.time()
            sr, data = await self._edge(text)
            self.last_backend = "edge"
            logger.info("edge 合成 %.2fs / %s", time.time() - t0, text[:24])
            return sr, data
        raise RuntimeError("没有可用的 TTS 后端")

    # ---------- SoVITS ----------
    async def _sovits(self, text: str) -> tuple[int, np.ndarray]:
        payload = {
            "text": text,
            "text_lang": "zh",
            "ref_audio_path": self.ref_audio,
            "prompt_text": self.prompt_text,
            "prompt_lang": self.prompt_lang,
            "text_split_method": "cut5",
            "batch_size": 1,
            "media_type": "wav",
            "speed_factor": self.speed,
            "streaming_mode": False,
        }
        session = await self._get_session()
        async with session.post(f"{self.url}/tts", json=payload) as r:
            body = await r.read()
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {body[:200]!r}")

        loop = asyncio.get_running_loop()
        sr, data = await loop.run_in_executor(None, _decode_wav_bytes, body)
        return sr, data

    # ---------- edge-tts ----------
    async def _edge(self, text: str) -> tuple[int, np.ndarray]:
        import edge_tts
        import subprocess

        tmpdir = tempfile.mkdtemp(prefix="buddy-tts-")
        mp3 = os.path.join(tmpdir, "a.mp3")
        wav = os.path.join(tmpdir, "a.wav")
        try:
            await edge_tts.Communicate(text, self.edge_voice,
                                       rate=self.edge_rate,
                                       pitch=self.edge_pitch).save(mp3)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", mp3, "-ar", "44100", "-ac", "1",
                "-sample_fmt", "s16", wav,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await proc.wait()
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, _read_wav_file, wav)
        finally:
            for p in (mp3, wav):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            try:
                os.rmdir(tmpdir)
            except OSError:
                pass


# ---------- 解码工具（CPU 密集，放线程池） ----------

def _decode_wav_bytes(raw: bytes) -> tuple[int, np.ndarray]:
    from scipy.io import wavfile
    sr, data = wavfile.read(io.BytesIO(raw))
    return sr, _to_int16_mono(data)


def _read_wav_file(path: str) -> tuple[int, np.ndarray]:
    from scipy.io import wavfile
    sr, data = wavfile.read(path)
    return sr, _to_int16_mono(data)


def _to_int16_mono(data: np.ndarray) -> np.ndarray:
    if data.ndim > 1:
        data = data.mean(axis=1)
    if data.dtype != np.int16:
        data = np.clip(data.astype(np.float32), -32768, 32767).astype(np.int16)
    return data
