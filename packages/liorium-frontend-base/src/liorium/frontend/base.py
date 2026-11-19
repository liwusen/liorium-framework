"""``FrontendBase``：后台任务与状态的小工具（可选，不强制继承）。

前端最常见的两件事：起一个收消息/发消息的常驻任务、把它的异常记进
``state`` / ``error``（池靠这两个字段汇报）。这里各给一个方法，避免每个前端重写
``try/except`` 与 ``done_callback``。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .handle import ConversationHandle
from .types import FrontendSpec

__all__ = ["FrontendBase"]

_LOG = logging.getLogger("liorium.frontend")


class FrontendBase:
    """最小实现骨架：子类覆盖 ``on_start`` / ``on_stop``。"""

    id: str = ""
    Config: type[Any] | None = None
    requires: tuple[str, ...] = ()

    def __init__(self, spec: FrontendSpec) -> None:
        self.spec = spec
        self.state = "new"
        self.error: str | None = None
        self._handle: ConversationHandle | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # -- 生命周期 -------------------------------------------------------

    async def start(self, handle: ConversationHandle) -> None:
        self.state = "starting"
        self._handle = handle
        try:
            await self.on_start(handle)
        except BaseException:
            self.state = "failed"
            raise
        self.state = "running"

    async def stop(self) -> None:
        if self.state in ("stopped", "new"):
            self.state = "stopped"
            return
        self.state = "stopping"
        try:
            await self.on_stop()
        finally:
            await self._cancel_tasks()
            self._handle = None
            self.state = "stopped"

    # -- 子类钩子 -------------------------------------------------------

    async def on_start(self, handle: ConversationHandle) -> None:  # pragma: no cover - 钩子
        raise NotImplementedError

    async def on_stop(self) -> None:  # pragma: no cover - 钩子
        return None

    # -- 任务 -----------------------------------------------------------

    def spawn(self, coro: Any, *, name: str | None = None) -> "asyncio.Task[Any]":
        """起一个受管任务；异常写进 ``error`` 并把 ``state`` 标成 ``failed``。"""
        task = asyncio.create_task(coro, name=name or f"frontend:{self.id}:{self.spec.conversation}")
        self._tasks.add(task)
        task.add_done_callback(self._on_done)
        return task

    def _on_done(self, task: "asyncio.Task[Any]") -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        self.error = f"{type(exc).__name__}: {exc}"
        if self.state not in ("stopped", "stopping"):
            self.state = "failed"
        _LOG.error(
            "前端任务失败 %s/%s: %s",
            self.id,
            self.spec.conversation,
            self.error,
            exc_info=exc,
        )

    async def _cancel_tasks(self) -> None:
        if not self._tasks:
            return
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    # -- 视图 -----------------------------------------------------------

    @property
    def handle(self) -> ConversationHandle:
        if self._handle is None:
            raise RuntimeError("前端尚未 start()，没有 ConversationHandle")
        return self._handle
