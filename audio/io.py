"""音频 I/O：设备选择、麦克风采集、播放与停止。

踩过的坑全部固化在这里：
1. 设备索引会随即插拔漂移（UGREEN 麦克风曾在 1/8/18/20 之间跳），**一律按名字匹配**；
2. 采集用设备原生采样率，识别前重采样到 16k；
3. 播放必须走 sounddevice 直推，后台进程用 MediaPlayer 常常拿不到音频会话；
4. 支持立即 stop()，这是 barge-in 的最后一步。
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from typing import Any

import numpy as np
import sounddevice as sd

logger = logging.getLogger("audio.io")

TARGET_SR = 16000


# ==================== 设备匹配 ====================

def find_device(match_names: list[str], kind: str = "input",
                prefer_hostapi: str = "MME") -> int | None:
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    key = "max_input_channels" if kind == "input" else "max_output_channels"

    candidates: list[tuple[int, int]] = []
    for idx, dev in enumerate(devices):
        if dev.get(key, 0) <= 0:
            continue
        name = dev.get("name", "")
        api_name = hostapis[dev["hostapi"]]["name"] if dev.get("hostapi") is not None else ""
        if match_names and not any(m.lower() in name.lower() for m in match_names):
            continue
        score = 1 if prefer_hostapi.lower() in api_name.lower() else 0
        candidates.append((idx, score))

    if not candidates:
        return None
    candidates.sort(key=lambda x: -x[1])
    return candidates[0][0]


def describe_default_devices() -> str:
    try:
        in_idx, out_idx = sd.default.device
        devices = sd.query_devices()
        in_name = devices[in_idx]["name"] if in_idx is not None and in_idx >= 0 else "?"
        out_name = devices[out_idx]["name"] if out_idx is not None and out_idx >= 0 else "?"
        return f"in=[{in_idx}] {in_name} | out=[{out_idx}] {out_name}"
    except Exception:
        return "设备信息不可用"


# ==================== 麦克风 ====================

class MicCapture:
    """麦克风采集：设备线程 → asyncio 队列，块大小固定，丢帧不阻塞。"""

    def __init__(self, match_names: list[str], prefer_hostapi: str = "MME",
                 rate: int = 44100, chunk_ms: int = 30):
        self.match_names = match_names
        self.prefer_hostapi = prefer_hostapi
        self.rate = rate
        self.chunk_ms = chunk_ms
        self.device_index: int | None = None
        self._stream: sd.InputStream | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._dropped = 0
        self._muted = False

    @property
    def blocksize(self) -> int:
        return max(256, int(self.rate * self.chunk_ms / 1000))

    def open(self, loop: asyncio.AbstractEventLoop, maxsize: int = 64) -> None:
        self._loop = loop
        self._queue = asyncio.Queue(maxsize=maxsize)
        self.device_index = find_device(self.match_names, "input", self.prefer_hostapi)
        if self.device_index is None:
            logger.warning("未按名字匹配到麦克风，退回系统默认输入")
        info = sd.query_devices(self.device_index) if self.device_index is not None else None
        self.rate = int(info["default_samplerate"]) if info else self.rate
        self._stream = sd.InputStream(
            device=self.device_index, channels=1, samplerate=self.rate,
            dtype="int16", blocksize=self.blocksize, callback=self._callback)
        self._stream.start()
        logger.info("麦克风已打开 device=[%s] %s @ %dHz", self.device_index,
                    (info or {}).get("name", "default"), self.rate)

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            logger.debug("音频状态: %s", status)
        if self._muted or self._loop is None or self._queue is None:
            return
        data = indata[:, 0].copy()
        try:
            self._loop.call_soon_threadsafe(self._enqueue, data)
        except RuntimeError:
            pass

    def _enqueue(self, data: np.ndarray) -> None:
        assert self._queue is not None
        if self._queue.full():
            # 丢弃最旧的一帧而不是最新的：思考/合成期间没有消费者，队列满时
            # 用户刚说的话必须留在队尾（播报前要靠它判断"别抢话"）。
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._dropped += 1
        self._queue.put_nowait(data)

    async def read(self, timeout: float = 0.5) -> np.ndarray | None:
        assert self._queue is not None
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    def flush(self) -> None:
        if self._queue is None:
            return
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def pending_voiced_chunks(self, threshold: float) -> int:
        """队列里待处理帧中，最长连续超过阈值的块数。

        用于"准备播报前先看用户是不是又在说话"：如果在说就让出本轮，
        别抢话；帧留在队列里给下一次采集接着用。
        """
        if self._queue is None:
            return 0
        try:
            frames = list(self._queue._queue)     # 只读快照，不消费
        except Exception:
            return 0
        best = run = 0
        for frame in frames:
            try:
                rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
            except Exception:
                continue
            if rms > threshold:
                run += 1
                best = max(best, run)
            else:
                run = 0
        return best

    def set_muted(self, muted: bool) -> None:
        """半双工核心：播放期间不把帧送进队列，从源头掐掉自激。"""
        if muted != self._muted:
            logger.debug("麦克风静音 -> %s", muted)
        self._muted = muted
        if muted:
            self.flush()

    def close(self) -> None:
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        self._stream = None
        if self._dropped:
            logger.info("采集期间丢帧 %d 块", self._dropped)


# ==================== 重采样 ====================

def to_16k_float(data: np.ndarray, src_rate: int) -> np.ndarray:
    """int16 mono → float32 16k。用多相重采样，避免 image 失真。"""
    if data.dtype != np.int16:
        data = np.clip(data, -32768, 32767).astype(np.int16)
    x = data.astype(np.float32) / 32768.0
    if src_rate == TARGET_SR:
        return x
    from math import gcd

    from scipy.signal import resample_poly
    g = gcd(int(src_rate), TARGET_SR)
    return resample_poly(x, TARGET_SR // g, int(src_rate) // g).astype(np.float32)


# ==================== 播放器 ====================

class Player:
    """阻塞式播放，可被 stop() 立刻打断。所有播放共用一把锁，避免叠音。"""

    def __init__(self, device_match: list[str] | None = None,
                 prefer_hostapi: str = "MME"):
        self.device_match = device_match or []
        self.prefer_hostapi = prefer_hostapi
        self.device_index: int | None = None
        self._stop_flag = threading.Event()
        self._lock = asyncio.Lock()
        self.playing = False
        self._resolve_device()

    def _resolve_device(self) -> None:
        if self.device_match:
            self.device_index = find_device(self.device_match, "output", self.prefer_hostapi)
        if self.device_index is None:
            self.device_index = None     # None = sounddevice 默认输出
        logger.info("播放设备: %s", self.device_index if self.device_index is not None else "系统默认")

    async def play(self, sr: int, data: np.ndarray) -> bool:
        """返回是否完整播放（被打断返回 False）。"""
        if data is None or len(data) == 0:
            return True
        async with self._lock:
            self._stop_flag.clear()
            self.playing = True

            def _run() -> bool:
                try:
                    sd.play(data, sr, device=self.device_index, blocking=False)
                    stream = sd.get_stream()
                    while stream is not None and stream.active:
                        if self._stop_flag.is_set():
                            sd.stop()
                            return False
                        time.sleep(0.01)
                    return True
                except Exception:
                    logger.exception("播放失败")
                    return False

            try:
                return await asyncio.get_running_loop().run_in_executor(None, _run)
            finally:
                self.playing = False

    def stop(self) -> None:
        self._stop_flag.set()
        try:
            sd.stop()
        except Exception:
            pass

    def close(self) -> None:
        self.stop()
