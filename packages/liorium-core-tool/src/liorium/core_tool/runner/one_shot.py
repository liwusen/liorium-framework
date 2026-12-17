"""一次性 Runner：保留旧的 ``persistent=False`` 语义。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time

from .process import decode_output, ensure_utf8_env, terminate_process
from .shell_plan import shell_plan
from .models import ExecRequest, ExecResult, Execution, RunnerSpec, TaskExecution


class OneShotRunner:
    """一条命令一个子进程；没有状态，不能 ``reset``。"""

    def __init__(self, spec: RunnerSpec) -> None:
        self._spec = spec
        self._tasks: set[asyncio.Task[ExecResult]] = set()
        self._procs: set[asyncio.subprocess.Process] = set()
        self._closed = False

    @property
    def label(self) -> str:
        return shell_plan("", self._spec.shell, persistent=False).label

    @property
    def alive(self) -> bool:
        return False

    def submit(self, request: ExecRequest) -> Execution:
        task = asyncio.create_task(self._run(request))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return TaskExecution(task, cancel_cb=self._terminate_active)

    async def reset(self) -> None:
        return None

    async def aclose(self) -> None:
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _run(self, request: ExecRequest) -> ExecResult:
        started = time.monotonic()
        merged = dict(os.environ)
        merged.update(self._spec.env)
        if request.env:
            merged.update(request.env)
        merged = ensure_utf8_env(merged)

        plan = shell_plan(request.code, self._spec.shell, persistent=False)
        kwargs: dict[str, object] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(request.cwd or self._spec.cwd or self._spec.workspace_root or "."),
            "env": merged,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True

        if plan.argv is None:
            proc = await asyncio.create_subprocess_shell(
                plan.text, **kwargs  # type: ignore[arg-type]
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *plan.argv, plan.text, **kwargs  # type: ignore[arg-type]
            )
        self._procs.add(proc)
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=request.timeout
            )
        except (TimeoutError, asyncio.TimeoutError):
            await terminate_process(proc)
            return ExecResult(
                returncode=124,
                duration=time.monotonic() - started,
                session_state="reused",
                timed_out=True,
            )
        except asyncio.CancelledError:
            await terminate_process(proc)
            raise
        finally:
            self._procs.discard(proc)
        return ExecResult(
            returncode=proc.returncode or 0,
            stdout=decode_output(stdout or b""),
            stderr=decode_output(stderr or b""),
            duration=time.monotonic() - started,
            session_state="reused",
        )

    async def _terminate_active(self) -> None:
        for proc in list(self._procs):
            await terminate_process(proc)


__all__ = ["OneShotRunner"]
