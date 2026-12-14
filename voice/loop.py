"""语音闭环：麦克风 → VAD 分段 → ASR → 核心编排 → 流式回答 → 分句 TTS → 播放。

设计取舍（与实施方案 4.2 对齐）：
- VAD 自己实现（能量 + 自适应噪声底 + 前置缓冲），不依赖固定录音时长；
- ASR 分段出结果，属"伪流式"：停顿 600ms 即切句，延迟 ≈ 停顿 + 识别耗时；
- 回答按句切分送 TTS，不等整段完成就开始播；
- 半双工：播放时麦克风静音，从源头消除自激；打断走全局热键/接口；
- 播放队列、TTS、任务都绑定 turn_id，取消后旧音频立即清空；
- 每个阶段打点，指标写进 task.metrics 并随事件发出。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import numpy as np

from audio.io import MicCapture, Player, to_16k_float
from core.events import EventBus
from core.models import Event, EventType, TaskState
from core.orchestrator import Orchestrator

logger = logging.getLogger("voice.loop")

SENTENCE_END = "。！？；!?;\n"
SOFT_BREAK = "，,、：:"


class VoiceLoop:
    def __init__(self, orchestrator: Orchestrator, asr, tts, player: Player,
                 mic: MicCapture, bus: EventBus, cfg: dict[str, Any], session_id: str):
        self.orch = orchestrator
        self.asr = asr
        self.tts = tts
        self.player = player
        self.mic = mic
        self.bus = bus
        self.cfg = cfg
        self.session_id = session_id

        vcfg = cfg.get("vad", {}) if isinstance(cfg.get("vad"), dict) else cfg
        self.energy_ratio = float(vcfg.get("energy_ratio", 2.2))
        self.min_threshold = float(vcfg.get("min_threshold", 450))
        self.max_threshold = float(vcfg.get("max_threshold", 1200))
        self.silence_ms = int(vcfg.get("silence_ms", 600))
        self.continuation_ms = int(vcfg.get("continuation_ms", 400))
        self.min_speech_ms = int(vcfg.get("min_speech_ms", 350))
        self.preroll_ms = int(vcfg.get("preroll_ms", 300))
        self.max_utterance_s = float(vcfg.get("max_utterance_s", 20))
        self.noise_alpha = float(vcfg.get("noise_floor_alpha", 0.05))
        self.trigger_chunks = max(2, int(vcfg.get("trigger_chunks", 3)))

        # 短碎片保护：说了很久却只识别出几个字，多半是前半句被切掉了，
        # 与其拿半句话去猜（猜错就是"她不明白我的意思"），不如请用户再说一遍。
        ccfg = cfg.get("clarify", {}) if isinstance(cfg.get("clarify"), dict) else {}
        self.clarify_enabled = bool(ccfg.get("enabled", True))
        self.clarify_min_s = float(ccfg.get("min_utterance_s", 1.8))
        self.clarify_ratio = float(ccfg.get("min_chars_per_s", 2.5))
        self.clarify_max_chars = int(ccfg.get("max_chars", 12))

        self.state_name = "idle"
        self.running = False
        self._noise_floor = 0.0
        self._interrupted = False
        self._tts_queue: asyncio.Queue | None = None
        self._speaker_task: asyncio.Task | None = None
        self._sentence_buf = ""
        self._first_audio_ms: float | None = None
        self._turn_started_at = 0.0
        self._unsub: list = []
        self.turns_done = 0
        self.errors = 0

    # ==================== 生命周期 ====================
    def request_start(self) -> bool:
        """同步占位 + 异步启动。

        界面连点两次「开始语音对话」时，两次请求都会看到 running=False，
        各自 create_task 就会有两个循环抢同一个麦克风。所以先同步把
        running 置 True 再排任务，第二次点击直接返回 False。
        """
        if self.running:
            return False
        self.running = True
        asyncio.create_task(self.run_forever(), name="voice-loop")
        return True

    async def start(self) -> None:
        self.running = True
        loop = asyncio.get_running_loop()
        self.mic.open(loop)
        await self._calibrate_noise_floor()
        for etype in (EventType.ASSISTANT_RESPONSE_DELTA, EventType.TASK_CANCELLED,
                      EventType.ASSISTANT_TURN_COMPLETED, EventType.TASK_FAILED):
            self._unsub.append(self.bus.subscribe(self._on_event, str(etype)))
        self._set_state("listening")
        logger.info("语音闭环启动 session=%s 噪声底=%.1f 触发阈值=%.0f",
                    self.session_id, self._noise_floor, self.threshold())

    async def stop(self) -> None:
        self.running = False
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()
        if self._tts_queue is not None:
            await self._tts_queue.put(None)
        self.player.stop()
        if self._speaker_task:
            self._speaker_task.cancel()
            self._speaker_task = None
        self.mic.close()
        self._set_state("idle")
        logger.info("语音闭环停止")

    # ==================== 状态广播 ====================
    def _set_state(self, name: str) -> None:
        if name == self.state_name:
            return
        self.state_name = name
        asyncio.create_task(self.bus.publish(Event(
            event_type=str(EventType.VOICE_STATE), session_id=self.session_id,
            source="voice", payload={"state": name})))

    # ==================== 环境校准 ====================
    def threshold(self) -> float:
        """自适应阈值并夹在上下限之间。

        只有下限会把键盘/风扇/呼吸当成说话（噪声底低到 0.5 时阈值=150，
        轻轻一敲就"触发"，抓一段噪声丢给 ASR，模型只能瞎猜）；
        只有上限又会在嘈杂环境里一直误触发。
        """
        return min(self.max_threshold,
                   max(self.min_threshold, self._noise_floor * self.energy_ratio))

    async def _calibrate_noise_floor(self, seconds: float = 1.5) -> None:
        """开机采一段环境音做基线。

        不能只靠固定阈值：这台机器麦克风底噪极低（RMS≈12），
        固定 450 连正常说话都触发不了；按底噪倍数放大更靠谱。
        """
        need = max(5, int(seconds * 1000 / self.mic.chunk_ms))
        samples: list[float] = []
        deadline = time.time() + seconds + 2.5
        while len(samples) < need and time.time() < deadline:
            frame = await self.mic.read(timeout=0.5)
            if frame is None:
                continue
            samples.append(float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))))

        if samples:
            samples.sort()
            mid = samples[len(samples) // 4: max(1, len(samples) * 3 // 4)]
            self._noise_floor = float(np.mean(mid))
        logger.info("环境校准：%d 帧，噪声底 %.1f", len(samples), self._noise_floor)

    # ==================== 主循环 ====================
    async def run_forever(self) -> None:
        """采集 → 分段 → 处理。串行执行，一轮一清，不做并发抢麦。"""
        await self.start()
        try:
            while self.running:
                audio = await self._capture_utterance()
                if audio is None:
                    continue
                try:
                    await self._handle_utterance(audio)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.errors += 1
                    logger.exception("单轮处理失败（继续监听）")
                    self._set_state("listening")
        finally:
            await self.stop()

    # ==================== VAD 分段 ====================
    async def _capture_utterance(self) -> np.ndarray | None:
        chunk_ms = self.mic.chunk_ms
        preroll_chunks = max(1, self.preroll_ms // chunk_ms)
        silence_chunks = max(1, self.silence_ms // chunk_ms)
        min_speech_chunks = max(1, self.min_speech_ms // chunk_ms)
        max_chunks = int(self.max_utterance_s * 1000 / chunk_ms)

        preroll: list[np.ndarray] = []
        speech: list[np.ndarray] = []
        voiced = 0
        silent_run = 0
        triggered = False

        while self.running:
            frame = await self.mic.read(timeout=0.5)
            if frame is None:
                continue
            if self.mic._muted:            # 播放期间不参与判定
                continue

            rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
            threshold = self.threshold()
            is_voiced = rms > threshold

            if not triggered:
                if is_voiced:
                    voiced += 1
                    preroll.append(frame)
                    if voiced >= self.trigger_chunks:
                        triggered = True
                        speech = list(preroll[-preroll_chunks:])
                        silent_run = 0
                        self._set_state("listening")
                        await self.bus.publish(Event(
                            event_type=str(EventType.USER_INPUT_STARTED),
                            session_id=self.session_id, source="voice",
                            payload={"rms": round(rms, 1), "threshold": round(threshold, 1)}))
                else:
                    voiced = 0
                    preroll.append(frame)
                    if len(preroll) > preroll_chunks * 2:
                        preroll = preroll[-preroll_chunks:]
                    # 噪声底慢速跟随，只在不说话时更新
                    self._noise_floor = ((1 - self.noise_alpha) * self._noise_floor
                                         + self.noise_alpha * rms)
                continue

            # 说话中
            speech.append(frame)
            if is_voiced:
                silent_run = 0
            else:
                silent_run += 1

            if silent_run >= silence_chunks:
                # 续说宽限：静音刚够阈值时先别收尾，多等 continuation_ms。
                # 用户常常"嗯……"换口气接着说，收早了就只剩后半句 —— 这就是
                # "不等我说完就抢着答"和"她不明白我的意思"的共同来源。
                grace_chunks = max(1, self.continuation_ms // chunk_ms)
                resumed = 0
                for _ in range(grace_chunks):
                    f = await self.mic.read(timeout=0.2)
                    if f is None:
                        break
                    speech.append(f)
                    if self.mic._muted:
                        continue
                    if float(np.sqrt(np.mean(f.astype(np.float32) ** 2))) > self.threshold():
                        resumed += 1
                        silent_run = 0
                    else:
                        silent_run += 1
                if resumed >= self.trigger_chunks:
                    logger.debug("续说：接上后半句")
                    continue
                break
            if len(speech) >= max_chunks:
                logger.info("单句超长，强制切段")
                break
            if self._interrupted:
                return None

        if not triggered:
            return None

        voiced_chunks = sum(1 for f in speech
                            if float(np.sqrt(np.mean(f.astype(np.float32) ** 2))) > self.min_threshold)
        if voiced_chunks < min_speech_chunks:
            logger.debug("语音过短（%d 块），丢弃", voiced_chunks)
            return None

        raw = np.concatenate(speech)
        audio = to_16k_float(raw, self.mic.rate)
        logger.info("捕获语音 %.2fs", len(audio) / 16000)
        return audio

    # ==================== 一轮处理 ====================
    async def _handle_utterance(self, audio: np.ndarray) -> None:
        t0 = time.time()
        self._interrupted = False
        self._set_state("thinking")

        result = await self.asr.transcribe(audio)
        text = (result.get("text") or "").strip()
        asr_ms = result.get("ms", 0)
        if not text:
            logger.info("ASR 无有效文本（%s），回到监听", result.get("filtered") or "空")
            self._set_state("listening")
            return

        # 说了 1.8 秒只出 5 个字 → 大概率前半句被端点切断。直说没听清，
        # 比拿半句话去猜要好：猜错一次就是"她不明白我的意思"。
        duration_s = len(audio) / 16000
        compact = re.sub(r"[\s，。！？,.!?；;：:、]", "", text)
        if (self.clarify_enabled and duration_s >= self.clarify_min_s
                and len(compact) <= self.clarify_max_chars
                and len(compact) / max(duration_s, 0.1) < self.clarify_ratio):
            logger.info("疑似截断（%.1fs 只识别出 %d 字：%s），请用户重说",
                        duration_s, len(compact), text)
            await self._speak_notice("抱歉，我好像只听到后半句，你再说一遍？")
            self._set_state("listening")
            return

        logger.info("用户：%s (%.0fms)", text, asr_ms)
        self.mic.flush()
        self._turn_started_at = t0
        self._first_audio_ms = None
        self._sentence_buf = ""
        self._tts_queue = asyncio.Queue()
        self._speaker_task = asyncio.create_task(self._speaker_loop(), name="speaker")

        try:
            turn = await self.orch.send_text(
                self.session_id, text, origin="voice",
                extra={"asr_ms": asr_ms, "utterance_s": round(len(audio) / 16000, 2)})
        finally:
            if self._tts_queue is not None:
                await self._tts_queue.put(None)
            if self._speaker_task:
                try:
                    await asyncio.wait_for(self._speaker_task, timeout=90)
                except asyncio.TimeoutError:
                    self._speaker_task.cancel()
                self._speaker_task = None

        self.mic.set_muted(False)
        self.mic.flush()
        self.turns_done += 1
        # 首音指标在 send_text 返回后才产生，这里补写回轮次记录
        if self._first_audio_ms is not None:
            turn.metrics["first_audio_ms"] = self._first_audio_ms
            self.orch.store.finish_turn(turn, turn.status)
        self._set_state("listening")
        logger.info("本轮结束 state=%s 用时 %.1fs", turn.status, time.time() - t0)

    async def _speak_notice(self, text: str) -> None:
        """只播一句话，不进编排器（用于"没听清，再说一遍"这类系统提示）。"""
        self._interrupted = False
        self._turn_started_at = time.time()
        self._first_audio_ms = None
        self._sentence_buf = ""
        self._tts_queue = asyncio.Queue()
        self._tts_queue.put_nowait(text)
        self._speaker_task = asyncio.create_task(
            self._speaker_loop(), name="speaker-notice")
        try:
            await self._tts_queue.put(None)
            await asyncio.wait_for(self._speaker_task, timeout=30)
        except asyncio.TimeoutError:
            self._speaker_task.cancel()
        finally:
            self._speaker_task = None
            self.mic.set_muted(False)
            self.mic.flush()

    # ==================== 事件 → 分句 → TTS 队列 ====================
    def _on_event(self, event: Event) -> None:
        if event.session_id != self.session_id:
            return
        etype = event.event_type

        if etype in (str(EventType.TASK_CANCELLED), str(EventType.TASK_FAILED)):
            self._interrupted = True
            self.player.stop()
            self._drain_tts()
            return

        if etype == str(EventType.ASSISTANT_TURN_COMPLETED):
            self._flush_sentences(final=True)
            return

        if etype != str(EventType.ASSISTANT_RESPONSE_DELTA):
            return
        if self._tts_queue is None or self._interrupted:
            return

        self._sentence_buf += event.payload.get("text") or ""
        self._flush_sentences(final=False)

    def _flush_sentences(self, final: bool) -> None:
        """把缓冲区里已完整的句子送进 TTS 队列；final=True 时把尾巴也送走。"""
        if self._tts_queue is None or self._interrupted or not self._sentence_buf:
            return
        sentences, rest = _extract_sentences(self._sentence_buf, final=final)
        self._sentence_buf = rest
        for sentence in sentences:
            self._tts_queue.put_nowait(sentence)

    def _drain_tts(self) -> None:
        if self._tts_queue is None:
            return
        while not self._tts_queue.empty():
            try:
                self._tts_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _speaker_loop(self) -> None:
        """合成与播放分离：播第 N 句的同时合成第 N+1 句，首音延迟不被串行拖长。

        两级队列，audio 队列上限 2，防止模型一顿输出把显存/内存顶满。
        """
        assert self._tts_queue is not None
        audio_q: asyncio.Queue = asyncio.Queue(maxsize=2)

        async def producer() -> None:
            while True:
                item = await self._tts_queue.get()
                if item is None:
                    await audio_q.put(None)
                    return
                if self._interrupted:
                    continue
                text = _clean_for_speech(item)
                if not text:
                    continue
                try:
                    sr, data = await self.tts.synthesize(text)
                except Exception as e:
                    logger.warning("TTS 失败（跳过该句）: %s: %s", type(e).__name__, e)
                    continue
                if self._interrupted:
                    continue
                await audio_q.put((sr, data, text))

        prod = asyncio.create_task(producer(), name="tts-producer")
        try:
            while True:
                got = await audio_q.get()
                if got is None:
                    break
                sr, data, text = got
                await self._play_chunk(sr, data, text)
        finally:
            if not prod.done():
                prod.cancel()

    async def _play_chunk(self, sr: int, data, text: str) -> None:
        if self._interrupted:
            return
        if self._first_audio_ms is None:
            self._first_audio_ms = round((time.time() - self._turn_started_at) * 1000, 1)
            task = self.orch.active_task(self.session_id)
            if task is not None:
                task.metrics["first_audio_ms"] = self._first_audio_ms
            await self.bus.publish(Event(
                event_type=str(EventType.ASSISTANT_AUDIO_STARTED),
                session_id=self.session_id, source="voice",
                payload={"first_audio_ms": self._first_audio_ms, "text": text[:40]}))
        self.mic.set_muted(True)
        self._set_state("speaking")
        try:
            ok = await self.player.play(sr, data)
            if not ok:
                logger.info("播放被打断")
                self._interrupted = True
        finally:
            self.mic.set_muted(False)
            self.mic.flush()

    # ==================== 打断 ====================
    def interrupt(self) -> None:
        """热键/接口触发的 barge-in：停播 → 清队列 → 取消任务 → 回到监听。"""
        logger.info("用户打断")
        self._interrupted = True
        self.player.stop()
        self._drain_tts()
        self.mic.set_muted(False)
        self.mic.flush()
        asyncio.create_task(self.orch.cancel(self.session_id, "barge-in"))
        self._set_state("listening")

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "state": self.state_name,
            "session_id": self.session_id,
            "turns_done": self.turns_done,
            "errors": self.errors,
            "noise_floor": round(self._noise_floor, 1),
            "mic_device": self.mic.device_index,
            "mic_rate": self.mic.rate,
            "last_tts_backend": getattr(self.tts, "last_backend", ""),
        }


# ==================== 文本处理 ====================

def _extract_sentences(text: str, final: bool = False) -> tuple[list[str], str]:
    """从流式缓冲里切出完整句子。final=True 时把剩余尾巴也当一句返回。

    切分优先级：句末标点 → 长句用逗号 → 否则等下一批增量。
    """
    out: list[str] = []
    buf = text
    while True:
        idx = min((buf.find(ch) for ch in SENTENCE_END if buf.find(ch) >= 0), default=-1)
        if idx < 0:
            break
        sentence = buf[:idx + 1].strip()
        buf = buf[idx + 1:]
        if sentence:
            out.append(sentence)

    # 模型偶尔不吐标点，长句用逗号先断，避免 TTS 一直等
    if len(buf) > 48:
        cut = max((buf.rfind(ch) for ch in SOFT_BREAK), default=-1)
        if cut > 12:
            out.append(buf[:cut + 1].strip())
            buf = buf[cut + 1:]

    if final and buf.strip():
        out.append(buf.strip())
        buf = ""
    return [s for s in out if s], buf


_SPEAK_FILTER = re.compile(r"[*#`>_~\[\]\(\)]|^\s*[-•]\s*", re.M)


def _clean_for_speech(text: str) -> str:
    text = _SPEAK_FILTER.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:220]
