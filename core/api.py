"""本地 API：HTTP + WebSocket。

UI 只通过这里和核心通信，不直接碰编排器内部状态。
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from aiohttp import WSMsgType, web

from .events import EventBus
from .models import Event, EventType, TaskState

logger = logging.getLogger("core.api")


class ApiServer:
    def __init__(self, orchestrator, bus: EventBus, registry, voice_loop,
                 settings: dict[str, Any], web_dir: str, on_shutdown=None):
        self.orch = orchestrator
        self.bus = bus
        self.registry = registry
        self.voice = voice_loop
        self.settings = settings
        self.web_dir = web_dir
        self.on_shutdown = on_shutdown
        self._clients: set[web.WebSocketResponse] = set()
        self._runner: web.AppRunner | None = None

    # ==================== 装配 ====================
    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/api/state", self.handle_state)
        app.router.add_post("/api/chat", self.handle_chat)
        app.router.add_post("/api/cancel", self.handle_cancel)
        app.router.add_post("/api/voice/start", self.handle_voice_start)
        app.router.add_post("/api/voice/stop", self.handle_voice_stop)
        app.router.add_post("/api/voice/interrupt", self.handle_voice_interrupt)
        app.router.add_post("/api/shutdown", self.handle_shutdown)
        app.router.add_get("/ws", self.handle_ws)
        app.router.add_static("/static/", self.web_dir, show_index=False)
        self.bus.subscribe(self._broadcast, None)
        return app

    async def start(self) -> None:
        cfg = self.settings.get("server", {})
        host = cfg.get("host", "127.0.0.1")
        port = int(cfg.get("port", 8765))
        app = self.build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        logger.info("本地 API 就绪: http://%s:%d", host, port)

    async def stop(self) -> None:
        for ws in list(self._clients):
            try:
                await ws.close()
            except Exception:
                pass
        if self._runner:
            await self._runner.cleanup()

    # ==================== 路由 ====================
    async def handle_index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(os.path.join(self.web_dir, "index.html"))

    async def handle_state(self, request: web.Request) -> web.Response:
        session_id = request.query.get("session_id") or (self.voice.session_id if self.voice else "")
        voice_status = self.voice.status() if self.voice else {"running": False}
        return web.json_response({
            "ok": True,
            "plugins": self.registry.manifests(),
            "capabilities": self.registry.capabilities(),
            "bus": self.bus.stats(),
            "voice": voice_status,
            "session_id": session_id,
            "sessions": self.orch.store.list_sessions(5),
            "permissions": self.orch.permissions.to_dict(),
        })

    async def handle_chat(self, request: web.Request) -> web.Response:
        body = await request.json()
        text = (body.get("text") or "").strip()
        session_id = body.get("session_id") or ""
        # 界面语言：go 决定 system prompt 与日期格式，语音链路直接沿用
        self.apply_lang(body.get("lang"))
        if not text:
            return web.json_response({"ok": False, "code": "empty", "error": "空输入"},
                                     status=400)

        task = self.orch.active_task(session_id) if session_id else None
        if task is not None and not task.terminal:
            return web.json_response(
                {"ok": False, "code": "busy", "error": "正在处理上一轮，请先打断或等待",
                 "task_id": task.task_id},
                status=409)

        turn = await self.orch.send_text(session_id, text, origin="text",
                                         lang=self.orch.ui_lang)
        return web.json_response({"ok": True, "turn": turn.to_dict(),
                                  "session_id": turn.session_id})

    def apply_lang(self, lang: Any) -> None:
        """把界面语言写进 orchestrator。非法/空值一律忽略，保持上一次的语言。"""
        s = str(lang or "").strip().lower()
        if s.startswith("en"):
            self.orch.ui_lang = "en"
        elif s.startswith("zh"):
            self.orch.ui_lang = "zh"

    async def handle_cancel(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        session_id = body.get("session_id") or self._pick_session()
        ok = await self.orch.cancel(session_id, "api")
        if self.voice:
            self.voice.player.stop()
        return web.json_response({"ok": ok, "session_id": session_id})

    def _pick_session(self) -> str:
        """没传 session 时，取正在跑的那个；再退化到语音会话。"""
        active = self.orch.active_sessions()
        if active:
            return active[0]
        if self.voice is not None:
            return self.voice.session_id
        sessions = self.orch.store.list_sessions(1)
        return sessions[0]["session_id"] if sessions else ""

    async def handle_voice_start(self, request: web.Request) -> web.Response:
        if self.voice is None:
            return web.json_response({"ok": False, "error": "语音模块未装配"}, status=503)
        started = self.voice.request_start()
        if started:
            return web.json_response({"ok": True, "state": "starting"})
        return web.json_response({"ok": True, "state": "already_running"})

    async def handle_voice_stop(self, request: web.Request) -> web.Response:
        if self.voice:
            await self.voice.stop()
        return web.json_response({"ok": True})

    async def handle_voice_interrupt(self, request: web.Request) -> web.Response:
        if self.voice:
            self.voice.interrupt()
        return web.json_response({"ok": True})

    async def handle_shutdown(self, request: web.Request) -> web.Response:
        """界面「退出」按钮：先回响应，再让主循环收尾退出。

        延迟 0.25 秒是留给 HTTP 响应写完，否则连接会被硬断。
        """
        if self.on_shutdown:
            asyncio.get_running_loop().call_later(0.25, self.on_shutdown)
            return web.json_response({"ok": True, "state": "shutting_down"})
        return web.json_response({"ok": False, "error": "未配置关闭回调"}, status=503)

    # ==================== WebSocket ====================
    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        self._clients.add(ws)
        await ws.send_json({"event_type": "system.hello",
                            "payload": {"plugins": self.registry.manifests(),
                                        "voice": self.voice.status() if self.voice else {}}})

        async def _drain() -> None:
            while True:
                await asyncio.sleep(0.2)
                if ws.closed:
                    return

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = msg.json()
                    except Exception:
                        continue
                    if data.get("action") == "interrupt":
                        if self.voice:
                            self.voice.interrupt()
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._clients.discard(ws)
        return ws

    def _broadcast(self, event: Event) -> None:
        if not self._clients:
            return
        payload = event.to_dict()
        for ws in list(self._clients):
            if ws.closed:
                self._clients.discard(ws)
                continue
            asyncio.create_task(self._safe_send(ws, payload))

    async def _safe_send(self, ws: web.WebSocketResponse, payload: dict) -> None:
        try:
            await ws.send_json(payload)
        except Exception:
            self._clients.discard(ws)
