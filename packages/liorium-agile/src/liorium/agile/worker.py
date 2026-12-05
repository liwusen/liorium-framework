"""Agile 模块 worker 进程（每个已加载模块一个常驻子进程）。

职责（计划 §4.1）：

- 加载**单个**模块源码，构造 ``AgileModule``；
- 在模块专属 event loop 里执行 hook / handler（同步 handler 走 ``asyncio.to_thread``）；
- 管理自己的 interval 协程、内容缓存、同步 KV storage；
- 通过控制通道调用宿主能力（VFS / push / 日志 / Processor）。

启动：``python -m liorium.agile.worker``，环境变量见 :data:`ENV_*`；连接宿主监听的
loopback 端口并发送带 token 的 ``hello``。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import time
import types
import traceback
from pathlib import Path
from typing import Any

from .api import (
    AgileContext,
    AgileHookType,
    AgileModule,
    AgileStorage,
    _DynamicHookStore,
    build_invoker,
)
from .models import (
    CachePolicy,
    Continue,
    Decision,
    HookKind,
    HookSpec,
    ModuleMeta,
    decision_to_payload,
    decode_content,
)
from .protocol import (
    ProtocolError,
    error_payload,
    exception_from,
    read_frame,
    write_frame,
)

ENV_HOST = "LIORIUM_AGILE_HOST"
ENV_PORT = "LIORIUM_AGILE_PORT"
ENV_TOKEN = "LIORIUM_AGILE_TOKEN"
ENV_NAME = "LIORIUM_AGILE_NAME"
ENV_PATH = "LIORIUM_AGILE_PATH"
ENV_STORAGE = "LIORIUM_AGILE_STORAGE"
ENV_MAX_INFLIGHT = "LIORIUM_AGILE_MAX_INFLIGHT"

_AGILE_BASE_EXPORTS = (
    "AgileContext",
    "AgileHookType",
    "AgileModule",
    "AgileStorage",
    "Continue",
    "Decision",
    "Escalate",
    "EventView",
    "Mute",
    "NodeView",
    "PushEntry",
    "build_invoker",
)
"""``agile_base`` 兼容模块导出的名字（旧模块 ``from agile_base import ...``）。"""


def _install_agile_base_shim() -> None:
    """把作者 API 暴露成 ``agile_base``（旧模块的导入路径）。"""
    from . import api as _api

    shim = types.ModuleType("agile_base")
    shim.__doc__ = "Agile 模块作者 API 的兼容入口（liorium.agile.api 的别名）。"
    for name in _AGILE_BASE_EXPORTS:
        setattr(shim, name, getattr(_api, name))
    setattr(shim, "__all__", list(_AGILE_BASE_EXPORTS))
    sys.modules["agile_base"] = shim


def _normalize_vfs_path(path: str) -> str:
    """``faustbot://weather/state`` → ``/weather/state``；``agile://status`` → ``/agile/status``。"""
    text = str(path or "").strip()
    if text.startswith("faustbot://"):
        text = "/" + text[len("faustbot://") :]
    elif text.startswith("agile://"):
        text = "/agile/" + text[len("agile://") :].lstrip("/")
    if not text.startswith("/"):
        text = "/" + text
    return text


