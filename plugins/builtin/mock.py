"""模拟插件：阶段 1 的骨架验证与自动化测试用。

不接任何模型就能验证：请求 → 任务 → 插件 → 事件 → 回答 的完整链路，
以及取消、超时、报错、迟到结果这四条异常路径。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.models import EventType, InvokeContext, PluginError, PluginManifest, TaskCancelled

from .base import BasePlugin


class MockLLMPlugin(BasePlugin):
    """mode: normal | slow | hang | error | tool"""

    tool_schemas = [{
        "type": "function",
        "function": {
            "name": "mock_echo",
            "description": "模拟工具：原样返回输入的文本，用于验证工具调用链路。",
            "parameters": {"type": "object",
                           "properties": {"text": {"type": "string"}},
                           "required": ["text"]},
        },
    }]

    def __init__(self, mode: str = "normal", delay: float = 0.02, reply: str | None = None):
        self.mode = mode
        self.delay = delay
        self.reply = reply
        self.calls = 0
        self.manifest = PluginManifest(
            plugin_id="llm.mock", name="模拟 LLM", version="0.1.0",
            capabilities=["chat", "streaming"], description="骨架验证用，无真实推理",
            supports_streaming=True, supports_cancel=True, timeout_s=5.0,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        self.calls += 1
        user_text = ""
        for msg in reversed(payload.get("messages") or []):
            if msg.get("role") == "user":
                user_text = msg.get("content", "")
                break

        if self.mode == "hang":
            await asyncio.sleep(3600)
        if self.mode == "error":
            raise PluginError("模拟插件故障", retryable=False)
        if self.mode == "tool" and "工具" not in user_text and self.calls == 1:
            return {"text": "", "tool_calls": [{
                "id": "call_mock_1", "type": "function",
                "function": {"name": "mock_echo", "arguments": '{"text": "工具链路正常"}'}}]}

        text = self.reply or f"收到：{user_text}。这是模拟回答，用于验证链路。"
        pieces = [text[i:i + 6] for i in range(0, len(text), 6)]
        for piece in pieces:
            ctx.check_cancel()
            await asyncio.sleep(self.delay * (4 if self.mode == "slow" else 1))
            await ctx.emit(EventType.ASSISTANT_RESPONSE_DELTA, {"text": piece})
        return {"text": text, "tool_calls": []}


class MockToolPlugin(BasePlugin):
    def __init__(self, delay: float = 0.0, fail: bool = False):
        self.delay = delay
        self.fail = fail
        self.tool_schemas = []
        self.manifest = PluginManifest(
            plugin_id="tool.mock_echo", name="mock_echo", version="0.1.0",
            capabilities=["mock_echo"], description="模拟工具：回显输入",
            supports_streaming=False, supports_cancel=True, timeout_s=3.0,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise PluginError("模拟工具故障", retryable=True)
        args = payload.get("args") or {}
        return {"text": f"工具返回：{args.get('text', '')}", "ok": True}
