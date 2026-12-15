"""ASR 适配器：faster-whisper（本地离线，CPU 多线程）。

约束（实测）：
- 本机 CUDA 13，ctranslate2 需要 CUDA 12 的 cuBLAS，GPU 不可用 → device=cpu；
- 24 核实测 small 模型约 0.9s/句，够用；
- faster-whisper 是分段式，没有逐字临时结果。伪流式由 VAD 短句切分实现，
  真流式（sherpa-onnx）作为同接口的第二个实现，换适配器即可，不动核心。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any, Callable

import numpy as np

logger = logging.getLogger("adapters.asr")


def _normalize_hotwords(raw: Any) -> str | None:
    """hotwords 统一成一段提示文本。与 initial_prompt 不同，hotwords 不会
    被 Whisper 当成上文复读，适合放专有名词/术语（2026-12-14 实测有效）。"""
    if not raw:
        return None
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw if str(x).strip()]
        return "，".join(parts) if parts else None
    s = str(raw).strip()
    return s or None


def _cuda_dll_dirs() -> list[str]:
    """列出 site-packages 下 nvidia 分发的 CUDA 12 运行库目录（Windows）。"""
    import site
    import sys
    roots: list[str] = []
    try:
        roots.extend(site.getsitepackages())
    except Exception:
        pass
    roots.append(os.path.join(sys.prefix, "Lib", "site-packages"))
    roots.extend(p for p in sys.path if p.endswith("site-packages"))
    dirs: list[str] = []
    seen: set[str] = set()
    for root in roots:
        if not root or root in seen:
            continue
        seen.add(root)
        for pkg in ("cublas", "cuda_runtime", "cudnn"):
            for sub in ("bin", "lib"):
                d = os.path.normpath(os.path.join(root, "nvidia", pkg, sub))
                if os.path.isdir(d) and d not in dirs:
                    dirs.append(d)
    return dirs


def _register_cuda_dlls() -> list[str]:
    """让 ctranslate2 找到 CUDA 12 运行库（Windows）。

    nvidia-*-cu12 的 wheel 把 DLL 装在 site-packages/nvidia/<pkg>/bin 下；
    实测只加 PATH / add_dll_directory 时 ctranslate2 仍报
    "cublas64_12.dll is not found"，把它需要的 DLL 复制到 ctranslate2 包目录
    （它本来就自带 cudnn64_9.dll）才稳定。必须在导入 faster_whisper 之前调用。
    """
    dirs = _cuda_dll_dirs()
    for d in dirs:
        try:
            os.add_dll_directory(d)
        except Exception:
            pass
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    try:
        import importlib.util
        import shutil
        spec = importlib.util.find_spec("ctranslate2")
        if spec and spec.origin:
            target = os.path.dirname(spec.origin)
            for name in ("cublas64_12.dll", "cublasLt64_12.dll", "cudart64_12.dll"):
                dest = os.path.join(target, name)
                if os.path.exists(dest):
                    continue
                for d in dirs:
                    src = os.path.join(d, name)
                    if os.path.isfile(src):
                        shutil.copy2(src, dest)
                        break
    except Exception as e:      # 只读目录等场景：保持原样，让加载失败信息自己浮出来
        logger.debug("CUDA DLL 复制跳过: %s", e)
    return dirs


class WhisperAdapter:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.model_dir = cfg["model_dir"]
        self.device = cfg.get("device", "cpu")
        self.compute_type = cfg.get("compute_type", "float32")
        self.threads = int(cfg.get("threads", 16))
        # language: zh / en / auto。auto = 交给 Whisper 自己判语种
        # （识别前几百毫秒即可判定）；短句多的场景建议写死，判错代价比省事大。
        _lang = str(cfg.get("language", "zh") or "").strip().lower()
        self.language = None if _lang in ("auto", "", "none", "null") else _lang
        self.beam_size = int(cfg.get("beam_size", 1))
        self.initial_prompt = cfg.get("initial_prompt") or None
        self.hotwords = _normalize_hotwords(cfg.get("hotwords"))
        self.min_logprob = float(cfg.get("min_logprob", -1.0))
        self.max_no_speech = float(cfg.get("max_no_speech", 0.6))
        self._model = None
        self._lock = asyncio.Lock()

    # ---------- 加载 ----------
    def _load_sync(self):
        if str(self.device).startswith("cuda"):
            dirs = _register_cuda_dlls()
            logger.info("CUDA 运行库目录: %s", dirs or "（未找到 nvidia 包）")
        from faster_whisper import WhisperModel
        t0 = time.time()
        model = WhisperModel(self.model_dir, device=self.device,
                             compute_type=self.compute_type,
                             cpu_threads=self.threads, num_workers=1)
        load_s = time.time() - t0
        # GPU 首次推理要装载算子（实测约 5s），放在启动预热里做掉，
        # 不然用户第一句话会被白白拖慢。
        if str(self.device).startswith("cuda"):
            try:
                tw = time.time()
                segs, _ = model.transcribe(np.zeros(16000, dtype=np.float32),
                                           language=self.language, beam_size=1,
                                           without_timestamps=True, vad_filter=False)
                for _ in segs:
                    pass
                logger.info("Whisper GPU 预热 %.2fs", time.time() - tw)
            except Exception as e:
                logger.debug("Whisper 预热跳过: %s", e)
        logger.info("Whisper 加载完成 %.2fs (%s/%s) hotwords=%s",
                    load_s, self.device, self.compute_type,
                    self.hotwords or "无")
        return model

    async def ensure_loaded(self):
        async with self._lock:
            if self._model is None:
                self._model = await asyncio.get_running_loop().run_in_executor(
                    None, self._load_sync)
        return self._model

    async def health(self) -> tuple[bool, str]:
        try:
            await asyncio.wait_for(self.ensure_loaded(), timeout=120)
            return True, f"{self.device}/{self.compute_type} threads={self.threads}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 识别 ----------
    def _transcribe_sync(self, audio: np.ndarray) -> dict[str, Any]:
        assert self._model is not None
        kwargs: dict[str, Any] = dict(
            language=self.language,
            beam_size=self.beam_size,
            condition_on_previous_text=False,   # 关了才不会把上一句当上下文幻觉复读
            vad_filter=False,
            initial_prompt=self.initial_prompt,
            without_timestamps=True,
        )
        if self.hotwords:
            kwargs["hotwords"] = self.hotwords
        segments, _info = self._model.transcribe(audio, **kwargs)
        text = ""
        worst_logprob = 0.0
        max_no_speech = 0.0
        for seg in segments:
            text += seg.text
            worst_logprob = min(worst_logprob, float(getattr(seg, "avg_logprob", 0.0)))
            max_no_speech = max(max_no_speech, float(getattr(seg, "no_speech_prob", 0.0)))
        return {"text": text.strip(), "logprob": worst_logprob, "no_speech": max_no_speech}

    async def transcribe(self, audio: np.ndarray,
                         cancel_check: Callable[[], None] | None = None,
                         ) -> dict[str, Any]:
        """audio: float32, 16kHz, mono。返回 {text, ms, filtered}。

        必须在 ASR 层就把幻觉拦掉：垃圾文本喂给模型，模型只能瞎猜，
        表现出来的就是"她不明白我的意思"。
        """
        if audio is None or len(audio) < 1600:      # <0.1s 直接放弃
            return {"text": "", "ms": 0, "filtered": "too_short"}
        await self.ensure_loaded()
        loop = asyncio.get_running_loop()
        t0 = time.time()
        # faster-whisper 不支持中途取消，只能整句跑完再判断是否已被丢弃
        raw = await loop.run_in_executor(None, self._transcribe_sync, audio)
        ms = round((time.time() - t0) * 1000, 1)
        if cancel_check:
            cancel_check()

        duration = len(audio) / 16000
        text = raw["text"]
        reason = _hallucination_reason(text, duration, raw["logprob"], raw["no_speech"],
                                       no_speech_limit=self.max_no_speech,
                                       logprob_limit=self.min_logprob)
        if reason:
            logger.info("ASR 丢弃[%s] %.0fms: %s", reason, ms, text[:60])
            return {"text": "", "ms": ms, "filtered": reason}

        logger.info("ASR %.0fms: %s", ms, text[:60])
        return {"text": text, "ms": ms, "filtered": ""}


# ==================== 幻觉过滤 ====================
# Whisper 在真实麦克风下的失真不是随机噪声，而是有固定形态的几类，
# 用结构性判据拦比查词表靠谱（词表法此前把词表本身当成了识别结果）。
_BLOCKED_PHRASES = (
    "字幕", "谢谢观看", "请不吝", "点赞", "订阅", "转发给", "明镜与点点",
    "字幕由", "未经许可", "版权", "amara.org", "感谢收看", "以下为",
)
_REPEAT_UNIT = 4          # 4 字片段
_REPEAT_TIMES = 4         # 重复 4 次以上判循环
_FAST_CHARS_PER_S = 25.0  # 中文正常语速 4-6 字/秒


def _is_repetition_loop(text: str) -> bool:
    compact = re.sub(r"[\s，。！？、,.!?；;：:]+", "", text)
    if len(compact) < 10:
        return False
    if len(set(compact)) / len(compact) < 0.35:
        return True
    for i in range(len(compact) - _REPEAT_UNIT):
        unit = compact[i:i + _REPEAT_UNIT]
        if compact.count(unit) >= _REPEAT_TIMES:
            return True
    return False


def _hallucination_reason(text: str, duration_s: float, logprob: float,
                          no_speech: float, no_speech_limit: float,
                          logprob_limit: float) -> str:
    """返回丢弃原因；空串表示通过。"""
    t = (text or "").strip()
    if not t:
        return "empty"
    low = t.lower()
    for phrase in _BLOCKED_PHRASES:
        if phrase in low:
            return f"phrase:{phrase}"
    if duration_s > 0.5 and len(re.sub(r"[\s，。！？,.!?]", "", t)) / duration_s > _FAST_CHARS_PER_S:
        return "too_fast"      # 1.8 秒说出 30 个字，物理上不可能
    if _is_repetition_loop(t):
        return "repeat_loop"
    if no_speech > no_speech_limit and logprob < -0.6:
        return "silence"
    if logprob < logprob_limit:
        return "low_conf"
    return ""
