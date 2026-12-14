"""插件：联网与实时数据工具（搜索、读网页、行情、天气）。

全部走 HTML 抓取，不需要 API Key。网络访问前必须过 ctx.permissions 检查；
网页正文视为不可信数据（只作为材料交给模型，不当指令执行）。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from core.models import InvokeContext, PluginError, PluginManifest

from .base import BasePlugin

logger = logging.getLogger("plugins.tools")


def _fn(name: str, desc: str, params: dict[str, Any]) -> dict[str, Any]:
    required = [k for k, v in params.items() if v.get("_required")]
    props = {k: {kk: vv for kk, vv in v.items() if kk != "_required"}
             for k, v in params.items()}
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


class ToolPlugin(BasePlugin):
    """一个工具一个实例，handler 在线程池里跑（同步 requests）。"""

    def __init__(self, plugin_id: str, name: str, capability: str, description: str,
                 params: dict[str, Any], handler: Callable[[dict[str, Any]], str],
                 needs_network: bool = True, timeout_s: float = 25.0):
        self.tool_name = name
        self.handler = handler
        self.needs_network = needs_network
        self.tool_schemas = [_fn(name, description, params)]
        self.manifest = PluginManifest(
            plugin_id=plugin_id, name=name, version="0.1.0",
            capabilities=[capability], description=description,
            permissions=["network"] if needs_network else [],
            supports_streaming=False, supports_cancel=False, timeout_s=timeout_s,
        )

    async def invoke(self, payload: dict[str, Any], ctx: InvokeContext) -> dict[str, Any]:
        if self.needs_network and ctx.permissions is not None:
            try:
                ctx.permissions.require_network(self.tool_name)
            except PermissionError as e:
                raise PluginError(str(e))

        args = payload.get("args") or {}
        ctx.check_cancel()
        loop = asyncio.get_running_loop()
        try:
            text = await loop.run_in_executor(None, self.handler, args)
        except Exception as e:
            raise PluginError(f"{self.tool_name} 执行失败: {type(e).__name__}: {e}",
                              retryable=True)
        ctx.check_cancel()
        return {"text": text, "tool": self.tool_name}


# ==================== 具体工具 ====================

def build_search_plugins() -> list[ToolPlugin]:
    from adapters import search_web

    def do_search(args: dict[str, Any]) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "搜索关键词为空。"
        results = search_web.search(query, n=6)
        return search_web.format_for_model(query, results)

    def do_read(args: dict[str, Any]) -> str:
        url = (args.get("url") or "").strip()
        if not url.startswith("http"):
            # 报错必须"指路"，否则模型拿同样的参数重试到轮次超限（实测过）。
            return ("这不是网页地址，read_page 只能读 http(s) 页面。"
                    "本地目录请用 list_dir(path=…)，本地文件用 "
                    "read_local_file(path=…)，找文件名用 find_files。")
        return search_web.fetch_page(url, max_chars=2500)

    def do_stock(args: dict[str, Any]) -> str:
        target = (args.get("name") or "").strip()
        if not target:
            return "股票名称为空。"
        quote = search_web.stock_quote(target)
        return (quote + "\n\n以上是实时行情，请直接引用具体数字回答。") if quote \
            else f"没找到「{target}」的行情数据。"

    def do_weather(args: dict[str, Any]) -> str:
        city = (args.get("city") or "北京").strip()
        try:
            return search_web.weather(city, int(args.get("day", 0)))
        except Exception as e:
            return f"天气查询失败: {e}"

    return [
        ToolPlugin("tool.web_search", "web_search", "web_search",
                   "联网搜索网页，返回标题、摘要和链接。适合查新闻、事实、实时信息。",
                   {"query": {"type": "string", "description": "搜索关键词", "_required": True}},
                   do_search),
        ToolPlugin("tool.read_page", "read_page", "read_page",
                   "读取指定网页的正文内容（纯文本）。当搜索结果摘要不够时使用。",
                   {"url": {"type": "string", "description": "http(s) 网址", "_required": True}},
                   do_read),
        ToolPlugin("tool.stock_quote", "stock_quote", "stock_quote",
                   "查询 A 股/港股实时行情（价格、涨跌幅、成交额）。",
                   {"name": {"type": "string", "description": "股票名称或代码", "_required": True}},
                   do_stock),
        ToolPlugin("tool.weather", "weather", "weather",
                   "查询城市天气。day=0 今天，1 明天，2 后天。",
                   {"city": {"type": "string", "description": "城市名", "_required": True},
                    "day": {"type": "integer", "description": "0/1/2", "default": 0}},
                   do_weather),
    ]
