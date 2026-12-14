"""插件基类：把核心契约里重复的部分收拢，插件实现只管业务。"""

from __future__ import annotations

from typing import Any

from core.models import InvokeContext, PluginManifest
from core.plugins import Plugin


class BasePlugin(Plugin):
    manifest: PluginManifest
    tool_schemas: list[dict[str, Any]] = []

    def __init__(self) -> None:
        if not getattr(self, "manifest", None):
            raise ValueError("插件必须定义 manifest")

    async def health_check(self) -> tuple[bool, str]:
        return True, "ok"

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        raise NotImplementedError
