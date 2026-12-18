"""常驻 Python Runner：内核进程 + 回环 TCP 控制通道。"""

from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import time
from pathlib import Path
from typing import Callable

from .process import decode_output, ensure_utf8_env, terminate_process
from .python_resolve import resolve_python
from .models import ExecRequest, ExecResult, Execution, RunnerSpec, TaskExecution


def _parse_tool_mm_refs(frame: dict) -> tuple[dict[str, str], ...]:
    refs: list[dict[str, str]] = []
    for item in frame.get("tool_mm_refs") or ():
        if not isinstance(item, dict):
            continue
        uri = str(item.get("uri") or "")
        kind = str(item.get("kind") or "")
        if uri and kind:
            refs.append({"kind": kind, "uri": uri})
    return tuple(refs)


class _KernelEOF(Exception):
    """内核控制通道关闭。"""


class PythonSessionRunner:
    """一个常驻 Python 内核；同一时刻只跑一个 cell。"""

    def __init__(
        self,
        spec: RunnerSpec,
        *,
        keep_stdin: bool = False,
        on_output: Callable[[str, bytes], None] | None = None,
    ) -> None:
        self._spec = spec
        self._keep_stdin = keep_stdin
        self._on_output = on_output
        root = spec.workspace_root or Path.cwd()
        self._python = spec.python or resolve_python(
            root, cwd=spec.cwd, explicit=os.environ.get("LIORIUM_PYTHON")
        )
        self._script = Path(__file__).with_name("python_runner.py")
        self._proc: asyncio.subprocess.Process | None = None
        self._server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pumps: list[asyncio.Task[None]] = []
        self._frames: asyncio.Queue[dict] = asyncio.Queue()
        self._connected = asyncio.Event()
        self._ready = asyncio.Event()
        self._start_error: Exception | None = None
        self._token = ""
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[ExecResult]] = set()
        self._pending_state = spec.initial_state
        self._started_once = False
        self._closed = False

    @property
    def label(self) -> str:
        return self._python

    @property
    def pid(self) -> int | None:
        return None if self._proc is None else self._proc.pid

    @property
    def alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
            and self._writer is not None
            and not self._writer.is_closing()
        )

    async def wait_ready(self, timeout: float = 20.0) -> None:
        """等内核握手完成；启动失败会抛原始错误。"""
        await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        if self._start_error is not None:
            raise self._start_error

    async def write_stdin(self, data: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise BrokenPipeError("Python 内核 stdin 不可写")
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
        """先中断 cell；2 秒不退再杀内核。"""
        if self._proc is None or self._proc.returncode is not None:
            return
        try:
            writer = self._writer
            if writer is not None:
                import json

                payload = {"type": "interrupt", "id": ""}
                writer.write(
                    (json.dumps(payload) + "\n").encode("utf-8")
                )
                await asyncio.wait_for(writer.drain(), timeout=2.0)
        except (OSError, BrokenPipeError, TimeoutError, asyncio.TimeoutError):
            pass
        await asyncio.sleep(2.0)
        if self._proc is not None and self._proc.returncode is None:
            await self._kill()
            self._pending_state = "restarted"

    def submit(self, request: ExecRequest) -> Execution:
        task = asyncio.create_task(self._run(request))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return TaskExecution(task, cancel_cb=self.terminate)

    async def reset(self) -> None:
        if self._started_once:
            self._pending_state = "reset"
        await self._kill()

    async def aclose(self) -> None:
        self._closed = True
        await self._kill()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------

    async def _run(self, request: ExecRequest) -> ExecResult:
        if self._closed:
            raise RuntimeError("Runner 已关闭")
        async with self._lock:
            started = time.monotonic()
            state = "reused"
            if not self.alive:
                was_started = self._started_once
                await self._spawn()
                if self._pending_state != "reused":
                    state = self._pending_state
                elif was_started:
                    state = "restarted"
                else:
                    state = "new"
                self._pending_state = "reused"

            cell_id = secrets.token_hex(8)
            self._stdout.clear()
            self._stderr.clear()
            cwd = request.cwd or self._spec.cwd or self._spec.workspace_root
            try:
                await self._send(
                    {
                        "type": "cell",
                        "id": cell_id,
                        "code": request.code,
                        "cwd": str(cwd) if cwd is not None else "",
                        "env": ensure_utf8_env(request.env),
                    }
                )
            except (OSError, BrokenPipeError):
                await self._kill()
                self._pending_state = "restarted"
                return ExecResult(
                    returncode=1,
                    stderr="Python 内核已退出（控制通道断开）",
                    duration=time.monotonic() - started,
                    session_state="lost",
                )

            try:
                done = await self._wait_done(cell_id, request.timeout)
            except (TimeoutError, asyncio.TimeoutError):
                return await self._interrupt(cell_id, started)
            except _KernelEOF:
                await self._kill()
                self._pending_state = "restarted"
                return ExecResult(
                    returncode=1,
                    stderr="Python 内核已退出（控制通道关闭）",
                    duration=time.monotonic() - started,
                    session_state="lost",
                )
            except Exception:
                await self._kill()
                raise

            await asyncio.sleep(0)
            status = str(done.get("status") or "ok")
            exit_code = int(done.get("exit_code") or 0)
            if status == "interrupted":
                exit_code = 130
            elif status == "error" and exit_code == 0:
                exit_code = 1
            return ExecResult(
                returncode=exit_code,
                stdout=decode_output(bytes(self._stdout)),
                stderr=decode_output(bytes(self._stderr)),
                duration=time.monotonic() - started,
                session_state=state,
                tool_mm_refs=_parse_tool_mm_refs(done),
            )

    async def _wait_done(self, cell_id: str, timeout: float | None) -> dict:
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        while True:
            if deadline is None:
                frame = await self._frames.get()
            else:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                frame = await asyncio.wait_for(self._frames.get(), timeout=remaining)
            kind = frame.get("type")
            if kind == "eof":
                raise _KernelEOF
            if kind == "done" and str(frame.get("id")) == cell_id:
                return frame
            # started / 其它 cell 的迟到帧：忽略

    async def _interrupt(self, cell_id: str, started: float) -> ExecResult:
        try:
            await self._send({"type": "interrupt", "id": cell_id})
        except (OSError, BrokenPipeError):
            pass
        try:
            done = await asyncio.wait_for(self._wait_done(cell_id, 5.0), timeout=5.0)
        except (TimeoutError, asyncio.TimeoutError, _KernelEOF, OSError):
            await self._kill()
            self._pending_state = "restarted"
            return ExecResult(
                returncode=124,
                stdout=decode_output(bytes(self._stdout)),
                stderr=decode_output(bytes(self._stderr)),
                duration=time.monotonic() - started,
                session_state="lost",
                timed_out=True,
            )
        return ExecResult(
            returncode=130,
            stdout=decode_output(bytes(self._stdout)),
            stderr=decode_output(bytes(self._stderr)),
            duration=time.monotonic() - started,
            session_state="reused",
            timed_out=True,
            tool_mm_refs=_parse_tool_mm_refs(done),
        )

    # ------------------------------------------------------------------
    # 内核启动 / 控制通道
    # ------------------------------------------------------------------

    async def _spawn(self) -> None:
        await self._kill()
        self._frames = asyncio.Queue()
        self._connected = asyncio.Event()
        self._ready.clear()
        self._start_error = None
        token = secrets.token_urlsafe(24)
        self._token = token
        self._server = await asyncio.start_server(self._on_client, "127.0.0.1", 0)
        sockets = self._server.sockets or ()
        if not sockets:
            await self._kill()
            raise RuntimeError("Python 内核控制通道启动失败（没有监听 socket）")
        port = int(sockets[0].getsockname()[1])

        env = ensure_utf8_env(os.environ)
        env.update(self._spec.env)
        env = ensure_utf8_env(env)
        env["LIORIUM_KERNEL_PORT"] = str(port)
        env["LIORIUM_KERNEL_TOKEN"] = token
        if self._keep_stdin:
            env["LIORIUM_PYTHON_KEEP_STDIN"] = "1"
        kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.PIPE if self._keep_stdin else asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(self._spec.cwd or self._spec.workspace_root or "."),
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        self._proc = await asyncio.create_subprocess_exec(
            self._python, "-u", str(self._script), **kwargs  # type: ignore[arg-type]
        )
        self._started_once = True
        assert self._proc.stdout is not None and self._proc.stderr is not None
        self._pumps = [
            asyncio.create_task(self._pump(self._proc.stdout, self._stdout, "stdout")),
            asyncio.create_task(self._pump(self._proc.stderr, self._stderr, "stderr")),
        ]
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=20)
            frame = await asyncio.wait_for(self._frames.get(), timeout=20)
            if frame.get("type") != "ready":
                raise RuntimeError(f"Python 内核握手失败: {frame!r}")
            self._ready.set()
        except Exception as exc:
            detail = bytes(self._stderr).decode("utf-8", errors="replace").strip()
            await self._kill()
            error = RuntimeError(
                f"Python 内核启动失败: {type(exc).__name__}: {exc}"
                + (f"\n{detail}" if detail else "")
            )
            self._start_error = error
            self._ready.set()
            raise error from exc

    async def _on_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=15)
            import json

            hello = json.loads(line.decode("utf-8") or "{}")
        except Exception:
            writer.close()
            return
        if hello.get("type") != "hello" or hello.get("token") != self._token:
            writer.close()
            return
        if self._writer is not None:
            writer.close()
            return
        self._writer = writer
        self._reader_task = asyncio.create_task(self._control_reader(reader))
        self._connected.set()

    async def _control_reader(self, reader: asyncio.StreamReader) -> None:
        import json

        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    frame = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(frame, dict):
                    self._frames.put_nowait(frame)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            self._frames.put_nowait({"type": "eof"})

    async def _send(self, payload: dict) -> None:
        if self._writer is None:
            raise BrokenPipeError("Python 内核未连接")
        import json

        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._writer.write(data)
        await self._writer.drain()

    async def _pump(
        self, stream: asyncio.StreamReader, buf: bytearray, name: str
    ) -> None:
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if self._on_output is not None:
                    self._on_output(name, chunk)
        except (OSError, asyncio.CancelledError):
            pass

    async def _kill(self) -> None:
        proc = self._proc
        self._proc = None
        writer = self._writer
        self._writer = None
        server = self._server
        self._server = None
        reader_task = self._reader_task
        self._reader_task = None
        pumps = self._pumps
        self._pumps = []
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, RuntimeError):
                    pass
            await terminate_process(proc)
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # pragma: no cover - 关闭失败不影响状态
                pass
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:  # pragma: no cover
                pass
        if reader_task is not None:
            reader_task.cancel()
            try:
                await reader_task
            except (asyncio.CancelledError, Exception):
                pass
        for task in pumps:
            task.cancel()
        if pumps:
            await asyncio.gather(*pumps, return_exceptions=True)


__all__ = ["PythonSessionRunner"]
