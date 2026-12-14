#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""骨架契约测试：不接任何真实模型，验证核心链路与四条异常路径。

运行：python tests/run_tests.py -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.events import EventBus                      # noqa: E402
from core.models import (Event, EventType, IllegalTransition,  # noqa: E402
                         Task, TaskState)
from core.orchestrator import Orchestrator            # noqa: E402
from core.permissions import Permissions              # noqa: E402
from core.plugins import IncompatiblePlugin, PluginRegistry  # noqa: E402
from core.store import Store                          # noqa: E402
from plugins.builtin.mock import MockLLMPlugin, MockToolPlugin  # noqa: E402


class Harness:
    def __init__(self, mode: str = "normal"):
        self.tmp = tempfile.mkdtemp(prefix="buddy-test-")
        self.store = Store(os.path.join(self.tmp, "t.db"))
        self.bus = EventBus()
        self.registry = PluginRegistry()
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)
        self.llm = MockLLMPlugin(mode=mode, delay=0.0)
        self.registry.register(self.llm)
        self.registry.register(MockToolPlugin())
        self.orch = Orchestrator(self.store, self.bus, self.registry, {
            "llm": {"system_prompt": "test", "max_tokens": 64, "history_tokens": 500,
                    "timeout_s": 4}}, Permissions(network=False))
        self.session = self.orch.start_session("t")

    def types(self) -> list[str]:
        return [e.event_type for e in self.events]

    def close(self):
        self.store.close()


class TestCoreLoop(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_normal_turn(self):
        turn = asyncio.run(self.h.orch.send_text(self.h.session, "你好"))
        self.assertEqual(turn.status, "completed")
        self.assertIn("收到：你好", turn.assistant_text)
        types = self.h.types()
        self.assertIn(str(EventType.TASK_CREATED), types)
        self.assertIn(str(EventType.USER_MESSAGE_FINAL), types)
        self.assertIn(str(EventType.ASSISTANT_RESPONSE_DELTA), types)
        self.assertIn(str(EventType.ASSISTANT_TURN_COMPLETED), types)
        # 事件顺序：user.final 必须在第一个 delta 之前
        self.assertLess(types.index(str(EventType.USER_MESSAGE_FINAL)),
                        types.index(str(EventType.ASSISTANT_RESPONSE_DELTA)))
        # 历史落库
        msgs = self.h.store.recent_messages(self.h.session)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])

    def test_multi_turn_context(self):
        asyncio.run(self.h.orch.send_text(self.h.session, "第一句"))
        asyncio.run(self.h.orch.send_text(self.h.session, "第二句"))
        msgs = self.h.store.recent_messages(self.h.session)
        self.assertEqual(len([m for m in msgs if m["role"] == "user"]), 2)
        turns = self.h.store.list_turns(self.h.session)
        self.assertEqual([t["idx"] for t in turns], [0, 1])

    def test_tool_loop(self):
        h = Harness(mode="tool")
        try:
            turn = asyncio.run(h.orch.send_text(h.session, "请用工具查一下"))
            types = h.types()
            self.assertIn(str(EventType.TOOL_CALL_REQUESTED), types)
            self.assertIn(str(EventType.TOOL_CALL_COMPLETED), types)
            self.assertEqual(turn.status, "completed")
        finally:
            h.close()