class WorkerRuntime:
    """一个模块 worker 的运行时（连接、hook 执行、RPC）。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self.name = ""
        self.module: AgileModule | None = None
        self.agile: AgileContext | None = None
        self._handlers: dict[str, Any] = {}
        self._invokers: dict[str, Any] = {}
        self._cache_state: dict[str, dict[str, Any]] = {}
        self._cache_policy: dict[str, tuple[CachePolicy, float]] = {}
        self._dynamic = _DynamicHookStore()
        self._in_push = 0
        self._in_event = 0
        self._rpc_seq = 0
        self._rpc_futures: dict[int, asyncio.Future[Any]] = {}
        self._calls: dict[str, asyncio.Task[Any]] = {}
        self._intervals: list[asyncio.Task[None]] = []
        self._write_lock = asyncio.Lock()
        self._closing = False
        self._sem = asyncio.Semaphore(8)

    # ------------------------------------------------------------------
    # 控制通道
    # ------------------------------------------------------------------

    async def send(self, payload: dict[str, Any]) -> None:
        async with self._write_lock:
            await write_frame(self._writer, payload)

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """调用宿主；返回结果或抛 ``RuntimeError``（宿主错误描述）。"""
        self._rpc_seq += 1
        req_id = self._rpc_seq
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._rpc_futures[req_id] = future
        await self.send({"type": "rpc", "id": req_id, "method": method, "params": dict(params or {})})
        return await future

    # ------------------------------------------------------------------
    # 加载
    # ------------------------------------------------------------------

    def load_module(self, path: Path, storage_dir: Path) -> ModuleMeta:
        _install_agile_base_shim()
        sys_name = f"agile_module_{self.name}"
        spec = importlib.util.spec_from_file_location(sys_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"无法为 {path} 创建 import spec")
        module = importlib.util.module_from_spec(spec)
        sys.modules[sys_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(sys_name, None)
            raise
        factory = getattr(module, "get_agile_module", None)
        if not callable(factory):
            raise TypeError(f"{path.name} 没有 get_agile_module()")
        agile_module = factory()
        if not isinstance(agile_module, AgileModule):
            raise TypeError(
                f"{path.name} 的 get_agile_module() 未返回 AgileModule 实例"
                f"（收到 {type(agile_module).__name__}）"
            )
        self.module = agile_module
        self.agile = AgileContext(
            name=self.name,
            storage=AgileStorage(self.name, storage_dir),
            rpc=self.rpc,
            in_push=lambda: self._in_push > 0,
            in_event=lambda: self._in_event > 0,
            dynamic=self._dynamic,
        )
        return ModuleMeta(
            name=agile_module.name,
            description=agile_module.description,
            version=agile_module.version,
        )

    def hook_specs(self) -> list[HookSpec]:
        module = self.module
        if module is None:
            return []
        specs: list[HookSpec] = []
        for key, hook in module.getHooks().items():
            if hook.func is None:
                continue
            self._handlers[key] = hook.func
            attr = hook.attr or {}
            if hook.hookType is AgileHookType.VFS_CONTENT:
                path = _normalize_vfs_path(hook.name)
                cache = str(attr.get("cacheStrategy") or "cache@10")
                self._cache_policy[key] = CachePolicy.parse(cache)
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.CONTENT,
                        path=path,
                        name=path,
                        description=str(attr.get("description") or ""),
                        cache_strategy=cache,
                        signature=hook.func_signature or "",
                    )
                )
            elif hook.hookType is AgileHookType.VFS_WRITE:
                path = _normalize_vfs_path(hook.name)
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.WRITE,
                        path=path,
                        name=path,
                        signature=hook.func_signature or "",
                    )
                )
            elif hook.hookType is AgileHookType.VFS_EDIT:
                path = _normalize_vfs_path(hook.name)
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.EDIT,
                        path=path,
                        name=path,
                        signature=hook.func_signature or "",
                    )
                )
            elif hook.hookType is AgileHookType.INTERVAL_REGISTER:
                try:
                    interval = float(attr.get("intervalExpr") or 60)
                except (TypeError, ValueError):
                    interval = 60.0
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.INTERVAL,
                        name=hook.name,
                        interval=max(1.0, interval),
                        signature=hook.func_signature or "",
                    )
                )
            elif hook.hookType is AgileHookType.PUSH:
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.PUSH,
                        name=hook.name,
                        signature=hook.func_signature or "",
                    )
                )
            elif hook.hookType is AgileHookType.EVENT:
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.EVENT,
                        name=hook.name,
                        signature=hook.func_signature or "",
                    )
                )
            elif attr.get("onload") or attr.get("onunload"):
                specs.append(
                    HookSpec(
                        key=key,
                        kind=HookKind.LIFECYCLE,
                        name=hook.name,
                        lifecycle="onload" if attr.get("onload") else "onunload",
                        signature=hook.func_signature or "",
                    )
                )
        return specs

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------

    async def execute(self, kind: HookKind, key: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """执行一个 hook；内容 / onEvent 的错误隔离成日志，其它类型上抛给宿主。"""
        func = self._handlers.get(key) or self._dynamic.get(key)
        if func is None:
            raise KeyError(f"未知 hook: {key!r}")
        assert self.agile is not None
        invoker = self._invokers.get(key)
        if invoker is None:
            invoker = build_invoker(func, self.agile)
            self._invokers[key] = invoker
        try:
            if kind is HookKind.CONTENT:
                return await self._run_content(key, invoker, args)
            if kind is HookKind.WRITE and len(args) >= 2:
                args = (args[0], decode_content(args[1]))
            if kind is HookKind.PUSH:
                self._in_push += 1
                try:
                    value = await invoker(*args, **kwargs)
                finally:
                    self._in_push -= 1
                return _decision_payload(value)
            if kind is HookKind.EVENT:
                self._in_event += 1
                try:
                    await invoker(*args, **kwargs)
                finally:
                    self._in_event -= 1
                return None
            return await invoker(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if kind is HookKind.CONTENT:
                await self._safe_log("ERROR", f"hook 执行异常: {type(exc).__name__}: {exc}")
                return f"[agile:{self.name}] 模块 hook 执行异常: {type(exc).__name__}: {exc}"
            if kind is HookKind.EVENT:
                # 监听者出错只影响它自己：不打断事件流，也不回错误帧。
                await self._safe_log(
                    "ERROR", f"onEvent 执行异常（已忽略）: {type(exc).__name__}: {exc}"
                )
                return None
            raise

    async def _run_content(self, key: str, invoker: Any, args: tuple[Any, ...]) -> Any:
        policy, seconds = self._cache_policy.get(key, (CachePolicy.CACHE, 10.0))
        state = self._cache_state.setdefault(
            key, {"last": 0.0, "cached": None, "cached_at": 0.0}
        )
        now = time.monotonic()
        if policy is CachePolicy.NONE:
            return await invoker(*args)
        if policy is CachePolicy.CACHE:
            if state["cached_at"] and now - state["cached_at"] < seconds:
                return state["cached"]
            state["cached"] = await invoker(*args)
            state["cached_at"] = time.monotonic()
            return state["cached"]
        if policy is CachePolicy.WAIT:
            if state["last"] and now - state["last"] < seconds:
                await asyncio.sleep(seconds - (now - state["last"]))
            try:
                return await invoker(*args)
            finally:
                state["last"] = time.monotonic()
        # ERROR
        elapsed = now - state["last"] if state["last"] else 0.0
        if state["last"] and elapsed < seconds:
            return (
                f"[agile:{self.name}] 读取过于频繁: 距上次 {elapsed:.1f}s, "
                f"需至少 {seconds:.0f}s 间隔"
            )
        try:
            return await invoker(*args)
        finally:
            state["last"] = time.monotonic()

    async def _safe_log(self, level: str, message: str) -> None:
        try:
            await self.rpc("log", {"level": level, "message": message})
        except Exception:  # noqa: BLE001 - 日志失败不能吃掉 hook 结果
            pass

    # ------------------------------------------------------------------
    # interval
    # ------------------------------------------------------------------

    def start_intervals(self, specs: list[HookSpec]) -> None:
        for spec in specs:
            if spec.kind is not HookKind.INTERVAL or spec.interval <= 0:
                continue
            self._intervals.append(
                asyncio.create_task(self._interval_loop(spec), name=f"agile-interval-{spec.key}")
            )

    async def _interval_loop(self, spec: HookSpec) -> None:
        while not self._closing:
            await asyncio.sleep(spec.interval)
            if self._closing:
                return
            async with self._sem:
                try:
                    await self.execute(HookKind.INTERVAL, spec.key, (), {})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - interval 异常不能停掉循环
                    await self._safe_log(
                        "ERROR", f"interval 任务异常: {type(exc).__name__}: {exc}"
                    )

    # ------------------------------------------------------------------
    # 帧分发
    # ------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                frame = await read_frame(self._reader)
            except ProtocolError:
                return
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            if not isinstance(frame, dict):
                continue
            kind = frame.get("type")
            if kind == "rpc_result":
                self._resolve_rpc(frame)
                continue
            if kind == "call":
                self._start_call(frame)
                continue
            if kind == "cancel":
                task = self._calls.pop(str(frame.get("id") or ""), None)
                if task is not None and not task.done():
                    task.cancel()
                continue
            if kind == "shutdown":
                await self._shutdown()
                return

    def _resolve_rpc(self, frame: dict[str, Any]) -> None:
        future = self._rpc_futures.pop(int(frame.get("id") or 0), None)
        if future is None or future.done():
            return
        if frame.get("ok"):
            future.set_result(frame.get("result"))
        else:
            future.set_exception(exception_from(frame.get("error")))

    def _start_call(self, frame: dict[str, Any]) -> None:
        call_id = str(frame.get("id") or "")
        task = asyncio.create_task(self._run_call(call_id, frame), name=f"agile-call-{call_id}")
        self._calls[call_id] = task

        def _done(t: asyncio.Task[Any]) -> None:
            self._calls.pop(call_id, None)

        task.add_done_callback(_done)

    async def _run_call(self, call_id: str, frame: dict[str, Any]) -> None:
        kind = HookKind(str(frame.get("kind") or "content"))
        key = str(frame.get("key") or "")
        args = tuple(frame.get("args") or ())
        kwargs = dict(frame.get("kwargs") or {})
        timeout = frame.get("timeout")
        try:
            async with self._sem:
                if timeout is None:
                    value = await self.execute(kind, key, args, kwargs)
                else:
                    value = await asyncio.wait_for(
                        self.execute(kind, key, args, kwargs), float(timeout)
                    )
        except asyncio.CancelledError:
            if not self._closing:
                await self._safe_send(
                    {"type": "result", "id": call_id, "ok": False, "error": error_payload(asyncio.CancelledError("已取消"))}
                )
            raise
        except TimeoutError:
            await self._safe_send(
                {
                    "type": "result",
                    "id": call_id,
                    "ok": False,
                    "error": {"type": "TimeoutError", "message": f"handler 超时（{timeout}s）"},
                }
            )
            return
        except Exception as exc:  # noqa: BLE001 - 任何 handler 异常都要回错误帧
            await self._safe_send(
                {"type": "result", "id": call_id, "ok": False, "error": error_payload(exc)}
            )
            return
        await self._safe_send({"type": "result", "id": call_id, "ok": True, "result": value})

    async def _safe_send(self, payload: dict[str, Any]) -> None:
        try:
            await self.send(payload)
        except (ConnectionError, OSError, ProtocolError):
            pass

    async def _shutdown(self) -> None:
        self._closing = True
        tasks = [t for t in self._calls.values() if not t.done()]
        for task in tasks:
            task.cancel()
        for task in self._intervals:
            task.cancel()
        for task in [*tasks, *self._intervals]:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


def _decision_payload(value: Any) -> dict[str, Any]:
    """onPush 返回值 → 跨进程决策；``None`` / 非法类型按 Continue（宿主记审计）。"""
    if isinstance(value, Decision):
        return decision_to_payload(value)
    return decision_to_payload(Continue())


async def _amain() -> int:
    port = int(os.environ.get(ENV_PORT, "0") or 0)
    token = os.environ.get(ENV_TOKEN, "")
    name = os.environ.get(ENV_NAME, "")
    path = os.environ.get(ENV_PATH, "")
    storage = os.environ.get(ENV_STORAGE, "")
    host = os.environ.get(ENV_HOST, "127.0.0.1")
    if not port or not token or not name or not path or not storage:
        print("liorium agile worker: 缺少 LIORIUM_AGILE_* 环境变量", file=sys.stderr)
        return 2
    try:
        max_inflight = max(1, int(os.environ.get(ENV_MAX_INFLIGHT, "8")))
    except ValueError:
        max_inflight = 8
    try:
        reader, writer = await asyncio.open_connection(host, port)
    except OSError as exc:
        print(f"liorium agile worker: 连接宿主失败: {exc}", file=sys.stderr)
        return 2
    runtime = WorkerRuntime(reader, writer)
    runtime.name = name
    runtime._sem = asyncio.Semaphore(max_inflight)  # noqa: SLF001 - worker 内部字段
    try:
        await runtime.send(
            {
                "type": "hello",
                "token": token,
                "name": name,
                "pid": os.getpid(),
                "version": 1,
            }
        )
        welcome = await read_frame(reader, timeout=20)
        if not isinstance(welcome, dict) or welcome.get("type") != "welcome":
            raise ProtocolError(f"握手失败: {welcome!r}")
        meta = runtime.load_module(Path(path), Path(storage))
        specs = runtime.hook_specs()
        await runtime.send(
            {"type": "ready", "meta": meta, "hooks": specs, "pid": os.getpid()}
        )
        runtime.start_intervals(specs)
        await runtime.run()
    except ProtocolError as exc:
        print(f"liorium agile worker: 协议错误: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - 加载失败要回给宿主（ready 之前）
        try:
            await runtime.send(
                {"type": "load_error", "error": error_payload(exc), "detail": traceback.format_exc()}
            )
        except Exception:  # noqa: BLE001
            pass
        return 1
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
    return 0


def main() -> int:
    try:
        return asyncio.run(_amain())
    except KeyboardInterrupt:  # pragma: no cover - 信号路径
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
