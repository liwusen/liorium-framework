"""常驻 Shell Runner。

- cmd / POSIX：命令写进 shell 的 stdin，每条命令后写随机 nonce 标记到 stdout/stderr；
  用户命令的 stdin 分别用 `<nul` / `{ ... } < /dev/null` 隔离。
- PowerShell：命令走回环 TCP（``ps_agent.ps1``），进程 stdin 恒为 NUL；命令在同一个
  runspace 里 ``Invoke-Expression``，变量 / 函数 / cwd 保留。这样多行和
  ``python -c "input()"`` 都不会吃掉命令流。

超时 / 进程死亡：整棵进程树杀掉，会话标记 ``lost``；下一次调用自动重建。
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .models import ExecRequest, ExecResult, Execution, RunnerSpec, TaskExecution
from .process import decode_output, ensure_utf8_env, terminate_process
from .shell_plan import shell_plan


class _SessionEOF(Exception):
    """读到 EOF：shell 已经退出。"""


@dataclass(slots=True)
class _MarkerResult:
    output: bytes
    code: int


def _cmd_quote(path: Path) -> str:
    return '"' + str(path).replace('"', '""') + '"'


class ShellSessionRunner:
    """一个常驻 shell 进程；同一时刻只执行一条命令。"""

    def __init__(self, spec: RunnerSpec) -> None:
        self._spec = spec
        self._plan = shell_plan("", spec.shell, persistent=True)
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[ExecResult]] = set()
        self._pending_state = spec.initial_state
        self._started_once = False
        self._closed = False
        self._prompt = ""
        # PowerShell 控制通道
        self._ps_server: asyncio.AbstractServer | None = None
        self._ps_writer: asyncio.StreamWriter | None = None
        self._ps_connected = asyncio.Event()
        self._ps_token = ""

    @property
    def label(self) -> str:
        return self._plan.session_label

    @property
    def kind(self) -> str:
        return self._plan.session_kind

    @property
    def alive(self) -> bool:
        if self._closed or self._proc is None or self._proc.returncode is not None:
            return False
        if self._plan.session_kind == "powershell":
            return self._ps_writer is not None and not self._ps_writer.is_closing()
        return True

    def submit(self, request: ExecRequest) -> Execution:
        task = asyncio.create_task(self._run(request))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return TaskExecution(task, cancel_cb=self._kill)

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

            nonce = secrets.token_hex(6)
            token = f"__LIORIUM_{nonce}__"
            marker = f"{token} ".encode()
            out_task: asyncio.Task[_MarkerResult] | None = None
            err_task: asyncio.Task[_MarkerResult] | None = None
            try:
                if self._plan.session_kind == "powershell":
                    await self._send_ps(request, token)
                else:
                    block = self._build_block(request, token)
                    assert self._proc is not None and self._proc.stdin is not None
                    self._proc.stdin.write(block.encode("utf-8"))
                    await self._proc.stdin.drain()
                assert self._proc is not None
                out_task = asyncio.create_task(
                    self._read_until(self._proc.stdout, marker)  # type: ignore[arg-type]
                )
                err_task = asyncio.create_task(
                    self._read_until(self._proc.stderr, marker)  # type: ignore[arg-type]
                )
                try:
                    stdout, stderr = await asyncio.wait_for(
                        asyncio.gather(out_task, err_task), timeout=request.timeout
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    out_task.cancel()
                    err_task.cancel()
                    await self._kill()
                    self._pending_state = "restarted"
                    return ExecResult(
                        returncode=124,
                        duration=time.monotonic() - started,
                        session_state="lost",
                        timed_out=True,
                    )
            except (BrokenPipeError, ConnectionResetError, _SessionEOF):
                for task in (out_task, err_task):
                    if task is not None:
                        task.cancel()
                await self._kill()
                self._pending_state = "restarted"
                return ExecResult(
                    returncode=1,
                    stderr="会话已丢失（shell 进程已退出）",
                    duration=time.monotonic() - started,
                    session_state="lost",
                )
            except Exception:
                await self._kill()
                raise

            return ExecResult(
                returncode=stdout.code,
                stdout=decode_output(stdout.output),
                stderr=decode_output(stderr.output),
                duration=time.monotonic() - started,
                session_state=state,
            )

    async def _read_until(self, stream: asyncio.StreamReader, marker: bytes) -> _MarkerResult:
        buf = bytearray()
        search_from = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                raise _SessionEOF
            buf.extend(chunk)
            idx = buf.find(marker, search_from)
            if idx == -1:
                search_from = max(0, len(buf) - len(marker) + 1)
                continue
            # 找到标记后还要读到这一行的换行，才能拿到退出码。
            line_end = buf.find(b"\n", idx + len(marker))
            while line_end == -1:
                chunk = await stream.read(65536)
                if not chunk:
                    raise _SessionEOF
                buf.extend(chunk)
                line_end = buf.find(b"\n", idx + len(marker))
            raw_code = bytes(buf[idx + len(marker) : line_end]).strip()
            try:
                code = int(raw_code.split()[0]) if raw_code else 0
            except ValueError:
                code = 0
            content = bytes(buf[:idx])
            if self._prompt:
                content = content.replace(self._prompt.encode("utf-8"), b"")
            if content.endswith(b"\r\n"):
                content = content[:-2]
            elif content.endswith(b"\n"):
                content = content[:-1]
            return _MarkerResult(output=content, code=code)

    # ------------------------------------------------------------------
    # 会话启动
    # ------------------------------------------------------------------

    async def _spawn(self) -> None:
        await self._kill()
        plan = self._plan
        env = ensure_utf8_env(os.environ)
        env.update(self._spec.env)
        env = ensure_utf8_env(env)
        if plan.session_kind == "powershell":
            await self._spawn_powershell(env)
            return

        kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.PIPE,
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
            *plan.session_argv, **kwargs  # type: ignore[arg-type]
        )
        self._started_once = True
        startup = ""
        if plan.session_kind == "cmd":
            # cmd 在交互模式下每条命令前都会打印提示符；设成随机 token 并在读取时剔除，
            # 否则提示符会混进 stdout（模型会把它当命令输出）。
            self._prompt = f"__LIORIUM_PROMPT_{secrets.token_hex(4)}__"
            startup = f"chcp 65001>nul\r\nprompt {self._prompt}\r\n"
        if startup and self._proc.stdin is not None:
            self._proc.stdin.write(startup.encode("utf-8"))
            await self._proc.stdin.drain()

    async def _spawn_powershell(self, env: dict[str, str]) -> None:
        self._ps_connected = asyncio.Event()
        self._ps_token = secrets.token_urlsafe(24)
        self._ps_server = await asyncio.start_server(self._on_ps_client, "127.0.0.1", 0)
        sockets = self._ps_server.sockets or ()
        if not sockets:
            raise RuntimeError("PowerShell 控制通道启动失败（没有监听 socket）")
        env = dict(env)
        env["LIORIUM_SHELL_PORT"] = str(int(sockets[0].getsockname()[1]))
        env["LIORIUM_SHELL_TOKEN"] = self._ps_token
        script = Path(__file__).with_name("ps_agent.ps1")
        args = [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ]
        kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(self._spec.cwd or self._spec.workspace_root or "."),
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:  # pragma: no cover - PowerShell 会话只在 Windows 选择
            kwargs["start_new_session"] = True
        self._proc = await asyncio.create_subprocess_exec(*args, **kwargs)  # type: ignore[arg-type]
        self._started_once = True
        try:
            await asyncio.wait_for(self._ps_connected.wait(), timeout=20)
        except Exception as exc:
            detail = ""
            if self._proc.stderr is not None:
                try:
                    detail = (
                        await asyncio.wait_for(self._proc.stderr.read(4096), timeout=1)
                    ).decode("utf-8", errors="replace")
                except Exception:
                    pass
            await self._kill()
            raise RuntimeError(
                f"PowerShell 会话启动失败: {type(exc).__name__}: {exc}"
                + (f"\n{detail.strip()}" if detail.strip() else "")
            ) from exc

    async def _on_ps_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            hello_line = await asyncio.wait_for(reader.readline(), timeout=15)
            hello = json.loads(hello_line.decode("utf-8") or "{}")
            if hello.get("type") != "hello" or hello.get("token") != self._ps_token:
                writer.close()
                return
            ready_line = await asyncio.wait_for(reader.readline(), timeout=15)
            ready = json.loads(ready_line.decode("utf-8") or "{}")
            if ready.get("type") != "ready" or self._ps_writer is not None:
                writer.close()
                return
            self._ps_writer = writer
            self._ps_connected.set()
        except Exception:
            writer.close()

    async def _send_ps(self, request: ExecRequest, token: str) -> None:
        if self._ps_writer is None:
            raise BrokenPipeError("PowerShell 控制通道未连接")
        cwd = request.cwd
        code = request.code
        if code.lstrip()[:1] in ("\"", "'"):
            code = "& " + code.lstrip()
        payload = {
            "type": "cell",
            "id": token,
            "code": code,
            "cwd": str(cwd) if cwd is not None else "",
            "token": token,
        }
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._ps_writer.write(data)
        await self._ps_writer.drain()

    # ------------------------------------------------------------------
    # cmd / POSIX 命令包装
    # ------------------------------------------------------------------

    def _build_block(self, request: ExecRequest, token: str) -> str:
        kind = self._plan.session_kind
        code = request.code
        if not code.endswith("\n"):
            code += "\n"
        cwd = request.cwd
        lines: list[str] = []
        if cwd is not None:
            path = Path(cwd).resolve()
            if kind == "cmd":
                lines.append(f"cd /d {_cmd_quote(path)}")
            else:
                lines.append(f"cd -- {shlex.quote(str(path))}")

        if kind == "cmd":
            # cmd 的 `<nul` 是合法输入重定向；把用户命令的 stdin 指到 NUL，
            # 避免 `python -c "input()"` 之类吃掉后续命令流。
            lines.extend(
                [
                    code.rstrip("\n") + " <nul",
                    f"echo {token} %ERRORLEVEL%",
                    f"echo {token} %ERRORLEVEL% 1>&2",
                ]
            )
            return "\r\n".join(lines) + "\r\n"

        # POSIX：用花括号组把 stdin 指到 /dev/null，同时保留当前 shell 的变量 / cwd。
        # （直接 `exec 0</dev/null` 会让 sh 的解析器也读 NUL，下一行就 EOF。）
        rc_var = f"__liorium_rc_{token.strip('_').lower()}"
        lines.extend(
            [
                "{",
                code.rstrip("\n"),
                "} < /dev/null",
                f"{rc_var}=$?",
                f'printf \'\\n{token} %s\\n\' "${rc_var}"',
                f'printf \'\\n{token} %s\\n\' "${rc_var}" >&2',
            ]
        )
        return "\n".join(lines) + "\n"

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        writer, self._ps_writer = self._ps_writer, None
        server, self._ps_server = self._ps_server, None
        self._ps_connected.clear()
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
        if proc is None:
            return
        await terminate_process(proc)
        try:
            await proc.communicate()
        except Exception:  # pragma: no cover - 已 kill，只求关闭管道
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # pragma: no cover - 关闭失败不影响状态
                    pass


__all__ = ["ShellSessionRunner"]
