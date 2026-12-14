"""核心数据结构：Session / Turn / Task / Event / PluginManifest。

对应实施方案 3.2、3.3、3.4 三节的契约定义。任何模块之间传递数据都用这些结构，
不允许各自发明一套。
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

PROTOCOL_VERSION = "1.0"


# ==================== ID ====================

def new_id(prefix: str) -> str:
    """短 ID，便于日志阅读：t_1a2b3c4d"""
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


# ==================== 任务状态机 ====================

class TaskState(str, enum.Enum):
    CREATED = "created"
    VALIDATING = "validating"
    RUNNING = "running"
    WAITING_FOR_USER = "waiting_for_user"
    WAITING_FOR_TOOL = "waiting_for_tool"
    COMPLETED = "completed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


# 合法迁移表，非法迁移直接抛异常，避免状态乱跳导致"旧结果污染新轮次"
_ALLOWED: dict[TaskState, set[TaskState]] = {
    TaskState.CREATED: {TaskState.VALIDATING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.VALIDATING: {TaskState.RUNNING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.RUNNING: {
        TaskState.WAITING_FOR_USER, TaskState.WAITING_FOR_TOOL,
        TaskState.COMPLETED, TaskState.FAILED, TaskState.TIMED_OUT,
        TaskState.CANCELLING,
    },
    TaskState.WAITING_FOR_USER: {TaskState.RUNNING, TaskState.CANCELLING, TaskState.FAILED},
    TaskState.WAITING_FOR_TOOL: {TaskState.RUNNING, TaskState.CANCELLING, TaskState.FAILED,
                                 TaskState.TIMED_OUT},
    TaskState.CANCELLING: {TaskState.CANCELLED},
    # 终态
    TaskState.COMPLETED: set(),
    TaskState.CANCELLED: set(),
    TaskState.FAILED: set(),
    TaskState.TIMED_OUT: set(),
}

TERMINAL_STATES = {TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED, TaskState.TIMED_OUT}


class IllegalTransition(RuntimeError):
    pass


# ==================== Turn ====================

@dataclass
class Turn:
    session_id: str
    index: int
    turn_id: str = field(default_factory=lambda: new_id("turn"))
    task_id: str = ""
    user_text: str = ""
    assistant_text: str = ""
    origin: str = "text"          # text | voice | tool
    status: str = "created"       # created | running | completed | cancelled | failed
    created_at: float = field(default_factory=time.time)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "index": self.index,
            "task_id": self.task_id,
            "user_text": self.user_text,
            "assistant_text": self.assistant_text,
            "origin": self.origin,
            "status": self.status,
            "created_at": self.created_at,
            "metrics": self.metrics,
        }


# ==================== Task ====================

@dataclass
class Task:
    session_id: str
    turn_id: str
    task_id: str = field(default_factory=lambda: new_id("task"))
    state: TaskState = TaskState.CREATED
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    error: str = ""
    cancel_reason: str = ""
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    metrics: dict[str, Any] = field(default_factory=dict)

    def transition(self, new_state: TaskState) -> None:
        if self.state == new_state:
            return
        if new_state not in _ALLOWED[self.state]:
            raise IllegalTransition(f"{self.state.value} -> {new_state.value} (task {self.task_id})")
        self.state = new_state
        if new_state in TERMINAL_STATES:
            self.finished_at = time.time()

    def request_cancel(self, reason: str = "user") -> None:
        """幂等：终态再取消无副作用。"""
        if self.state in TERMINAL_STATES:
            return
        self.cancel_reason = reason
        self.transition(TaskState.CANCELLING)
        self.cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set() or self.state in (
            TaskState.CANCELLING, TaskState.CANCELLED)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "state": self.state.value,
            "error": self.error,
            "cancel_reason": self.cancel_reason,
            "metrics": self.metrics,
        }


# ==================== Event ====================

class EventType(enum.StrEnum):
    """事件类型。StrEnum 保证 str() 即字符串值，直接和字符串比较、序列化都安全。"""
    # 用户输入
    USER_INPUT_STARTED = "user.input.started"
    AUDIO_PARTIAL_TRANSCRIPT = "audio.partial_transcript"
    USER_MESSAGE_FINAL = "user.message.final"
    # 助手输出
    ASSISTANT_RESPONSE_DELTA = "assistant.response.delta"
    ASSISTANT_TURN_COMPLETED = "assistant.turn.completed"
    # 工具
    TOOL_CALL_REQUESTED = "tool.call.requested"
    TOOL_CALL_PROGRESS = "tool.call.progress"
    TOOL_CALL_COMPLETED = "tool.call.completed"
    TOOL_CALL_FAILED = "tool.call.failed"
    # 音频
    ASSISTANT_AUDIO_CHUNK = "assistant.audio.chunk"
    ASSISTANT_AUDIO_STARTED = "assistant.audio.started"
    ASSISTANT_AUDIO_FINISHED = "assistant.audio.finished"
    # 任务生命周期
    TASK_CREATED = "task.created"
    TASK_CANCEL_REQUESTED = "task.cancel.requested"
    TASK_CANCELLED = "task.cancelled"
    TASK_FAILED = "task.failed"
    # 语音状态
    VOICE_STATE = "voice.state"
    VOICE_TRANSCRIPT_PARTIAL = "voice.transcript.partial"
    # 系统
    SYSTEM_LOG = "system.log"
    SYSTEM_HEALTH = "system.health"


@dataclass
class Event:
    event_type: str
    session_id: str = ""
    turn_id: str = ""
    task_id: str = ""
    source: str = "core"
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: new_id("evt"))
    timestamp: float = field(default_factory=time.time)
    correlation_id: str = ""
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "task_id": self.task_id,
            "source": self.source,
            "payload": self.payload,
            "timestamp": self.timestamp,
            "correlation_id": self.correlation_id,
            "protocol_version": self.protocol_version,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Event":
        return cls(
            event_type=d["event_type"],
            session_id=d.get("session_id", ""),
            turn_id=d.get("turn_id", ""),
            task_id=d.get("task_id", ""),
            source=d.get("source", "core"),
            payload=d.get("payload") or {},
            event_id=d.get("event_id") or new_id("evt"),
            timestamp=d.get("timestamp") or time.time(),
            correlation_id=d.get("correlation_id", ""),
            protocol_version=d.get("protocol_version", PROTOCOL_VERSION),
        )


# ==================== 插件契约 ====================

@dataclass
class PluginManifest:
    plugin_id: str
    name: str
    version: str = "0.1.0"
    protocol_version: str = PROTOCOL_VERSION
    capabilities: list[str] = field(default_factory=list)
    description: str = ""
    permissions: list[str] = field(default_factory=list)
    supports_streaming: bool = False
    supports_cancel: bool = False
    timeout_s: float = 60.0
    healthy: bool = True
    health_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "name": self.name,
            "version": self.version,
            "protocol_version": self.protocol_version,
            "capabilities": self.capabilities,
            "description": self.description,
            "permissions": self.permissions,
            "supports_streaming": self.supports_streaming,
            "supports_cancel": self.supports_cancel,
            "timeout_s": self.timeout_s,
            "healthy": self.healthy,
            "health_detail": self.health_detail,
        }


@dataclass
class InvokeContext:
    """插件调用时核心交给插件的全部上下文与权限边界。"""
    task: Task
    emit: Callable[[str, dict], Any]              # emit(event_type, payload)
    check_cancel: Callable[[], None]              # 取消时抛 TaskCancelled
    permissions: Any = None                        # Permissions 实例
    extra: dict[str, Any] = field(default_factory=dict)


class TaskCancelled(Exception):
    """任务被取消。所有长耗时组件必须尽快抛出它。"""


class PluginError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable
