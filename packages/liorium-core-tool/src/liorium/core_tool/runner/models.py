"""Runner 抽象：执行请求 / 结果 / 句柄 / 协议。

设计目标（``docs/plans/2026-11-21-execute-runner-bridge.md``）：

- 前台只用 ``RunnerPool.run()``；
- 后台 / 流式以后直接拿 ``Runner.submit()`` 返回的 ``Execution``，不需要改工具层；
- 会话状态（``new`` / ``reused`` / ``reset`` / ``restarted`` / ``lost``）是结果的一部分，
  由 ``execute`` 决定是否展示。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Literal, Mapping, Protocol, runtime_checkable

Language = Literal["shell", "python"]
SessionState = Literal["new", "reused", "reset", "restarted", "lost"]


@dataclass(frozen=True, slots=True)
class RunnerSpec:
    """创建一个 Runner 所需的全部静态信息。"""

    language: Language
    shell: str = "auto"
    """``shell`` 语言下的选择：``auto`` / ``cmd`` / ``powershell`` / ``sh``。"""
    cwd: Path | None = None
    """会话初始工作目录；``None`` 用 ``workspace_root``。"""
    workspace_root: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    """基础环境变量（会叠加到 ``os.environ`` 上）。"""
    persistent: bool = True
    initial_state: SessionState = "new"
    """第一次执行时向工具披露的会话状态。"""
    bridge_env: Mapping[str, str] = field(default_factory=dict)
    """桥注入的额外环境变量（``LIORIUM_BRIDGE_*`` / ``PYTHONPATH`` / ``PATH``）。"""
    python: str | None = None
    """显式 Python 解释器；``None`` 由 resolver 解析。"""


@dataclass(frozen=True, slots=True)
class ExecRequest:
    """一次执行。"""

    code: str
    cwd: Path | None = None
    timeout: float | None = None
    env: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ExecResult:
    """一次执行的结果；``timed_out`` 只影响工具文案，不回传给模型。"""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    duration: float = 0.0
    session_state: SessionState = "reused"
    timed_out: bool = False
    cancelled: bool = False
    """是否被宿主取消（取消也返回正常结果，状态字段是权威）。"""
    tool_mm_refs: tuple[dict[str, str], ...] = ()
    """本次 Python cell 通过 ``toolMMOutput.put / putFile`` 追加的媒体引用 ``{kind, uri}``。"""
    label: str = ""
    """实际解释器 / shell 的展示名（池在返回前补上）。"""


@runtime_checkable
class Execution(Protocol):
    """一次已提交执行的句柄。

    前台直接 ``await wait()``；后台任务以后可以只保存句柄，随后 ``wait`` / ``cancel``。
    """

    async def wait(self, timeout: float | None = None) -> ExecResult:
        ...

    async def cancel(self, reason: str = "") -> None:
        ...


@runtime_checkable
class Runner(Protocol):
    """执行器：一次性或常驻。"""

    @property
    def label(self) -> str:
        """展示在 ``[Shell: ...]`` / ``[Python: ...]`` 首行。"""
        ...

    @property
    def alive(self) -> bool:
        ...

    def submit(self, request: ExecRequest) -> Execution:
        ...

    async def reset(self) -> None:
        ...

    async def aclose(self) -> None:
        ...


@runtime_checkable
class RunnerFactory(Protocol):
    def create(self, spec: RunnerSpec) -> Runner:
        ...


@dataclass(slots=True)
class CompletedExecution:
    """已经完成的结果句柄（错误路径 / 测试用）。"""

    result: ExecResult

    async def wait(self, timeout: float | None = None) -> ExecResult:
        del timeout
        return self.result

    async def cancel(self, reason: str = "") -> None:
        del reason


@dataclass(slots=True)
class TaskExecution:
    """把一个 asyncio.Task 包装成 Execution。"""

    task: asyncio.Task[ExecResult]
    cancel_cb: Callable[[], Awaitable[None]] | None = None
    """取消时先杀进程/会话；只 cancel task 不够（子进程会变孤儿）。"""

    async def wait(self, timeout: float | None = None) -> ExecResult:
        if timeout is None:
            return await self.task
        return await asyncio.wait_for(self.task, timeout=timeout)

    async def cancel(self, reason: str = "") -> None:
        del reason
        if self.task.done():
            return
        if self.cancel_cb is not None:
            try:
                await self.cancel_cb()
            except Exception:  # noqa: BLE001 - 取消失败仍要退掉 task
                pass
        if not self.task.done():
            self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass


__all__ = [
    "CompletedExecution",
    "ExecRequest",
    "ExecResult",
    "Execution",
    "Language",
    "Runner",
    "RunnerFactory",
    "RunnerSpec",
    "SessionState",
    "TaskExecution",
]