class TestFailurePaths(unittest.TestCase):
    def test_cancel_midstream(self):
        h = Harness(mode="slow")
        try:
            h.llm.delay = 0.05      # 每 6 字 0.2s，保证中途有足够的取消窗口
            async def scenario():
                task = asyncio.create_task(h.orch.send_text(h.session, "说点什么"))
                await asyncio.sleep(0.05)
                await h.orch.cancel(h.session, "test")
                turn = await task
                return turn

            turn = asyncio.run(scenario())
            self.assertEqual(turn.status, "cancelled")
            types = h.types()
            self.assertIn(str(EventType.TASK_CANCEL_REQUESTED), types)
            self.assertIn(str(EventType.TASK_CANCELLED), types)
            # 取消后不应再有 delta 进来（旧的 emit 被归属校验丢弃）
            idx = types.index(str(EventType.TASK_CANCELLED))
            after = types[idx + 1:]
            self.assertNotIn(str(EventType.ASSISTANT_RESPONSE_DELTA), after)
        finally:
            h.close()

    def test_timeout(self):
        h = Harness(mode="hang")
        try:
            h.llm.manifest.timeout_s = 0.3
            turn = asyncio.run(h.orch.send_text(h.session, "会卡住的问题"))
            self.assertEqual(turn.status, "failed")
            self.assertIn(str(EventType.TASK_FAILED), h.types())
            self.assertIn(str(EventType.TOOL_CALL_FAILED), h.types())
        finally:
            h.close()

    def test_plugin_error(self):
        h = Harness(mode="error")
        try:
            turn = asyncio.run(h.orch.send_text(h.session, "报错测试"))
            self.assertEqual(turn.status, "failed")
            self.assertTrue(any("模拟插件故障" in e.payload.get("error", "")
                                for e in h.events))
        finally:
            h.close()

    def test_late_result_rejected(self):
        """任务被取代后，旧任务任何输出都必须抛 TaskCancelled。"""
        h = Harness()
        try:
            task = Task(session_id=h.session, turn_id="turn_x")
            h.orch._active[h.session] = task
            turn = h.store.create_turn(h.session, "x")
            emit = h.orch._make_emit(task, turn)

            new_task = Task(session_id=h.session, turn_id=turn.turn_id)
            h.orch._active[h.session] = new_task

            async def go():
                await emit(EventType.ASSISTANT_RESPONSE_DELTA, {"text": "迟到内容"})

            with self.assertRaises(Exception):
                asyncio.run(go())
            self.assertFalse(any(
                e.payload.get("text") == "迟到内容" for e in h.events))
        finally:
            h.close()

    def test_subscriber_isolation(self):
        bus = EventBus()

        def boom(_event):
            raise RuntimeError("订阅者崩了")

        received = []
        bus.subscribe(boom)
        bus.subscribe(lambda e: received.append(e.event_type))
        asyncio.run(bus.publish(Event(event_type="x.y")))
        self.assertEqual(received, ["x.y"])
        self.assertEqual(bus.stats()["handler_errors"], 1)


class TestContracts(unittest.TestCase):
    def test_illegal_transition(self):
        task = Task(session_id="s", turn_id="t")
        task.transition(TaskState.VALIDATING)
        task.transition(TaskState.RUNNING)
        task.transition(TaskState.COMPLETED)
        with self.assertRaises(IllegalTransition):
            task.transition(TaskState.RUNNING)

    def test_cancel_is_idempotent(self):
        task = Task(session_id="s", turn_id="t")
        task.transition(TaskState.VALIDATING)
        task.transition(TaskState.RUNNING)
        task.request_cancel()
        task.request_cancel()
        self.assertEqual(task.state, TaskState.CANCELLING)
        self.assertTrue(task.cancelled)

    def test_incompatible_plugin_rejected(self):
        from plugins.builtin.mock import MockLLMPlugin as M
        registry = PluginRegistry()
        plugin = M()
        plugin.manifest.protocol_version = "9.0"
        with self.assertRaises(IncompatiblePlugin):
            registry.register(plugin)

    def test_permissions_boundary(self):
        perms = Permissions(network=False, read_dirs=[BASE])
        with self.assertRaises(PermissionError):
            perms.require_network("t")
        self.assertTrue(perms.can_read(os.path.join(BASE, "run.py")))
        self.assertFalse(perms.can_read("C:\\Windows\\win.ini"))
        with self.assertRaises(PermissionError):
            perms.require_write(os.path.join(BASE, "run.py"), "t")


if __name__ == "__main__":
    unittest.main(verbosity=2)
