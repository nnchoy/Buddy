"""端点/VAD 行为回归测试（不碰真麦克风）。

用合成音频验证两件事：
1. 说话中间的短停顿（换气）不会被切断 —— 这是"不等我说完就抢答"的直接原因；
2. 真正说完的长停顿仍能正常断句（不能为了不抢答把响应拖死）。

用法：python tests/test_endpoint.py
"""
from __future__ import annotations

import asyncio
import os
import sys

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from voice.loop import VoiceLoop        # noqa: E402

RATE = 44100
CHUNK_MS = 30
FRAME = int(RATE * CHUNK_MS / 1000)


class FakeMic:
    """按脚本吐帧的麦克风，模拟真实采集。"""

    def __init__(self, script: list[int]):
        """script: 每项为目标 RMS（0 表示静音帧）。"""
        self.chunk_ms = CHUNK_MS
        self.rate = RATE
        self._muted = False
        self._frames = [self._make(rms) for rms in script]
        self._i = 0

    def _make(self, rms: int) -> np.ndarray:
        if rms <= 0:
            return np.zeros(FRAME, dtype=np.int16)
        return (np.random.default_rng(0).normal(0, rms / 3, FRAME)
                .clip(-32768, 32767).astype(np.int16))

    async def read(self, timeout: float = 0.5) -> np.ndarray | None:
        await asyncio.sleep(0)      # 让出事件循环，否则 wait_for 的超时根本触发不了
        if self._i >= len(self._frames):
            return None
        f = self._frames[self._i]
        self._i += 1
        return f

    def flush(self) -> None:
        pass

    def set_muted(self, muted: bool) -> None:
        self._muted = muted


class FakeBus:
    async def publish(self, event) -> None:
        pass

    def subscribe(self, *a, **k):
        return lambda: None


def make_loop(script: list[int], silence_ms: int = 900) -> VoiceLoop:
    mic = FakeMic(script)
    loop = VoiceLoop(None, None, None, None, mic, FakeBus(),   # type: ignore[arg-type]
                     {"vad": {"silence_ms": silence_ms, "continuation_ms": 400, "min_threshold": 200,
                              "max_threshold": 1200, "min_speech_ms": 400,
                              "trigger_chunks": 3, "preroll_ms": 300,
                              "max_utterance_s": 30}}, "test")
    loop._noise_floor = 10.0        # 阈值 = max(200, 30) = 200
    loop.running = True
    return loop


