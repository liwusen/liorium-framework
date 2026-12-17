"""后台 job 的进程实现：Shell 一次性子进程 / 独立 Python 内核。"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable, Protocol

from liorium.core.log import get_logger

from ..runner.models import ExecRequest, ExecResult, RunnerSpec
from ..runner.python_session import PythonSessionRunner
from ..runner.process import decode_output, ensure_utf8_env, terminate_process
from ..runner.shell_plan import shell_plan

logger = get_logger("core_tool.jobs.process")

OutputCallback = Callable[[str, bytes], None]


class JobProcess(Protocol):
    pid: int | None

    async def start(self) -> None: ...

    async def wait(self) -> ExecResult: ...

    async def write_stdin(self, data: bytes) -> None: ...

    async def close_stdin(self) -> None: ...

    async def terminate(self) -> None: ...

    async def close(self) -> None: ...


class ShellJobProcess:
    """一条命令一个独立子进程；stdin/stdout/stderr 都是管道。"""

    def __init__(
        self,
        *,
        command: str,
        shell: str,
        cwd: Path,
        env: dict[str, str],
        on_output: OutputCallback,
    ) -> None:
        self._command = command
        self._shell = shell
        self._cwd = cwd
        self._env = env
        self._on_output = on_output
        self._proc: asyncio.subprocess.Process | None = None
        self._pumps: list[asyncio.Task[None]] = []
        self.pid: int | None = None

    async def start(self) -> None:
        plan = shell_plan(self._command, self._shell, persistent=False)
        kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(self._cwd),
            "env": self._env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        if plan.argv is None:
            self._proc = await asyncio.create_subprocess_shell(
                plan.text, **kwargs  # type: ignore[arg-type]
            )
        else:
            self._proc = await asyncio.create_subprocess_exec(
                *plan.argv, plan.text, **kwargs  # type: ignore[arg-type]
            )
        self.pid = self._proc.pid
        assert self._proc.stdout is not None and self._proc.stderr is not None
        self._pumps = [
            asyncio.create_task(self._pump(self._proc.stdout, "stdout")),
            asyncio.create_task(self._pump(self._proc.stderr, "stderr")),
        ]

    async def _pump(self, stream: asyncio.StreamReader, name: str) -> None:
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                self._on_output(name, chunk)
        except (OSError, asyncio.CancelledError):
            pass

    async def wait(self) -> ExecResult:
        assert self._proc is not None
        await self._proc.wait()
        await asyncio.gather(*self._pumps, return_exceptions=True)
        return ExecResult(returncode=int(self._proc.returncode or 0), duration=0.0)

    async def write_stdin(self, data: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise BrokenPipeError("stdin 不可写")
        proc.stdin.write(data)
        await asyncio.wait_for(proc.stdin.drain(), timeout=5.0)

    async def close_stdin(self) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.close()
        except (OSError, RuntimeError):
            pass

    async def terminate(self) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        # 先给进程树一个宽限期，再强杀。
        try:
            if os.name == "nt" and proc.pid:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/T",
                    "/PID",
                    str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=2.0)
            elif proc.pid:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (OSError, ProcessLookupError, PermissionError, TimeoutError, asyncio.TimeoutError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            return
        except (TimeoutError, asyncio.TimeoutError):
            pass
        await terminate_process(proc)

    async def close(self) -> None:
        await self.close_stdin()
        for task in self._pumps:
            task.cancel()
        if self._pumps:
            await asyncio.gather(*self._pumps, return_exceptions=True)


class PythonJobProcess:
    """独立 Python 内核；控制通道走 TCP，stdin 留给用户代码 ``input()``。"""

    def __init__(
        self,
        *,
        code: str,
        cwd: Path,
        env: dict[str, str],
        workspace_root: Path,
        on_output: OutputCallback,
        python: str | None = None,
    ) -> None:
        self._code = code
        self._cwd = cwd
        self._env = env
        self._workspace_root = workspace_root
        self._on_output = on_output
        self._python = python
        self._runner: PythonSessionRunner | None = None
        self._execution: object | None = None
        self._started = time.monotonic()
        self.pid: int | None = None

    async def start(self) -> None:
        self._runner = PythonSessionRunner(
            RunnerSpec(
                language="python",
                cwd=self._cwd,
                workspace_root=self._workspace_root,
                env=self._env,
                persistent=False,
                python=self._python,
            ),
            keep_stdin=True,
            on_output=self._on_output,
        )
        self._execution = self._runner.submit(
            ExecRequest(code=self._code, cwd=self._cwd, timeout=None)
        )
        await self._runner.wait_ready(timeout=20)
        self.pid = self._runner.pid

    async def wait(self) -> ExecResult:
        assert self._execution is not None
        result = await self._execution.wait()  # type: ignore[attr-defined]
        return ExecResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration=max(result.duration, time.monotonic() - self._started),
            session_state=result.session_state,
            timed_out=result.timed_out,
            cancelled=result.cancelled,
            label=result.label,
        )

    async def write_stdin(self, data: bytes) -> None:
        assert self._runner is not None
        await self._runner.write_stdin(data)

    async def close_stdin(self) -> None:
        if self._runner is not None:
            await self._runner.close_stdin()

    async def terminate(self) -> None:
        if self._runner is not None:
            await self._runner.terminate()

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.aclose()


def merge_env(base: dict[str, str], overlay: dict[str, str] | None = None) -> dict[str, str]:
    merged = dict(os.environ)
    merged.update(base)
    merged.update(overlay or {})
    return ensure_utf8_env(merged)


__all__ = [
    "JobProcess",
    "PythonJobProcess",
    "ShellJobProcess",
    "decode_output",
    "merge_env",
]
