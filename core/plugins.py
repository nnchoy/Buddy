"""插件生命周期：注册、发现、能力清单、统一调用（含超时与取消）。

Doctrine（3.3 / 6）：
- 插件只依赖核心契约，不互相调用；
- 版本不兼容拒绝加载并说明原因；
- 插件崩溃或超时不得破坏核心。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .models import (EventType, InvokeContext, PluginError, PluginManifest,
                     PROTOCOL_VERSION, TaskCancelled)

logger = logging.getLogger("core.plugins")


class Plugin:
    manifest: PluginManifest

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        raise NotImplementedError

    async def health_check(self) -> tuple[bool, str]:
        return True, "ok"


class IncompatiblePlugin(RuntimeError):
    pass


class PluginRegistry:
    def __init__(self):
        self._plugins: dict[str, Plugin] = {}

    def register(self, plugin: Plugin) -> None:
        m = plugin.manifest
        if m.protocol_version.split(".")[0] != PROTOCOL_VERSION.split(".")[0]:
            raise IncompatiblePlugin(
                f"插件 {m.plugin_id} 协议版本 {m.protocol_version} 与核心 "
                f"{PROTOCOL_VERSION} 不兼容，已拒绝加载")
        if m.plugin_id in self._plugins:
            logger.warning("插件覆盖注册: %s", m.plugin_id)
        self._plugins[m.plugin_id] = plugin
        logger.info("插件注册: %s v%s 能力=%s", m.plugin_id, m.version, m.capabilities)

    def get(self, plugin_id: str) -> Plugin:
        try:
            return self._plugins[plugin_id]
        except KeyError:
            raise PluginError(f"插件未注册: {plugin_id}")

    def find_by_capability(self, capability: str) -> Plugin | None:
        for p in self._plugins.values():
            if capability in p.manifest.capabilities:
                return p
        return None

    def manifests(self) -> list[dict[str, Any]]:
        return [p.manifest.to_dict() for p in self._plugins.values()]

    def capabilities(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for p in self._plugins.values():
            for cap in p.manifest.capabilities:
                out.setdefault(cap, []).append(p.manifest.plugin_id)
        return out

    async def health(self) -> dict[str, Any]:
        results = {}
        for pid, p in self._plugins.items():
            try:
                ok, detail = await asyncio.wait_for(p.health_check(), timeout=10)
            except Exception as e:
                ok, detail = False, f"{type(e).__name__}: {e}"
            results[pid] = {"healthy": ok, "detail": detail}
        return results

    # ---------- 统一调用：超时 + 取消 + 审计 ----------
    async def call(self, plugin_id: str, payload: dict[str, Any], ctx: InvokeContext,
                   timeout_s: float | None = None) -> dict[str, Any]:
        plugin = self.get(plugin_id)
        m = plugin.manifest
        limit = timeout_s or m.timeout_s

        await ctx.emit(EventType.TOOL_CALL_REQUESTED, {
            "plugin_id": plugin_id,
            "payload": _safe_payload(payload),
            "timeout_s": limit,
            "supports_cancel": m.supports_cancel,
        })

        task = asyncio.create_task(plugin.invoke(payload, ctx), name=f"plugin:{plugin_id}")
        cancel_wait = asyncio.create_task(ctx.task.cancel_event.wait(), name="cancel-wait")
        try:
            done, _ = await asyncio.wait({task, cancel_wait}, timeout=limit,
                                         return_when=asyncio.FIRST_COMPLETED)
            if cancel_wait in done and task not in done:
                task.cancel()
                raise TaskCancelled(f"{plugin_id} 被取消")
            if task not in done:
                task.cancel()
                raise asyncio.TimeoutError(f"{plugin_id} 超过 {limit}s 未返回")
            result = task.result()
        except TaskCancelled:
            await ctx.emit(EventType.TOOL_CALL_FAILED, {"plugin_id": plugin_id, "reason": "cancelled"})
            raise
        except asyncio.TimeoutError as e:
            await ctx.emit(EventType.TOOL_CALL_FAILED, {"plugin_id": plugin_id,
                                                        "reason": "timeout", "detail": str(e)})
            raise PluginError(str(e), retryable=True)
        except Exception as e:
            await ctx.emit(EventType.TOOL_CALL_FAILED, {
                "plugin_id": plugin_id, "reason": type(e).__name__, "detail": str(e)[:300]})
            raise
        finally:
            cancel_wait.cancel()
            if not task.done():
                task.cancel()

        await ctx.emit(EventType.TOOL_CALL_COMPLETED, {
            "plugin_id": plugin_id, "result": _safe_payload(result)})
        return result


def _safe_payload(obj: Any, limit: int = 1200) -> Any:
    """事件里不放巨大的二进制或完整网页正文。"""
    if isinstance(obj, (bytes, bytearray)):
        return f"<bytes {len(obj)}>"
    if isinstance(obj, str) and len(obj) > limit:
        return obj[:limit] + f"...<+{len(obj) - limit}>"
    if isinstance(obj, dict):
        return {k: _safe_payload(v, limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_safe_payload(v, limit) for v in obj[:30]]
    return obj
