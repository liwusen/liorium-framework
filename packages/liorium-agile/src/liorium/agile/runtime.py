"""Agile 运行时：模块注册表、worker 生命周期、VFS 投影、限流与状态。

一个 ``AgileRuntime`` 属于一个 ``AgileRealm``（即一个 Agent）。它**不** import
``liorium.agent``：宿主能力全部经 ``RealmContext``（VFS / push / 日志端口）取得。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import re
import secrets
import sys
import time
import json
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from liorium.core.errors import VfsError
from liorium.core.log import get_logger
from liorium.core.types import Binary, ContextItem, Event, Image, Text, content_to_text
from liorium.vfs import VfsNode

from .models import (
    BUCKETS,
    EventView,
    HookKind,
    HookSpec,
    ModuleMeta,
    ModuleState,
    PushEntry,
)
from .protocol import (
    ProtocolError,
    error_payload,
    exception_from,
    read_frame,
    write_frame,
)
from .services import AgileLogStore, AgileServices, encode_content, node_view

if TYPE_CHECKING:  # pragma: no cover - 只为类型
    from liorium.realm_base import RealmContext

log = get_logger("liorium.agile.runtime")

DEFAULT_TPM_LIMIT = 60
TPM_WINDOW_SECONDS = 60.0
DEFAULT_MAX_INFLIGHT = 8
DEFAULT_MAX_RESTARTS = 3
DEFAULT_RESTART_BACKOFF = 0.5
DEFAULT_LOAD_CONCURRENCY = 4
"""启动时自动加载已安装模块的并发上限：避免串行等待，也避免一次拉起过多解释器。"""
EVENT_QUEUE_MAX = 4096
"""每个 onEvent 模块的有界队列；满时丢最旧（监听不阻塞 Agent）。"""
EVENT_CALL_TIMEOUT = 10.0
"""单条 onEvent 的执行上限；超时只影响该模块的监听。"""

_MODULE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


class AgileError(RuntimeError):
    """Agile 运行时错误（配置 / 模块 / 进程）。"""


class AgileWorkerCrashed(AgileError):
    """worker 进程退出 / 控制通道断开。"""


class AgileTimeout(AgileError):
    """handler 超时（已发送取消；不自动重放）。"""


def validate_module_name(name: str) -> str:
    text = str(name or "").strip()
    if not text or text in (".", "..") or not _MODULE_NAME.match(text):
        raise AgileError(
            f"非法模块名 {name!r}（只允许字母/数字/下划线/点/连字符，且不能以符号开头）"
        )
    if text.endswith(".py") or text.endswith(".disabled"):
        raise AgileError(f"模块名不要带文件后缀: {name!r}（文件名会自动加 .py）")
    return text


# ---------------------------------------------------------------------------
# worker（宿主侧句柄）
# ---------------------------------------------------------------------------


@dataclass
class WorkerInfo:
    meta: ModuleMeta | None = None
    hooks: list[HookSpec] = field(default_factory=list)


class AgileWorker:
    """一个已加载模块的常驻子进程句柄。"""

    def __init__(self, runtime: "AgileRuntime", name: str, path: Path) -> None:
        self.runtime = runtime
        self.name = name
        self.path = Path(path)
        self.info = WorkerInfo()
        self.status: str = ModuleState.STARTING.value
        self.last_error: str | None = None
        self.pid: int | None = None
        self.restarts = 0
        self.loaded_at = 0.0
        self.last_seen = time.time()
        self.tpm_limit = DEFAULT_TPM_LIMIT
        self.trigger_times: deque[float] = deque()
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._seq = itertools.count(1)
        self._ready: asyncio.Future[dict[str, Any]] | None = None
        self._stopping = False
        self._exit_handled = False
        self._inflight = asyncio.Semaphore(max(1, int(runtime.max_inflight)))

    # -- 查询 ----------------------------------------------------------

    @property
    def hooks(self) -> list[HookSpec]:
        return list(self.info.hooks)

    @property
    def meta(self) -> ModuleMeta | None:
        return self.info.meta

    @property
    def alive(self) -> bool:
        proc = self._proc
        return (
            not self._stopping
            and proc is not None
            and proc.returncode is None
            and self._writer is not None
            and not self._writer.is_closing()
        )

    def push_hook(self) -> HookSpec | None:
        for hook in self.info.hooks:
            if hook.kind is HookKind.PUSH:
                return hook
        return None

    def event_hook(self) -> HookSpec | None:
        for hook in self.info.hooks:
            if hook.kind is HookKind.EVENT:
                return hook
        return None

    # -- 启动 / 停止 ---------------------------------------------------

    async def start(self) -> None:
        """拉起子进程并等握手 + ``ready``；失败抛原始错误（由 runtime 记 status）。"""
        self._stopping = False
        self._exit_handled = False
        self.status = ModuleState.STARTING.value
        self._ready = asyncio.get_running_loop().create_future()
        port, token = self.runtime.endpoint
        env = dict(os.environ)
        env.update(
            {
                "LIORIUM_AGILE_HOST": "127.0.0.1",
                "LIORIUM_AGILE_PORT": str(port),
                "LIORIUM_AGILE_TOKEN": token,
                "LIORIUM_AGILE_NAME": self.name,
                "LIORIUM_AGILE_PATH": str(self.path),
                "LIORIUM_AGILE_STORAGE": str(self.runtime.storage_dir),
                "LIORIUM_AGILE_MAX_INFLIGHT": str(self.runtime.max_inflight),
                "PYTHONPATH": os.pathsep.join(
                    [p for p in sys.path if p] + [env.get("PYTHONPATH", "")]
                ).strip(os.pathsep),
            }
        )
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(self.runtime.base_dir),
            "env": env,
        }
        if os.name == "nt":
            import subprocess

            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-m", "liorium.agile.worker", **kwargs
        )
        if self._proc.stdout is not None:
            asyncio.create_task(self._drain(self._proc.stdout, "stdout"))
        if self._proc.stderr is not None:
            asyncio.create_task(self._drain(self._proc.stderr, "stderr"))
        self._watch_task = asyncio.create_task(
            self._watch(), name=f"agile-watch-{self.name}"
        )
        ready = self._ready
        try:
            payload = await asyncio.wait_for(ready, timeout=self.runtime.start_timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            await self.stop()
            raise AgileError(f"模块 {self.name!r} worker 启动超时") from exc
        if payload.get("type") == "load_error":
            error = exception_from(payload.get("error"))
            detail = str(payload.get("detail") or "").strip()
            await self.stop()
            raise AgileError(
                f"模块 {self.name!r} 加载失败: {error}" + (f"\n{detail}" if detail else "")
            )
        self.pid = int(payload.get("pid") or self._proc.pid or 0)
        self.loaded_at = time.time()
        self.last_seen = self.loaded_at
        self.status = ModuleState.LOADED.value
        self.last_error = None

    async def stop(self, *, grace: float = 2.0) -> None:
        """终止顺序：``shutdown`` → 等 grace → terminate → 等 2s → kill。"""
        if self._stopping:
            return
        self._stopping = True
        proc, self._proc = self._proc, None
        writer, self._writer = self._writer, None
        read_task, self._read_task = self._read_task, None
        watch_task, self._watch_task = self._watch_task, None
        if writer is not None:
            with contextlib.suppress(Exception):
                await write_frame(writer, {"type": "shutdown"})
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=grace)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.terminate()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
        for task in (read_task, watch_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
        self.fail_pending("worker 已停止")
        self.status = ModuleState.STOPPED.value

    def reset_transport(self) -> None:
        """断开旧控制通道（崩溃后重启前必须清掉，否则新连接会被当成重复）。"""
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()

    def fail_pending(self, reason: str) -> None:
        for call_id, future in list(self._pending.items()):
            self._pending.pop(call_id, None)
            if not future.done():
                future.set_exception(AgileWorkerCrashed(reason))

    # -- 调用 ----------------------------------------------------------

    async def call(
        self,
        kind: HookKind,
        key: str,
        args: tuple[Any, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if not self.alive:
            raise AgileWorkerCrashed(
                f"模块 {self.name!r} 当前状态 {self.status!r}"
                + (f": {self.last_error}" if self.last_error else "")
            )
        async with self._inflight:
            call_id = f"{self.name}-{next(self._seq)}"
            future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            self._pending[call_id] = future
            self.last_seen = time.time()
            try:
                await self._send(
                    {
                        "type": "call",
                        "id": call_id,
                        "kind": kind.value,
                        "key": key,
                        "args": tuple(args),
                        "kwargs": dict(kwargs or {}),
                        "timeout": timeout,
                    }
                )
                if timeout is None:
                    return await future
                return await asyncio.wait_for(future, timeout + 0.5)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                with contextlib.suppress(Exception):
                    await self._send({"type": "cancel", "id": call_id})
                raise AgileTimeout(
                    f"模块 {self.name!r} 的 {kind.value} handler 超时（{timeout}s）"
                ) from exc
            finally:
                self._pending.pop(call_id, None)

    async def call_push(self, entry: PushEntry, *, timeout: float | None) -> dict[str, Any]:
        hook = self.push_hook()
        if hook is None:
            raise AgileError(f"模块 {self.name!r} 没有注册 onPush")
        return dict(await self.call(HookKind.PUSH, hook.key, (entry,), timeout=timeout) or {})

    async def _send(self, payload: dict[str, Any]) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise AgileWorkerCrashed(f"模块 {self.name!r} 的控制通道已关闭")
        async with self._write_lock:
            await write_frame(writer, payload)

    # -- 控制通道 ------------------------------------------------------

    async def attach(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._read_task = asyncio.create_task(
            self._pump(), name=f"agile-read-{self.name}"
        )

    async def _pump(self) -> None:
        try:
            while True:
                frame = await read_frame(self._reader)
                if not isinstance(frame, dict):
                    continue
                await self._dispatch(frame)
        except (ProtocolError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        finally:
            if not self._stopping:
                self.runtime.on_worker_lost(self, "控制通道断开")

    async def _dispatch(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind in ("ready", "load_error"):
            ready = self._ready
            if ready is not None and not ready.done():
                ready.set_result(frame)
            if kind == "ready":
                self.info.meta = frame.get("meta")
                self.info.hooks = list(frame.get("hooks") or [])
                self.pid = int(frame.get("pid") or 0)
            return
        if kind == "result":
            call_id = str(frame.get("id") or "")
            future = self._pending.pop(call_id, None)
            if future is None or future.done():
                return
            if frame.get("ok"):
                future.set_result(frame.get("result"))
            else:
                error = dict(frame.get("error") or {})
                if str(error.get("type") or "") in ("TimeoutError", "CancelledError"):
                    future.set_exception(
                        AgileTimeout(
                            f"模块 {self.name!r} 的 handler 超时"
                            f": {error.get('message') or ''}"
                        )
                    )
                else:
                    future.set_exception(exception_from(error))
            return
        if kind == "rpc":
            asyncio.create_task(self._handle_rpc(frame))

    async def _handle_rpc(self, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        params = dict(frame.get("params") or {})
        params["_module"] = self.name
        try:
            result = await self.runtime.services.dispatch(str(frame.get("method") or ""), params)
        except Exception as exc:  # noqa: BLE001 - 服务错误必须回错误帧
            await self._safe_send(
                {"type": "rpc_result", "id": req_id, "ok": False, "error": error_payload(exc)}
            )
            return
        await self._safe_send(
            {"type": "rpc_result", "id": req_id, "ok": True, "result": result}
        )

    async def _safe_send(self, payload: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            await self._send(payload)

    async def _watch(self) -> None:
        proc = self._proc
        if proc is None:
            return
        code = await proc.wait()
        if self._stopping:
            return
        self.runtime.on_worker_lost(self, f"worker 进程退出（code={code}）")

    async def _drain(self, stream: asyncio.StreamReader, name: str) -> None:
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    return
                text = chunk.decode("utf-8", errors="replace").rstrip()
                if text:
                    log.debug("agile[%s] %s: %s", self.name, name, text)
        except (OSError, asyncio.CancelledError):
            pass


# ---------------------------------------------------------------------------
# runtime
# ---------------------------------------------------------------------------


class AgileRuntime:
    """一个 Agent 的 Agile 模块运行时（worker 注册表 + VFS 投影 + 限流）。"""

    def __init__(
        self,
        *,
        name: str,
        base_dir: Path,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        max_restarts: int = DEFAULT_MAX_RESTARTS,
        start_timeout: float = 20.0,
        max_escalate_bucket: str = "major",
    ) -> None:
        self.name = str(name)
        self.base_dir = Path(base_dir)
        self.modules_dir = self.base_dir / "modules"
        self.storage_dir = self.base_dir / "storage"
        self.limits_dir = self.base_dir / "limits"
        self.muted_dir = self.base_dir / "muted"
        self.digests_dir = self.base_dir / "digests"
        self.max_inflight = max(1, int(max_inflight))
        self.max_restarts = max(0, int(max_restarts))
        self.start_timeout = float(start_timeout)
        self.max_escalate_bucket = (
            str(max_escalate_bucket) if max_escalate_bucket in BUCKETS else "major"
        )
        self.ctx: "RealmContext | None" = None
        self.services = AgileServices(self)
        self.workers: dict[str, AgileWorker] = {}
        self.logs: dict[str, AgileLogStore] = {}
        self.module_errors: dict[str, str] = {}
        self._owned: dict[str, list[str]] = {}
        """模块名 → 它挂上的 VFS 路径（卸载 / 重载时逆序摘除）。"""
        self._dynamic: dict[str, dict[str, VfsNode]] = {}
        self._push_owner: str | None = None
        self._event_queues: dict[str, asyncio.Queue[EventView]] = {}
        self._event_tasks: dict[str, asyncio.Task[None]] = {}
        self._event_dropped: dict[str, int] = {}
        self._event_errors: dict[str, int] = {}
        self._seq = itertools.count(1)
        self._server: asyncio.AbstractServer | None = None
        self._token = ""
        self._port = 0
        self._closing = False
        self._restart_tasks: set[asyncio.Task[None]] = set()
        self.overview_path = "/agile/status"
        self._overview_mounted = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def endpoint(self) -> tuple[int, str]:
        return self._port, self._token

    @property
    def push_owner(self) -> str | None:
        return self._push_owner

    # ------------------------------------------------------------------
    # 出站事件监听（onEvent，只读）
    # ------------------------------------------------------------------

    @property
    def event_sink_count(self) -> int:
        """当前有 onEvent 队列的模块数。"""
        return len(self._event_queues)

    def dispatch_event(self, event: Event) -> int:
        """把一条事件快照投给所有 onEvent 模块；满队列丢最旧，永不阻塞。

        返回值是投递到的模块数。快照只在确实有监听者时才构造。
        """
        queues = self._event_queues
        if not queues:
            return 0
        view = EventView.from_event(event)
        for name, queue in list(queues.items()):
            try:
                queue.put_nowait(view)
                continue
            except asyncio.QueueFull:
                pass
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            self._event_dropped[name] = self._event_dropped.get(name, 0) + 1
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(view)
        return len(queues)

    def _start_event_sink(self, worker: AgileWorker) -> None:
        """模块声明了 onEvent 就为它建一个有界队列 + 独立消费协程。"""
        if worker.event_hook() is None:
            return
        queue = self._event_queues.get(worker.name)
        if queue is None:
            queue = asyncio.Queue(maxsize=EVENT_QUEUE_MAX)
            self._event_queues[worker.name] = queue
            self._event_dropped.setdefault(worker.name, 0)
        task = self._event_tasks.get(worker.name)
        if task is None or task.done():
            self._event_tasks[worker.name] = asyncio.create_task(
                self._event_loop(worker, queue), name=f"agile-events-{worker.name}"
            )

    async def _stop_event_sink(self, name: str) -> None:
        task = self._event_tasks.pop(name, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        self._event_queues.pop(name, None)

    async def _event_loop(
        self, worker: AgileWorker, queue: asyncio.Queue[EventView]
    ) -> None:
        """单模块的顺序投递：慢/挂只影响这个模块自己的队列。"""
        while not self._closing:
            view = await queue.get()
            hook = worker.event_hook()
            if hook is None:
                continue
            if not worker.alive:
                self._event_dropped[worker.name] = (
                    self._event_dropped.get(worker.name, 0) + 1
                )
                continue
            try:
                await worker.call(
                    HookKind.EVENT, hook.key, (view,), timeout=EVENT_CALL_TIMEOUT
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 监听失败不能影响事件流
                self._event_errors[worker.name] = (
                    self._event_errors.get(worker.name, 0) + 1
                )
                log.debug(
                    "agile 模块 %s 的 onEvent 调用失败（已忽略）: %s",
                    worker.name,
                    exc,
                )

    def bind(self, ctx: "RealmContext") -> None:
        self.ctx = ctx

    async def start(self) -> None:
        for directory in (
            self.base_dir,
            self.modules_dir,
            self.storage_dir,
            self.limits_dir,
            self.muted_dir,
            self.digests_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self._token = secrets.token_urlsafe(24)
        self._server = await asyncio.start_server(self._on_conn, "127.0.0.1", 0)
        sockets = self._server.sockets or ()
        if not sockets:
            raise AgileError("Agile 控制通道启动失败（没有监听 socket）")
        self._port = int(sockets[0].getsockname()[1])
        self._mount_overview()
        names = [name for name in self.installed_names() if not self.is_disabled(name)]
        semaphore = asyncio.Semaphore(DEFAULT_LOAD_CONCURRENCY)

        async def autoload(name: str) -> None:
            async with semaphore:
                result = await self.load(name)
            if not result.get("ok"):
                log.warning("agile 模块自动加载失败: %s", result.get("message"))

        await asyncio.gather(*(autoload(name) for name in names))

    async def close(self) -> None:
        self._closing = True
        for task in list(self._restart_tasks):
            task.cancel()
        self._restart_tasks.clear()
        for name in list(self.workers):
            await self.unload(name, run_onunload=True)
        for name in list(self._event_tasks):
            await self._stop_event_sink(name)
        self._unmount_overview()
        server, self._server = self._server, None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()

    # ------------------------------------------------------------------
    # 控制通道
    # ------------------------------------------------------------------

    async def _on_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            hello = await read_frame(reader, timeout=15)
        except Exception:  # noqa: BLE001 - 坏握手直接断
            with contextlib.suppress(Exception):
                writer.close()
            return
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            with contextlib.suppress(Exception):
                writer.close()
            return
        if str(hello.get("token") or "") != self._token:
            with contextlib.suppress(Exception):
                writer.close()
            return
        worker = self.workers.get(str(hello.get("name") or ""))
        if worker is None or worker._writer is not None:  # noqa: SLF001 - 同一实现
            with contextlib.suppress(Exception):
                writer.close()
            return
        await worker.attach(reader, writer)
        with contextlib.suppress(Exception):
            await worker._safe_send(  # noqa: SLF001
                {"type": "welcome", "version": 1, "name": worker.name}
            )

    def on_worker_lost(self, worker: AgileWorker, reason: str) -> None:
        """worker 意外退出：失败开放、有限次退避重启（不自动重放在途请求）。"""
        if self.workers.get(worker.name) is not worker:
            return  # 已 reload / unload：旧进程的退出事件不能作用于新实例
        if worker._exit_handled:  # noqa: SLF001 - 同一实现
            return
        starting = worker.status == ModuleState.STARTING.value
        worker._exit_handled = True  # noqa: SLF001
        ready = worker._ready  # noqa: SLF001
        if ready is not None and not ready.done():
            ready.set_exception(AgileWorkerCrashed(reason))
        worker.reset_transport()
        worker.status = ModuleState.ERROR.value
        worker.last_error = reason
        worker.fail_pending(reason)
        if self._push_owner == worker.name:
            # 没有 onPush 时所有 push 直接走原路径（fail-open）
            self._push_owner = None
        if starting:
            # 首次启动就失败：交给 load() 报错，不进入重启循环
            return
        if self._closing or worker.name not in self.workers:
            return
        worker.restarts += 1
        if worker.restarts > self.max_restarts:
            log.error(
                "agile 模块 %s 连续失败 %d 次，停止重启（%s）",
                worker.name,
                worker.restarts,
                reason,
            )
            return
        backoff = DEFAULT_RESTART_BACKOFF * (2 ** (worker.restarts - 1))
        task = asyncio.create_task(
            self._restart_later(worker, backoff), name=f"agile-restart-{worker.name}"
        )
        self._restart_tasks.add(task)
        task.add_done_callback(self._restart_tasks.discard)

    async def _restart_later(self, worker: AgileWorker, delay: float) -> None:
        await asyncio.sleep(delay)
        if self._closing or self.workers.get(worker.name) is not worker:
            return
        try:
            await worker.start()
            await self.reactivate(worker)
            log.info("agile 模块 %s 已重启（第 %d 次）", worker.name, worker.restarts)
        except Exception as exc:  # noqa: BLE001 - 继续失败由 on_worker_lost 计数
            worker.status = ModuleState.ERROR.value
            worker.last_error = f"{type(exc).__name__}: {exc}"
            log.error("agile 模块 %s 重启失败: %s", worker.name, exc)
            self.on_worker_lost(worker, f"重启失败: {exc}")

    # ------------------------------------------------------------------
    # 模块管理
    # ------------------------------------------------------------------

    def module_path(self, name: str) -> Path:
        return self.modules_dir / f"{name}.py"

    def disabled_path(self, name: str) -> Path:
        return self.modules_dir / f"{name}.py.disabled"

    def is_disabled(self, name: str) -> bool:
        return self.disabled_path(name).is_file()

    def installed_names(self) -> list[str]:
        if not self.modules_dir.is_dir():
            return []
        names: list[str] = []
        for item in sorted(self.modules_dir.iterdir()):
            if item.is_file() and item.suffix == ".py":
                names.append(item.stem)
            elif item.is_file() and item.name.endswith(".py.disabled"):
                names.append(item.name[: -len(".py.disabled")])
        return names

    async def install(self, name: str, source: str) -> dict[str, Any]:
        """写源码 → 直接生效（不做 staged/test/activate 流程）。"""
        try:
            module_name = validate_module_name(name)
        except AgileError as exc:
            return {"ok": False, "message": str(exc)}
        text = str(source or "")
        target = self.module_path(module_name)
        try:
            compile(text, str(target), "exec")
        except SyntaxError as exc:
            return {
                "ok": False,
                "message": f"源码语法错误（{target.name}:{exc.lineno}）: {exc.msg}",
            }
        self.modules_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".py.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
        disabled = self.disabled_path(module_name)
        if disabled.is_file():
            disabled.unlink()
        if module_name in self.workers:
            await self.unload(module_name)
        result = await self.load(module_name)
        return result

    async def load(self, name: str) -> dict[str, Any]:
        try:
            module_name = validate_module_name(name)
        except AgileError as exc:
            return {"ok": False, "message": str(exc)}
        existing = self.workers.get(module_name)
        if existing is not None and existing.status in (
            ModuleState.LOADED.value,
            ModuleState.STARTING.value,
        ):
            return {"ok": False, "message": f"模块 {module_name} 已加载，如需重新加载请用 reload"}
        path = self.module_path(module_name)
        if not path.is_file():
            if self.is_disabled(module_name):
                return {
                    "ok": False,
                    "message": f"模块 {module_name} 已禁用（{self.disabled_path(module_name).name}）",
                }
            return {"ok": False, "message": f"模块文件不存在: {path}"}
        self.module_errors.pop(module_name, None)
        worker = AgileWorker(self, module_name, path)
        worker.tpm_limit = self._read_limit(module_name)
        self.workers[module_name] = worker
        self.logs.setdefault(module_name, AgileLogStore())
        try:
            await worker.start()
            await self._activate(worker)
        except Exception as exc:  # noqa: BLE001 - 单模块失败不阻塞其它模块
            worker.status = ModuleState.ERROR.value
            worker.last_error = f"{type(exc).__name__}: {exc}"
            self.module_errors[module_name] = worker.last_error
            await worker.stop()
            self._unmount_module(module_name)
            self.log_line(module_name, "ERROR", f"模块加载失败: {worker.last_error}")
            return {"ok": False, "message": f"加载模块 {module_name} 失败: {exc}"}
        self.log_line(
            module_name,
            "INFO",
            f"模块加载成功 (pid={worker.pid}, hooks={len(worker.hooks)})",
        )
        return {"ok": True, "message": f"模块 {module_name} 加载成功"}

    async def _activate(self, worker: AgileWorker) -> None:
        """挂 VFS 节点 → 检查 onPush 独占 → 跑 onload。"""
        self._unmount_module(worker.name)
        mounted: list[str] = []
        try:
            grouped: dict[str, dict[str, HookSpec]] = {}
            for hook in worker.hooks:
                if hook.kind not in (HookKind.CONTENT, HookKind.WRITE, HookKind.EDIT):
                    continue
                slot = grouped.setdefault(hook.path, {})
                if hook.kind.value in slot:
                    raise AgileError(
                        f"模块 {worker.name!r} 重复注册了 {hook.kind.value} hook: {hook.path}"
                    )
                slot[hook.kind.value] = hook
            for path, slot in grouped.items():
                node = self._build_node(worker, path, slot)
                content = slot.get(HookKind.CONTENT.value)
                self._mount(path, node, content.description if content else "")
                mounted.append(path)
            mounted.extend(self._mount_mirrors(worker))
        except Exception:
            for path in reversed(mounted):
                self._unmount_path(path)
            raise
        self._owned[worker.name] = mounted
        push_hook = worker.push_hook()
        if push_hook is not None:
            owner = self._push_owner
            if owner is not None and owner != worker.name:
                for path in reversed(mounted):
                    self._unmount_path(path)
                self._owned.pop(worker.name, None)
                raise AgileError(
                    f"每 Agent 至多一个 onPush 模块；当前占用: {owner!r}"
                    f"（{worker.name!r} 不能再注册）"
                )
            self._push_owner = worker.name
        await self._run_lifecycle(worker, "onload")
        worker.status = ModuleState.LOADED.value
        worker.last_error = None
        self._start_event_sink(worker)

    async def reactivate(self, worker: AgileWorker) -> None:
        """崩溃重启后的重挂载（新 hooks 可能不同）。"""
        await self._activate(worker)

    async def unload(self, name: str, *, run_onunload: bool = True) -> dict[str, Any]:
        module_name = str(name or "").strip()
        worker = self.workers.get(module_name)
        if worker is None:
            return {"ok": False, "message": f"模块 {module_name} 未加载"}
        if run_onunload and worker.alive:
            # 卸载不能让一个卡住的 onunload 拖住 Agent：有界等待后进入 terminate。
            await self._run_lifecycle(worker, "onunload", timeout=2.0)
        await self._stop_event_sink(module_name)
        await worker.stop()
        self._unmount_module(module_name)
        if self._push_owner == module_name:
            self._push_owner = None
        self.workers.pop(module_name, None)
        self.log_line(module_name, "INFO", "模块已卸载（VFS 节点与任务已逆向清理）")
        return {"ok": True, "message": f"模块 {module_name} 已卸载"}

    async def reload(self, name: str) -> dict[str, Any]:
        module_name = str(name or "").strip()
        if module_name not in self.workers:
            return await self.load(module_name)
        worker = self.workers[module_name]
        limit = worker.tpm_limit
        result = await self.unload(module_name)
        if not result.get("ok"):
            return result
        loaded = await self.load(module_name)
        if loaded.get("ok") and module_name in self.workers:
            await self.set_limit(module_name, limit)
        return loaded

    async def enable(self, name: str) -> dict[str, Any]:
        module_name = str(name or "").strip()
        try:
            module_name = validate_module_name(module_name)
        except AgileError as exc:
            return {"ok": False, "message": str(exc)}
        src, dst = self.disabled_path(module_name), self.module_path(module_name)
        if src.is_file():
            src.replace(dst)
        return await self.load(module_name)

    async def disable(self, name: str) -> dict[str, Any]:
        module_name = str(name or "").strip()
        try:
            module_name = validate_module_name(module_name)
        except AgileError as exc:
            return {"ok": False, "message": str(exc)}
        if module_name in self.workers:
            result = await self.unload(module_name)
            if not result.get("ok"):
                return result
        src, dst = self.module_path(module_name), self.disabled_path(module_name)
        if src.is_file():
            src.replace(dst)
            return {"ok": True, "message": f"模块 {module_name} 已禁用（{dst.name}）"}
        return {"ok": False, "message": f"模块文件不存在: {src}"}

    async def _run_lifecycle(
        self, worker: AgileWorker, which: str, timeout: float | None = 10.0
    ) -> None:
        for hook in worker.hooks:
            if hook.kind is not HookKind.LIFECYCLE or hook.lifecycle != which:
                continue
            try:
                await worker.call(HookKind.LIFECYCLE, hook.key, timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - 生命周期失败不炸加载 / 卸载
                self.log_line(
                    worker.name, "ERROR", f"{which} hook {hook.name!r} 失败: {exc}"
                )

    # ------------------------------------------------------------------
    # VFS 投影
    # ------------------------------------------------------------------

    def vfs(self) -> Any:
        if self.ctx is None:
            raise AgileError("AgileRuntime 还没绑定 RealmContext")
        return self.ctx.vfs

    @staticmethod
    def _basename(path: str) -> str:
        return path.rstrip("/").rsplit("/", 1)[-1] or "root"

    def _mount(self, path: str, node: VfsNode, description: str = "") -> None:
        vfs = self.vfs()
        try:
            vfs.mount_node(path, node, readonly=not node.writable, description=description)
        except Exception as exc:  # noqa: BLE001 - 统一成可读的冲突错误
            raise AgileError(f"VFS 路径冲突: {path} 已被占用（{exc}）") from exc

    def _build_node(
        self, worker: AgileWorker, path: str, slot: Mapping[str, HookSpec]
    ) -> VfsNode:
        """同一路径上的内容 / 写 / 编辑 hook 合成**一个**节点（faust 语义）。"""
        writable = HookKind.WRITE.value in slot or HookKind.EDIT.value in slot
        node = VfsNode(name=self._basename(path), writable=writable)
        content = slot.get(HookKind.CONTENT.value)
        if content is not None:
            node.provider = lambda _node: self._read_content(worker, content)
            node.should_be_included_in_search = True
        else:
            node.should_be_included_in_search = False
        write = slot.get(HookKind.WRITE.value)
        if write is not None:
            node.write_handler = lambda n, c: self._write_content(worker, write, n, c)
        edit = slot.get(HookKind.EDIT.value)
        if edit is not None:
            node.edit_handler = (
                lambda n, old, kwargs: self._edit_content(worker, edit, n, old, kwargs)
            )
        return node

    def _mount_mirrors(self, worker: AgileWorker) -> list[str]:
        name = worker.name
        paths: list[str] = []
        source_node = VfsNode(name=f"{name}.py", writable=False)
        source_node.provider = lambda _node: Text(self.module_source(name))
        self._mount(f"/agile/modules/{name}.py", source_node, f"Agile 模块 {name} 的源码镜像")
        paths.append(f"/agile/modules/{name}.py")

        status_node = VfsNode(name="status", writable=False)
        status_node.provider = lambda _node: Text(self.format_status(name))
        self._mount(f"/agile/{name}/status", status_node, f"Agile 模块 {name} 的运行状态")
        paths.append(f"/agile/{name}/status")

        all_node = VfsNode(name="all", writable=False)
        all_node.provider = lambda _node: Text(self.logs_text(name, None))
        self._mount(f"/agile/{name}/log/all", all_node, f"Agile 模块 {name} 的全部日志")
        paths.append(f"/agile/{name}/log/all")

        errors_node = VfsNode(name="errors", writable=False)
        errors_node.provider = lambda _node: Text(self.logs_text(name, "ERROR"))
        self._mount(f"/agile/{name}/log/errors", errors_node, f"Agile 模块 {name} 的错误日志")
        paths.append(f"/agile/{name}/log/errors")
        return paths

    def _mount_overview(self) -> None:
        if self._overview_mounted:
            return
        node = VfsNode(name="status", writable=False)
        node.provider = lambda _node: Text(self.format_overview())
        self._mount(self.overview_path, node, "全部 Agile 模块总览")
        self._overview_mounted = True

    def _unmount_overview(self) -> None:
        if not self._overview_mounted:
            return
        self._unmount_path(self.overview_path)
        self._overview_mounted = False

    def _unmount_path(self, path: str) -> None:
        if self.ctx is None:
            return
        with contextlib.suppress(Exception):
            self.ctx.vfs.unmount(path)

    def _unmount_module(self, name: str) -> None:
        for path in reversed(self._owned.pop(name, [])):
            self._unmount_path(path)
        dynamic = self._dynamic.pop(name, {})
        for path in reversed(sorted(dynamic)):
            self._unmount_path(path)

    # -- 内容 / 写 / 编辑 ----------------------------------------------

    async def _read_content(self, worker: AgileWorker, hook: HookSpec) -> Any:
        if not worker.alive:
            return Text(
                f"[agile:{worker.name}] 模块不可用: {worker.last_error or worker.status}"
            )
        try:
            value = await worker.call(HookKind.CONTENT, hook.key, (hook.path,))
        except AgileError as exc:
            return Text(f"[agile:{worker.name}] 模块不可用: {exc}")
        if isinstance(value, (Text, Image, Binary)):
            return value
        if isinstance(value, bytes):
            return Binary(data=value)
        return Text(str(value))

    async def _write_content(self, worker, hook, node: VfsNode, content: Any) -> None:
        view = node_view(node, hook.path, cache_strategy="")
        await worker.call(
            HookKind.WRITE, hook.key, (view, encode_content(content))
        )

    async def _edit_content(self, worker, hook, node: VfsNode, old: str, kwargs: Any) -> None:
        view = node_view(node, hook.path, cache_strategy="")
        await worker.call(HookKind.EDIT, hook.key, (view, old, dict(kwargs or {})))

    async def mount_dynamic(
        self,
        path: str,
        *,
        module: str,
        hook: str,
        kind: str,
        writable: bool,
        search: bool,
        description: str,
    ) -> None:
        """模块在运行期注册的动态节点（``agile.vfs_write_symbolic`` 等）。"""
        worker = self.workers.get(module)
        if worker is None:
            raise AgileError(f"模块 {module!r} 未加载，不能注册动态节点 {path}")
        nodes = self._dynamic.setdefault(worker.name, {})
        node = nodes.get(path)
        if node is None:
            node = VfsNode(name=self._basename(path), writable=writable)
            node.should_be_included_in_search = search
            self._mount(path, node, description)
            nodes[path] = node
        if kind == "content":
            node.provider = lambda _node: self._read_dynamic(worker, hook, path)
            node.should_be_included_in_search = search
        elif kind == "write":
            node.write_handler = (
                lambda n, c: worker.call(
                    HookKind.WRITE, hook, (node_view(n, path), encode_content(c))
                )
            )
            node.writable = True
            node.readonly = False
        else:
            node.edit_handler = (
                lambda n, old, kwargs: worker.call(
                    HookKind.EDIT, hook, (node_view(n, path), old, dict(kwargs or {}))
                )
            )
            node.writable = True
            node.readonly = False

    async def _read_dynamic(self, worker: AgileWorker, hook: str, path: str) -> Any:
        if not worker.alive:
            return Text(f"[agile:{worker.name}] 模块不可用: {worker.last_error or worker.status}")
        try:
            value = await worker.call(HookKind.CONTENT, hook, (path,))
        except AgileError as exc:
            return Text(f"[agile:{worker.name}] 模块不可用: {exc}")
        if isinstance(value, (Text, Image, Binary)):
            return value
        if isinstance(value, bytes):
            return Binary(data=value)
        return Text(str(value))

    async def write_text_node(self, path: str, content: Any, description: str = "") -> None:
        vfs = self.vfs()
        try:
            await vfs.write_async(path, content)
        except Exception as exc:  # noqa: BLE001 - 统一成 Agile 错误
            raise AgileError(f"写 VFS 节点失败 {path}: {exc}") from exc
        if description:
            node = await vfs.stat(path)
            if node is not None:
                node.description = description

    async def read_text_node(self, path: str, default: Any = None) -> str | None:
        vfs = self.vfs()
        try:
            content = await vfs.read(path)
        except Exception:  # noqa: BLE001 - 不存在 / 非文本都返回默认值
            return None if default is None else str(default)
        text = content_to_text(content) if content is not None else None
        return text if text is not None else (None if default is None else str(default))

    async def delete_node(self, path: str, *, module: str = "") -> None:
        owned = self._dynamic.get(module) or {}
        if path in owned:
            self._unmount_path(path)
            owned.pop(path, None)
            return
        try:
            ok, message = await self.vfs().remove(path)
        except Exception as exc:  # noqa: BLE001
            raise AgileError(f"删除 VFS 节点失败 {path}: {exc}") from exc
        if not ok:
            raise AgileError(f"删除 VFS 节点失败 {path}: {message}")

    # ------------------------------------------------------------------
    # push / 限流 / 日志
    # ------------------------------------------------------------------

    def check_limit(self, name: str) -> None:
        """60 秒滑动窗口；超限抛 ``RuntimeError``（由 worker 转成错误日志）。"""
        worker = self.workers.get(name)
        if worker is None:
            return
        limit = int(worker.tpm_limit or 0)
        if limit <= 0:
            return
        now = time.monotonic()
        while worker.trigger_times and now - worker.trigger_times[0] >= TPM_WINDOW_SECONDS:
            worker.trigger_times.popleft()
        if len(worker.trigger_times) >= limit:
            raise RuntimeError(
                f"agile:{name} 触发超过每分钟上限 {limit} 次"
                f"（当前 {TPM_WINDOW_SECONDS:.0f}s 窗口内 {len(worker.trigger_times)} 次），"
                "请降低触发频率或用 agileOperate(limit) 调高限制"
            )
        worker.trigger_times.append(now)

    async def module_push(self, params: Mapping[str, Any]) -> dict[str, Any]:
        module = str(params.get("_module") or self.name)
        self.check_limit(module)
        text = str(params.get("text") or "")
        if not text.strip():
            raise AgileError("agile.push() 需要非空 text")
        bucket = str(params.get("bucket") or "environment")
        if bucket not in BUCKETS:
            raise AgileError(f"agile.push() 的 bucket 非法: {bucket!r}")
        auto = bool(params.get("auto"))
        if auto and bucket != "major":
            raise AgileError("agile.push(auto=True) 只允许 bucket='major'")
        entry_id = str(params.get("id") or "") or f"agile:{module}:{next(self._seq)}"
        origin = str(params.get("origin") or f"agile:{module}")
        timeout = params.get("timeout")
        items = []
        for item in params.get("context") or ():
            data = dict(item or {})
            items.append(
                ContextItem(
                    source=str(data.get("source") or origin),
                    text=str(data.get("text") or ""),
                    meta=dict(data.get("meta") or {}),
                )
            )
        ctx = self.ctx
        if ctx is None:
            raise AgileError("AgileRuntime 还没绑定 RealmContext")
        ctx.push(
            text,
            bucket=bucket,
            auto=auto,
            origin=origin,
            timeout=None if timeout is None else float(timeout),
            context=items,
        )
        worker = self.workers.get(module)
        if worker is not None:
            worker.last_seen = time.time()
        return {"id": entry_id}

    def log_line(self, name: str, level: str, message: str) -> None:
        store = self.logs.setdefault(str(name), AgileLogStore())
        store.add(level, message)
        logger = get_logger(f"liorium.agile.{name}")
        method = getattr(logger, str(level).lower(), logger.info)
        method("%s", message)

    def logs_text(self, name: str, level: str | None) -> str:
        store = self.logs.get(str(name))
        if store is None:
            return f"(模块 {name} 暂无日志)"
        return store.format(level)

    # ------------------------------------------------------------------
    # 限流持久化
    # ------------------------------------------------------------------

    def _limit_file(self, name: str) -> Path:
        return self.limits_dir / f"{name}.limit"

    def _read_limit(self, name: str) -> int:
        path = self._limit_file(name)
        if not path.is_file():
            return DEFAULT_TPM_LIMIT
        try:
            return max(0, int(path.read_text(encoding="utf-8").strip() or 0))
        except (OSError, ValueError):
            return DEFAULT_TPM_LIMIT

    async def set_limit(self, name: str, limit: int) -> dict[str, Any]:
        worker = self.workers.get(str(name))
        if worker is None:
            return {"ok": False, "message": f"模块 {name} 未加载，无法修改限制"}
        value = max(0, int(limit))
        worker.tpm_limit = value
        self.limits_dir.mkdir(parents=True, exist_ok=True)
        self._limit_file(worker.name).write_text(str(value), encoding="utf-8")
        return {
            "ok": True,
            "message": f"模块 {worker.name} 的每分钟触发上限已设为 {value}（已持久化）",
        }

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    def module_source(self, name: str) -> str:
        for path in (self.module_path(name), self.disabled_path(name)):
            if path.is_file():
                try:
                    return path.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    return f"(读取失败: {exc})"
        return f"(模块文件不存在: {name})"

    def _window_count(self, worker: AgileWorker) -> int:
        now = time.monotonic()
        return sum(1 for t in worker.trigger_times if now - t < TPM_WINDOW_SECONDS)

    def format_overview(self) -> str:
        lines = ["# Agile 模块总览", "", f"模块目录: {self.modules_dir}", ""]
        items = self.installed_names()
        if not items:
            lines.append("(暂无模块文件)")
        for name in items:
            worker = self.workers.get(name)
            if self.is_disabled(name):
                lines.append(f"- {name} [disabled]")
            elif worker is not None:
                tail = f" (错误: {worker.last_error})" if worker.last_error else ""
                lines.append(f"- {name} [{worker.status}]{tail}")
            else:
                lines.append(f"- {name} [未加载]")
        return "\n".join(lines)

    def format_status(self, name: str) -> str:
        lines = [f"# agile/{name} 状态", ""]
        worker = self.workers.get(str(name))
        if worker is None:
            if self.is_disabled(name):
                lines.append("状态: disabled（文件已重命名 .py.disabled，enable 可恢复）")
            elif not self.module_path(name).is_file():
                lines.append("状态: 未安装（模块文件不存在）")
            else:
                lines.append("状态: 未加载（用 agileOperate load 加载）")
            return "\n".join(lines)
        lines.append(f"状态: {worker.status}")
        if worker.pid:
            lines.append(f"PID: {worker.pid}")
        lines.append(f"重启次数: {worker.restarts}")
        if worker.loaded_at:
            lines.append(
                "加载时间: "
                + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(worker.loaded_at))
            )
        if worker.last_seen:
            idle = max(0, int(time.time() - worker.last_seen))
            idle_text = (
                "刚刚"
                if idle < 60
                else (f"{idle // 60} 分钟前" if idle < 3600 else f"{idle // 3600} 小时前")
            )
            lines.append(
                "上次活动: "
                + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(worker.last_seen))
                + f"（{idle_text}）"
            )
        lines.append(f"文件: {worker.path}")
        if worker.last_error:
            lines.append(f"最近错误: {worker.last_error}")
        meta = worker.meta
        if meta is not None:
            lines.append(f"模块: {meta.name} v{meta.version} — {meta.description}")
        lines.append("")
        lines.append("注册的 hooks:")
        for hook in worker.hooks:
            lines.append(f"- {hook.kind.value}: {hook.name} {hook.signature}")
        content_paths = [h.path for h in worker.hooks if h.kind is HookKind.CONTENT]
        intervals = [h for h in worker.hooks if h.kind is HookKind.INTERVAL]
        lines.append("")
        lines.append(f"VFS 节点 ({len(content_paths)})  定时任务: {len(intervals)}")
        for path in content_paths:
            lines.append(f"- {path}")
        limit = int(worker.tpm_limit or 0)
        limit_text = "不限制" if limit <= 0 else f"{limit}/min"
        lines.append(
            f"触发限制: {limit_text}"
            f"（当前 {TPM_WINDOW_SECONDS:.0f}s 窗口内已触发 {self._window_count(worker)} 次）"
        )
        lines.append(f"onPush: {'是' if worker.push_hook() else '否'}")
        lines.append(f"onEvent: {'是' if worker.event_hook() else '否'}")
        dropped = self._event_dropped.get(worker.name, 0)
        errors = self._event_errors.get(worker.name, 0)
        if dropped or errors:
            lines.append(f"onEvent 丢弃/失败: {dropped} / {errors}（队列满或模块不可用）")
        return "\n".join(lines)

    def list_status(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in self.installed_names():
            worker = self.workers.get(name)
            disabled = self.is_disabled(name)
            storage_keys: list[str] = []
            storage_file = self.storage_dir / f"{name}.json"
            if storage_file.is_file():
                try:
                    raw = json.loads(storage_file.read_text(encoding="utf-8"))
                    storage_keys = list(raw) if isinstance(raw, dict) else []
                except (OSError, ValueError):
                    storage_keys = []
            out.append(
                {
                    "name": name,
                    "disabled": disabled,
                    "loaded": worker is not None
                    and worker.status == ModuleState.LOADED.value,
                    "status": (
                        "disabled"
                        if disabled
                        else (worker.status if worker is not None else "未加载")
                    ),
                    "last_error": worker.last_error if worker is not None else None,
                    "pid": worker.pid if worker is not None else None,
                    "restarts": worker.restarts if worker is not None else 0,
                    "vfs_count": (
                        len([h for h in worker.hooks if h.kind is HookKind.CONTENT])
                        if worker is not None
                        else 0
                    ),
                    "interval_count": (
                        len([h for h in worker.hooks if h.kind is HookKind.INTERVAL])
                        if worker is not None
                        else 0
                    ),
                    "storage_keys": storage_keys,
                    "log_count": len(self.logs.get(name).lines()) if name in self.logs else 0,
                    "on_push": bool(worker.push_hook()) if worker is not None else False,
                    "on_event": bool(worker.event_hook()) if worker is not None else False,
                    "event_dropped": self._event_dropped.get(name, 0),
                }
            )
        return out

__all__ = [
    "AgileError",
    "AgileRuntime",
    "AgileTimeout",
    "AgileWorker",
    "AgileWorkerCrashed",
    "DEFAULT_MAX_INFLIGHT",
    "DEFAULT_MAX_RESTARTS",
    "DEFAULT_TPM_LIMIT",
    "TPM_WINDOW_SECONDS",
    "WorkerInfo",
    "validate_module_name",
]
