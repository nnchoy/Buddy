"""LLM 适配器：llama-server（OpenAI 兼容 /v1/chat/completions，SSE 流式）。

适配器只做一件事——把统一接口翻译成具体服务的调用方式，不做业务决策。
要换模型/换运行时，只改这个文件。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

import aiohttp

logger = logging.getLogger("adapters.llm")


class LlamaAdapter:
    def __init__(self, base_url: str, model: str = "local", timeout_s: float = 180,
                 disable_thinking: bool = True):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        # 关键：Qwen3 系默认会先输出 reasoning_content，语音场景下这段会吃光
        # max_tokens 且用户听到的是空回答。统一在请求里关掉思考。
        self.disable_thinking = disable_thinking
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_s)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def health(self) -> tuple[bool, str]:
        try:
            session = await self._get_session()
            async with session.get(f"{self.base_url}/models",
                                   timeout=aiohttp.ClientTimeout(total=4)) as r:
                if r.status != 200:
                    return False, f"HTTP {r.status}"
                data = await r.json()
                names = [m.get("id") or m.get("name") for m in data.get("data", [])]
                return True, f"model={names[0] if names else '?'}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    async def stream_chat(self, messages: list[dict[str, Any]],
                          on_delta: Callable[[str], None] | None = None,
                          tools: list[dict[str, Any]] | None = None,
                          max_tokens: int = 512,
                          temperature: float = 0.7,
                          cancel_check: Callable[[], None] | None = None,
                          ) -> dict[str, Any]:
        """返回 {text, tool_calls, first_token_ms}。

        流式增量通过 on_delta 同步回调交出去，由上层决定怎么用（UI、TTS 分句）。
        """
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if self.disable_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}

        session = await self._get_session()
        text_parts: list[str] = []
        reasoning_chars = 0
        tool_calls: dict[int, dict[str, Any]] = {}
        first_token_ms: float | None = None
        t0 = time.time()

        async with session.post(f"{self.base_url}/chat/completions", json=body) as resp:
            if resp.status != 200:
                detail = (await resp.text())[:400]
                raise RuntimeError(f"LLM HTTP {resp.status}: {detail}")

            async for raw in resp.content:
                if cancel_check:
                    cancel_check()
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                if delta.get("reasoning_content"):
                    reasoning_chars += len(delta["reasoning_content"])

                piece = delta.get("content")
                if piece:
                    if first_token_ms is None:
                        first_token_ms = round((time.time() - t0) * 1000, 1)
                    text_parts.append(piece)
                    if on_delta:
                        on_delta(piece)

                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls.setdefault(idx, {
                        "id": tc.get("id", ""), "type": "function",
                        "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]

        if reasoning_chars and not text_parts:
            logger.warning("模型只输出了 reasoning_content（%d 字），正文为空——"
                           "检查 chat_template_kwargs.enable_thinking 是否生效", reasoning_chars)
        return {
            "text": "".join(text_parts),
            "tool_calls": [tool_calls[k] for k in sorted(tool_calls)],
            "first_token_ms": first_token_ms,
        }
