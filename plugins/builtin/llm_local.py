"""插件：本地 LLM（把 llama-server 适配器包装成统一插件接口）。

这里只负责"把适配器的流翻译成事件"，不判断该不该调用、不记账。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.models import EventType, InvokeContext, PluginManifest, PluginError

from .base import BasePlugin


class LocalLLMPlugin(BasePlugin):
    tool_schemas: list[dict[str, Any]] = []

    def __init__(self, adapter):
        self.adapter = adapter
        self.manifest = PluginManifest(
            plugin_id="llm.local",
            name="本地 LLM (llama-server)",
            version="0.1.0",
            capabilities=["chat", "streaming"],
            description="OpenAI 兼容本地推理服务，Qwen-VL 27.2B Q4_K",
            permissions=["network:localhost"],
            supports_streaming=True,
            supports_cancel=True,
            timeout_s=180,
        )

    async def health_check(self):
        return await self.adapter.health()

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        messages = payload["messages"]
        tasks: list[asyncio.Task] = []
        buf: list[str] = []
        seq = {"n": 0}
        last_flush = {"t": time.time()}
        first_delta_ms: dict[str, float] = {}
        t0 = time.time()
        metrics = ctx.extra.get("metrics") or {}

        def flush() -> None:
            if not buf:
                return
            seq["n"] += 1
            text = "".join(buf)
            buf.clear()
            last_flush["t"] = time.time()
            if "first_delta_ms" not in metrics:
                metrics["first_delta_ms"] = round((last_flush["t"] - t0) * 1000, 1)
            tasks.append(asyncio.create_task(
                ctx.emit(EventType.ASSISTANT_RESPONSE_DELTA, {"text": text, "seq": seq["n"]})))

        def on_delta(piece: str) -> None:
            buf.append(piece)
            if len(buf) >= 8 or len("".join(buf)) >= 24 or (time.time() - last_flush["t"]) > 0.12:
                flush()

        try:
            result = await self.adapter.stream_chat(
                messages=messages,
                on_delta=on_delta,
                tools=payload.get("tools") or None,
                max_tokens=int(payload.get("max_tokens", 512)),
                temperature=float(payload.get("temperature", 0.7)),
                cancel_check=ctx.check_cancel,
            )
        except Exception as e:
            for t in tasks:
                t.cancel()
            raise PluginError(f"LLM 调用失败: {type(e).__name__}: {e}", retryable=True)

        flush()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        metrics["llm_ms"] = round((time.time() - t0) * 1000, 1)
        if result.get("first_token_ms"):
            metrics["first_token_ms"] = result["first_token_ms"]

        return {
            "text": result.get("text", ""),
            "tool_calls": result.get("tool_calls", []),
        }