def frames(ms: int) -> int:
    return max(1, ms // CHUNK_MS)


def capture(loop: VoiceLoop, timeout_s: float = 3.0):
    """跑一次分段；脚本喂完后若还在等（纯噪声场景），用超时判定为"没触发"。"""
    async def run():
        try:
            return await asyncio.wait_for(loop._capture_utterance(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return None
    return asyncio.run(run())


def case(name: str, script: list[int], expect_s: float, tol: float = 0.35) -> bool:
    loop = make_loop(script)
    audio = capture(loop)
    if audio is None:
        print(f"  [FAIL] {name}: 没有捕获到语音")
        return False
    got = len(audio) / 16000
    ok = abs(got - expect_s) <= tol
    print(f"  [{'ok' if ok else 'FAIL'}] {name}: 期望≈{expect_s:.2f}s 实测{got:.2f}s")
    return ok


def main() -> int:
    noise, speech = 30, 1800
    results = []
    # 捕获音频 = 前置缓冲 + 语音（含句内停顿）+ tail_keep_ms(250→8 块=240ms) 收尾
    TAIL = 240

    # 1) 一句话里换了两次气（700ms），应该合成一整句（旧阈值 600ms 会切成三段）
    script = ([noise] * frames(600)
              + [speech] * frames(1200) + [noise] * frames(700)
              + [speech] * frames(900) + [noise] * frames(700)
              + [speech] * frames(600) + [noise] * frames(2500))
    results.append(case("句内两次换气(700ms)不切断", script, (300 + 1200 + 700 + 900 + 700 + 600 + TAIL) / 1000))

    # 2) 说完后长静音：裁掉尾巴，只留 240ms（旧的 1.3s 静音全送进 ASR → 时长稀释误判）
    script = ([noise] * frames(300)
              + [speech] * frames(900) + [noise] * frames(3000))
    results.append(case("说完即收尾且裁掉尾静音", script, (300 + 900 + TAIL) / 1000))

    # 2b) 有效语音跨度要单独记：1.2s 说话 + 长尾静音 → span≈1.2s（截断判定用它）
    loop = make_loop([noise] * frames(300) + [speech] * frames(1200) + [noise] * frames(3000))
    audio = capture(loop)
    ok = audio is not None and abs(loop._last_span_s - 1.2) <= 0.06
    print(f"  [{'ok' if ok else 'FAIL'}] 有效语音跨度≈1.20s（不把尾静音算进去）: {getattr(loop, '_last_span_s', 0):.2f}s")
    results.append(ok)

    # 3) 真的分两次说（中间停了 2 秒），第一次只应捕获第一句
    script = ([noise] * frames(300)
              + [speech] * frames(900) + [noise] * frames(2000)
              + [speech] * frames(900) + [noise] * frames(3000))
    results.append(case("两句之间有长停顿时按句切", script, (300 + 900 + TAIL) / 1000))

    # 3c) 用户停约 1 秒后接着说（续说宽限窗口内）：应合并成一句，不是两句
    script = ([noise] * frames(300)
              + [speech] * frames(900) + [noise] * frames(1050)
              + [speech] * frames(600) + [noise] * frames(2500))
    results.append(case("停 1 秒后接着说 → 合并为一句", script, (300 + 900 + 1050 + 600 + TAIL) / 1000, tol=0.6))

    # 3d) 语义续说的"等开口"模式：纯噪声窗口内没开口，按时返回 None（不永久阻塞）
    loop = make_loop([noise] * frames(3000))
    import time as _t
    t0 = _t.monotonic()
    got = asyncio.run(loop._capture_utterance(wait_trigger_ms=200))
    dt = _t.monotonic() - t0
    ok = got is None and dt < 1.5
    print(f"  [{'ok' if ok else 'FAIL'}] 续说等待窗口内没人说话 → 返回 None（{dt:.2f}s）")
    results.append(ok)

    # 3b) 对照：旧的 600ms 阈值遇同样输入会提前切断（证明这版测试确实覆盖了原 bug）
    loop600 = make_loop(script, silence_ms=600)
    got600 = capture(loop600)
    ok = got600 is not None and len(got600) / 16000 < 2.6
    print(f"  [{'ok' if ok else 'FAIL'}] 对照：600ms 阈值会把同一句切短 "
          f"({len(got600) / 16000:.2f}s)" if got600 is not None else "  [FAIL] 对照：600ms 未触发")
    results.append(ok)

    # 4) 纯噪声/键盘声不应触发
    script = [noise] * frames(3000)
    loop = make_loop(script)
    audio = capture(loop)
    ok = audio is None
    print(f"  [{'ok' if ok else 'FAIL'}] 纯环境噪声不触发")
    results.append(ok)

    # 5) 短促一响（<400ms）应被丢弃
    script = ([noise] * frames(600) + [speech] * frames(150)
              + [noise] * frames(1500))
    loop = make_loop(script)
    audio = capture(loop)
    ok = audio is None
    print(f"  [{'ok' if ok else 'FAIL'}] 短促噪声被丢弃（min_speech_ms）")
    results.append(ok)

    # 6) 播报前"用户是否又在说"的队列检查（不消费队列）
    from audio.io import MicCapture
    mc = MicCapture([], rate=44100, chunk_ms=30)
    mc._queue = asyncio.Queue(maxsize=64)
    quiet = np.zeros(FRAME, dtype=np.int16)
    loud = (np.random.default_rng(0).normal(0, 900, FRAME)
            .clip(-32768, 32767).astype(np.int16))
    for f in [quiet] * 5 + [loud] * 3 + [quiet] * 4 + [loud] * 1:
        mc._queue.put_nowait(f)
    got = mc.pending_voiced_chunks(200)
    ok = got == 3 and mc._queue.qsize() == 13
    print(f"  [{'ok' if ok else 'FAIL'}] 队列内最长连续有声块=3 且不消费队列: {got}, 剩余{mc._queue.qsize()}")
    results.append(ok)

    print(f"\n{sum(results)}/{len(results)} 项通过")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
