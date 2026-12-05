"""avatar-interact 测试夹具：假 ``ConversationHandle``、假 VAD lease、前端工厂。

不是正式 API：只在 ``packages/liorium-avatar-interact/tests`` 里用。假句柄的
``deliver`` / ``interrupt`` / ``reset_dialog`` / ``send_to_realm`` 把调用投进线程安全
的 ``queue.Queue``，测试线程可以直接 ``get(timeout=...)`` 等断言。
"""

from __future__ import annotations

import asyncio
import queue
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from liorium.avatar_interact.frontend import AvatarFrontend
from liorium.frontend import FrontendSpec

DEFAULT_TOKEN = "s3cret"


class FakeHandle:
    """只实现前端会用到的那一小片 ``ConversationHandle``。"""

    def __init__(
        self,
        conversation: str = "alice",
        *,
        status: Mapping[str, Any] | None = None,
        usage: Mapping[str, Any] | None = None,
        skills: tuple[str, ...] = (),
    ) -> None:
        self.conversation = conversation
        self.status_snapshot: dict[str, Any] = dict(
            status or {"agent_id": "fake", "running": True}
        )
        self.usage_snapshot: dict[str, Any] = {
            "model": "fake::model",
            "context_tokens": 1024,
            "context_window": 128000,
            "compact_threshold": 96000,
            "context_stale": False,
            "context_reported": True,
            "totals": {"input_tokens": 10, "output_tokens": 20},
            **dict(usage or {}),
        }
        self.skill_names: tuple[str, ...] = tuple(skills)
        self.tool_list: tuple[str, ...] = ("read",)
        self.compactions: int = 0
        self.events_queue: asyncio.Queue[Any] = asyncio.Queue()
        self.outbound_queue: asyncio.Queue[Any] = asyncio.Queue()
        self.outbound_kwargs: dict[str, Any] = {}
        self.delivered: queue.Queue[Any] = queue.Queue()
        self.interrupts: queue.Queue[Any] = queue.Queue()
        self.resets: queue.Queue[Any] = queue.Queue()
        self.realm_calls: queue.Queue[Any] = queue.Queue()

    async def events(self):
        while True:
            item = await self.events_queue.get()
            if item is None:
                return
            yield item

    async def outbound(self, **kwargs: Any):
        self.outbound_kwargs = dict(kwargs)
        while True:
            item = await self.outbound_queue.get()
            if item is None:
                return
            yield item

    async def deliver(self, inbound: Any, *, origin: str | None = None) -> str:
        self.delivered.put(inbound)
        return inbound.message_id

    async def interrupt(self, *, reason: str = "user") -> bool:
        self.interrupts.put(reason)
        return True

    async def reset_dialog(self) -> None:
        self.resets.put(True)

    async def send_to_realm(
        self, realm_id: str, name: str, data: Mapping[str, Any] | None = None
    ) -> Any:
        self.realm_calls.put((realm_id, name, dict(data or {})))
        return None

    def status(self) -> dict[str, Any]:
        return dict(self.status_snapshot)

    async def usage(self) -> Any:
        from types import SimpleNamespace

        data = dict(self.usage_snapshot)
        data["context_ratio"] = (
            None
            if data.get("context_stale") or not data.get("context_window")
            else data["context_tokens"] / data["context_window"]
        )
        return SimpleNamespace(**data)

    async def compact(self) -> bool:
        self.compactions += 1
        return True

    async def list_vfs(self, path: str = "/") -> tuple[str, ...]:
        if path.rstrip("/") == "/skills":
            return self.skill_names
        return ()

    def tool_names(self) -> tuple[str, ...]:
        return self.tool_list


class FakeLease:
    """记录 acquire/wait/invoke/release，返回值可改。"""

    def __init__(self, result: Mapping[str, Any] | None = None) -> None:
        self.result = dict(result or {"probability": 0.75, "is_speech": True})
        self.acquired = 0
        self.released = 0
        self.ready_timeouts: list[float | None] = []
        self.invocations: list[Any] = []

    async def acquire(self) -> "FakeLease":
        self.acquired += 1
        return self

    async def wait_until_ready(self, timeout: float | None = None) -> None:
        self.ready_timeouts.append(timeout)

    async def invoke(self, data: Any, *, timeout: float | None = None) -> Any:
        self.invocations.append(data)
        return dict(self.result)

    def release(self) -> None:
        self.released += 1


class FakeManager:
    """只实现 ``require``；调用参数留给测试断言。"""

    def __init__(self, lease: FakeLease) -> None:
        self.lease = lease
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def require(
        self,
        name: str,
        requirer: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> FakeLease:
        self.calls.append((name, requirer, config))
        return self.lease


def make_frontend(
    tmp_path: Path,
    *,
    conversation: str = "alice",
    handle: FakeHandle | None = None,
    **config: Any,
) -> AvatarFrontend:
    """构造一个**未 start** 的前端（已注入假句柄），供 ``build_router`` 直接用。"""
    config.setdefault("token", DEFAULT_TOKEN)
    config.setdefault("models_dir", str(tmp_path / "models"))
    spec = FrontendSpec(id="avatar", conversation=conversation, config=config)
    frontend = AvatarFrontend(spec)
    frontend._handle = handle if handle is not None else FakeHandle(conversation)
    return frontend
