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
        self.silence_ms = int(vcfg.get("silence_ms", 900))
        self.continuation_ms = int(vcfg.get("continuation_ms", 500))
        self.min_speech_ms = int(vcfg.get("min_speech_ms", 400))
        self.preroll_ms = int(vcfg.get("preroll_ms", 600))
        # 收尾只保留这么多毫秒尾部静音。之前把 900+400ms 静音全塞进音频，
        # 导致时长被稀释、截断判定约 13% 误报（2026-12-14 实测），也拖慢 ASR。
        self.tail_keep_ms = int(vcfg.get("tail_keep_ms", 250))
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

        # 语义续说：ASR 结果看着像半句话（逗号结尾、"然后/就是…"收尾等）时
        # 不抢着答，先安静再等一小段；用户接着说就合并重识别。
        fcfg = cfg.get("followup", {}) if isinstance(cfg.get("followup"), dict) else {}
        self.followup_enabled = bool(fcfg.get("enabled", True))
        self.followup_wait_ms = int(fcfg.get("wait_ms", 1200))
        self.followup_min_chars = int(fcfg.get("min_chars", 8))

        # 说了话却被 ASR 丢弃（短噪声/幻觉）时给一句口头反馈，且限频，
        # 免得连续误触发时一直“抢话”。
        fbcfg = cfg.get("feedback", {}) if isinstance(cfg.get("feedback"), dict) else {}
        self.feedback_enabled = bool(fbcfg.get("enabled", True))
        self.feedback_min_s = float(fbcfg.get("min_speech_s", 0.8))
        self.feedback_cooldown_s = float(fbcfg.get("cooldown_s", 6.0))
        self._last_notice_at = 0.0
        self._last_span_s = 0.0
        self._last_voiced_s = 0.0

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
    async def _capture_utterance(self, wait_trigger_ms: int | None = None) -> np.ndarray | None:
        """采一句话。

        wait_trigger_ms 非空时只在这段时间内等"开口"，没等到就直接返回 None
        （用于语义续说：先安静等一小段看用户是否接着说）。
        """
        chunk_ms = self.mic.chunk_ms
        preroll_chunks = max(1, self.preroll_ms // chunk_ms)
        silence_chunks = max(1, self.silence_ms // chunk_ms)
        min_speech_chunks = max(1, self.min_speech_ms // chunk_ms)
        max_chunks = int(self.max_utterance_s * 1000 / chunk_ms)
        deadline = (time.monotonic() + wait_trigger_ms / 1000.0) if wait_trigger_ms else None
        self._interrupted = False      # 每次重新监听都清掉上次的打断/让话标记

        preroll: list[np.ndarray] = []
        speech: list[np.ndarray] = []
        voiced = 0
        silent_run = 0
        triggered = False

        while self.running:
            frame = await self.mic.read(timeout=0.05 if deadline is not None else 0.5)
            if frame is None:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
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
                if deadline is not None and time.monotonic() >= deadline:
                    return None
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

        # 以"最后一个有声块"为准裁掉尾部静音：只留 tail_keep_ms 当收尾上下文。
        # voiced 用实时阈值判定（噪声环境里也能拦住短促噪声）。
        threshold = self.threshold()
        flags = [float(np.sqrt(np.mean(f.astype(np.float32) ** 2))) > threshold
                 for f in speech]
        voiced_idx = [i for i, v in enumerate(flags) if v]
        if len(voiced_idx) < min_speech_chunks:
            logger.debug("语音过短（%d 块），丢弃", len(voiced_idx))
            return None
        first_v, last_v = voiced_idx[0], voiced_idx[-1]
        tail_chunks = max(1, int(round(self.tail_keep_ms / chunk_ms)))
        speech = speech[: min(len(speech), last_v + 1 + tail_chunks)]

        raw = np.concatenate(speech)
        audio = to_16k_float(raw, self.mic.rate)
        # 时长指标分开记：span = 首尾有声块跨度（含句内停顿），给截断判定用；
        # 不再用 len(audio) 当"说了多久"，因为 audio 里还有前置缓冲和尾巴。
        self._last_voiced_s = len(voiced_idx) * chunk_ms / 1000.0
        self._last_span_s = (last_v - first_v + 1) * chunk_ms / 1000.0
        logger.info("捕获语音 %.2fs（有效语音 %.2fs，尾部静音保留 %dms）",
                    len(audio) / 16000, self._last_span_s, tail_chunks * chunk_ms)
        return audio

    # ==================== 一轮处理 ====================
    async def _handle_utterance(self, audio: np.ndarray) -> None:
        t0 = time.time()
        self._interrupted = False
        self._set_state("thinking")
        span_s = getattr(self, "_last_span_s", 0.0) or len(audio) / 16000

        result = await self.asr.transcribe(audio)
        text = (result.get("text") or "").strip()
        asr_ms = result.get("ms", 0)
        if not text:
            reason = result.get("filtered") or "空"
            logger.info("ASR 无有效文本（%s），回到监听", reason)
            await self._maybe_feedback(span_s, reason)
            self._set_state("listening")
            return

        # 语义续说：看着像没说完就先别提笔作答，安静再等一会儿；
        # 用户接着说就把两段拼起来重识别。这就是治"抢话"的关键一步。
        text, audio, span_s, asr_ms = await self._maybe_extend(text, audio, span_s, asr_ms)

        # 说了 1.8 秒（有效语音跨度）只出几个字 → 大概率前半句被端点切断。
        # 只对"看起来没说完"的文本触发，避免把短句/慢性子误判成截断。
        compact = re.sub(r"[\s，。！？,.!?；;：:、]", "", text)
        if _should_clarify(text, span_s, enabled=self.clarify_enabled,
                           min_utterance_s=self.clarify_min_s,
                           min_chars_per_s=self.clarify_ratio,
                           max_chars=self.clarify_max_chars):
            logger.info("疑似截断（有效语音 %.1fs 只识别出 %d 字：%s），请用户重说",
                        span_s, len(compact), text)
            await self._speak_notice("抱歉，我好像只听到后半句，你再说一遍？")
            self._set_state("listening")
            return

        logger.info("用户：%s (%.0fms)", text, asr_ms)
        # 注意：不在这里 flush 麦克风队列 —— 队列里可能是用户在思考/识别期间
        # 接着说的话，留着给播报前检查，发现对方在说就让出本轮（防抢话）。
        self._turn_started_at = t0
        self._first_audio_ms = None
        self._sentence_buf = ""
        self._tts_queue = asyncio.Queue()
        self._speaker_task = asyncio.create_task(self._speaker_loop(), name="speaker")

        try:
            turn = await self.orch.send_text(
                self.session_id, text, origin="voice",
                extra={"asr_ms": asr_ms, "utterance_s": round(span_s, 2)})
        finally:
            if self._tts_queue is not None:
                await self._tts_queue.put(None)
            if self._speaker_task:
                try:
                    await asyncio.wait_for(self._speaker_task, timeout=90)
                except asyncio.TimeoutError:
                    self._speaker_task.cancel()
                self._speaker_task = None

        if not self._interrupted:
            self.mic.set_muted(False)
            self.mic.flush()
        self.turns_done += 1
        # 首音指标在 send_text 返回后才产生，这里补写回轮次记录
        if self._first_audio_ms is not None:
            turn.metrics["first_audio_ms"] = self._first_audio_ms
            self.orch.store.finish_turn(turn, turn.status)
        self._set_state("listening")
        logger.info("本轮结束 state=%s 用时 %.1fs", turn.status, time.time() - t0)

    async def _maybe_extend(self, text: str, audio: np.ndarray, span_s: float,
                            asr_ms: float):
        """ASR 结果像是半句话时，等一小段时间看用户是否接着说。

        等到新语音就拼起来重识别一次；没等到就按原文继续。
        """
        if not (self.followup_enabled and span_s >= 0.4
                and _looks_incomplete(text, self.followup_min_chars)):
            return text, audio, span_s, asr_ms
        logger.info("疑似没说完（%s），再等 %dms 看是否续说",
                    text[-16:], self.followup_wait_ms)
        extra = await self._capture_utterance(wait_trigger_ms=self.followup_wait_ms)
        if extra is None or len(extra) < 1600:
            return text, audio, span_s, asr_ms
        extra_span = getattr(self, "_last_span_s", len(extra) / 16000)
        gap = np.zeros(int(16000 * 0.2), dtype=np.float32)
        merged = np.concatenate([audio, gap, extra])
        res2 = await self.asr.transcribe(merged)
        new_text = (res2.get("text") or "").strip()
        if not new_text:
            return text, audio, span_s, asr_ms
        logger.info("续说合并：%.1fs + %.1fs -> %s", span_s, extra_span, new_text[:60])
        return new_text, merged, span_s + 0.2 + extra_span, asr_ms + res2.get("ms", 0)

    async def _maybe_feedback(self, span_s: float, reason: str) -> None:
        """说了话却没有可用文本：给一句口头提示（带冷却，不连续抢话）。"""
        if not self.feedback_enabled or reason == "too_short":
            return
        if span_s < self.feedback_min_s:
            return
        now = time.time()
        if now - self._last_notice_at < self.feedback_cooldown_s:
            logger.info("ASR 无结果但冷却中，不重复提示")
            return
        self._last_notice_at = now
        logger.info("ASR 无结果（%s）但有效语音 %.2fs，提示重说", reason, span_s)
        await self._speak_notice("没听清，你再说一遍？")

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
            if not self._interrupted:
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
        # 防抢话：第一句播报出去之前，看看从采集结束到现在的麦克风队列里
        # 用户是不是又在说话。在说就把本轮让出去，队列里的语音留到下一轮。
        if self._first_audio_ms is None and self._pending_user_speech():
            logger.info("准备播报时发现用户还在说话，让出本轮（不抢话）")
            self.interrupt(keep_audio=True)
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
    def _pending_user_speech(self) -> bool:
        fn = getattr(self.mic, "pending_voiced_chunks", None)
        if fn is None:
            return False
        try:
            return fn(self.threshold()) >= self.trigger_chunks
        except Exception:
            return False

    def interrupt(self, keep_audio: bool = False) -> None:
        """热键/接口触发的 barge-in：停播 → 清队列 → 取消任务 → 回到监听。

        keep_audio=True 时不清麦克风队列（队列里是用户正在说的话，
        要留给下一轮采集，否则"让话"会让掉用户这半句）。
        """
        logger.info("用户打断")
        self._interrupted = True
        self.player.stop()
        self._drain_tts()
        self.mic.set_muted(False)
        if not keep_audio:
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

# ==================== 语义续说 / 截断判定 ====================

_SENTENCE_FINAL = ("。", "！", "？", "!", "?")
_ELLIPSIS = ("…", "...", "——", "--")
# 这些收尾词说明话还没讲完：逗号/顿号/冒号，或者吊在连接词/口头语上
_TRAILING_CUES = (
    "，", ",", "、", "：", ":", "；", ";",
    "然后", "就是", "因为", "所以", "但是", "不过", "而且", "还有", "那个", "这个",
    "比如说", "比如", "如果", "虽然", "或者", "以及", "接着", "另外", "同时", "并且",
    "的时候", "我想", "我想要", "我觉得", "麻烦你", "请你", "帮我", "能不能",
    "也就是说", "换句话说", "然后呢", "还有呢", "再就是", "吧,",
)


def _ends_sentence(text: str) -> bool:
    """文本是否以完整句末标点收尾（省略号不算说完）。"""
    t = (text or "").strip()
    if not t:
        return False
    if t.endswith(_ELLIPSIS):
        return False
    return t.endswith(_SENTENCE_FINAL) or (t.endswith(".") and not t.endswith(".."))


def _looks_incomplete(text: str, min_chars: int = 8) -> bool:
    """ASR 文本看起来像半句话 → 值得等一小段看用户是否接着说。"""
    t = (text or "").strip()
    if not t:
        return False
    if t.endswith(_ELLIPSIS):
        return True
    if _ends_sentence(t):
        return False
    if t.endswith(_TRAILING_CUES):
        return True
    # Whisper 一般会给完整句子加标点；没有任何句末标点且句子不短时，
    # 很可能是被端点切在了半句上。
    core = re.sub(r"[\s，。！？,.!?；;：:、]", "", t)
    return len(core) >= min_chars


def _should_clarify(text: str, span_s: float, *, enabled: bool = True,
                    min_utterance_s: float = 1.8, min_chars_per_s: float = 2.5,
                    max_chars: int = 12) -> bool:
    """是否该请用户重说（而不是拿半句话去猜）。

    三个条件同时成立才触发：时长够、字数少、语速慢得离谱；并且文本
    看起来没说完（已经有句号/问号收尾的短句不判截断）。
    """
    if not enabled:
        return False
    t = (text or "").strip()
    if not t or span_s < min_utterance_s:
        return False
    if _ends_sentence(t):
        return False
    compact = re.sub(r"[\s，。！？,.!?；;：:、]", "", t)
    if len(compact) > max_chars:
        return False
    return len(compact) / max(span_s, 0.1) < min_chars_per_s


def _clean_for_speech(text: str) -> str:
    text = _SPEAK_FILTER.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:220]
