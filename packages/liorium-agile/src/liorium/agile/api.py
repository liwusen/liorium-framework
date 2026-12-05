"""Agile 模块作者 API（worker 进程内使用）—— faust ``agile_base`` 的兼容面。

作者写法保持不变：

```python
from agile_base import AgileModule, AgileContext

module = AgileModule("weather", "天气模块")

@module.vfsContentFunc("/weather/state", cacheStrategy="cache@10")
async def state(_path):
    return "晴天"
```

迁移替换的是运行内核（每模块常驻子进程 / 协程 handler），不是作者契约。私有
Faust 对象（``agile.ctx``、直接改宿主 ``VfsNode``、传宿主 Python callable 之外的东西）
**明确不兼容**：能力都经过控制通道，参数必须是可 pickle 的值。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from .models import (
    BUCKETS,
    Continue,
    Decision,
    Escalate,
    EventView,
    HookKind,
    Mute,
    NodeView,
    PushEntry,
)

RPC = Callable[[str, dict[str, Any]], Awaitable[Any]]
"""``(method, params) -> result``；由 worker 注入（控制通道）。"""


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class AgileStorage:
    """模块级 KV 持久存储（单 JSON 文件：``<agile>/storage/<模块名>.json``）。

    并发策略与 faust 一致：同步实现 + ``RLock``；写盘 tmp + replace 原子替换。
    数据文件损坏时**抛错**（``json.JSONDecodeError`` 原样上抛）—— 静默清空会让模块
    以为自己是空的，比报错更糟。
    """

    _file_lock = threading.RLock()

    def __init__(self, module_name: str, data_dir: Path) -> None:
        self.name = str(module_name)
        self.path = Path(data_dir) / f"{self.name}.json"
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None

    def __enter__(self) -> "AgileStorage":
        """``with agile.storage:`` 跨 get/set 持锁，使读改写序列原子化（可重入）。"""
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._lock.release()
        return False

    def _ensure_loaded(self) -> None:
        if self._cache is None:
            with AgileStorage._file_lock:
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    raw = {}
                if not isinstance(raw, dict):
                    raise ValueError(f"storage 文件不是 JSON 对象: {self.path}")
                self._cache = dict(raw)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            self._ensure_loaded()
            assert self._cache is not None
            return self._cache.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._ensure_loaded()
            assert self._cache is not None
            self._cache[key] = value
            with AgileStorage._file_lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(self._cache, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.path)

# ---------------------------------------------------------------------------
# Hook 模型
# ---------------------------------------------------------------------------


class AgileHookType(str, Enum):
    VFS_CONTENT = "vfs_content"
    VFS_EDIT = "vfs_edit"
    VFS_WRITE = "vfs_write"
    INTERVAL_REGISTER = "interval_register"
    PUSH = "push"
    EVENT = "event"


@dataclass
class AgileHookBase:
    name: str
    description: str | None = None
    func: Callable[..., Any] | None = None
    attr: dict[str, Any] | None = None
    hookType: AgileHookType | None = None
    func_signature: str | None = None


# ---------------------------------------------------------------------------
# 上下文（worker 侧）
# ---------------------------------------------------------------------------


def _encode_content(value: Any) -> dict[str, Any]:
    """把作者给的内容变成可传输形状（只支持 str / bytes；其它转 str）。"""
    if isinstance(value, bytes):
        return {"kind": "binary", "data": value}
    if isinstance(value, str):
        return {"kind": "text", "text": value}
    return {"kind": "text", "text": str(value)}


class AgileContext:
    """交给模块 hook 的上下文（依赖注入见 :func:`build_invoker`）。

    所有方法都是 ``async``；``storage`` 是同步 KV（与 faust 一致）。
    """

    def __init__(
        self,
        *,
        name: str,
        storage: AgileStorage | None,
        rpc: RPC,
        in_push: Callable[[], bool],
        in_event: Callable[[], bool] | None = None,
        dynamic: "_DynamicHookStore | None" = None,
    ) -> None:
        self.agile_name = str(name)
        self.storage = storage
        self._rpc = rpc
        self._in_push = in_push
        self._in_event = in_event or (lambda: False)
        self._dynamic_register: Callable[[Callable[..., Any]], str] | None = (
            dynamic.register if dynamic is not None else None
        )

    # -- VFS -----------------------------------------------------------

    async def vfs_write(self, path: str, content: Any, description: str = "") -> None:
        await self._rpc(
            "vfs.write",
            {"path": str(path), "content": _encode_content(content), "description": description},
        )

    async def vfs_read_text(self, path: str, default: str = "") -> str:
        value = await self._rpc("vfs.read_text", {"path": str(path), "default": default})
        return default if value is None else str(value)

    async def vfs_write_symbolic(
        self,
        path: str,
        func: Callable[..., Any],
        writable: bool = False,
        should_be_included_in_search: bool = True,
        description: str = "",
    ) -> None:
        hook_id = self._register_dynamic(func)
        await self._rpc(
            "vfs.write_symbolic",
            {
                "path": str(path),
                "hook": hook_id,
                "writable": bool(writable),
                "search": bool(should_be_included_in_search),
                "description": description,
            },
        )

    async def vfs_set_write_handler(self, path: str, func: Callable[..., Any]) -> None:
        hook_id = self._register_dynamic(func)
        await self._rpc("vfs.set_write_handler", {"path": str(path), "hook": hook_id})

    async def vfs_set_edit_handler(self, path: str, func: Callable[..., Any]) -> None:
        hook_id = self._register_dynamic(func)
        await self._rpc("vfs.set_edit_handler", {"path": str(path), "hook": hook_id})

    async def vfs_delete(self, path: str) -> None:
        await self._rpc("vfs.delete", {"path": str(path)})

    def _register_dynamic(self, func: Callable[..., Any]) -> str:
        register = self._dynamic_register
        if register is None:
            raise RuntimeError("AgileContext 没有动态 handler 注册器（worker 注入缺失）")
        return str(register(func))

    # -- 入站 ----------------------------------------------------------

    async def push(
        self,
        text: str,
        *,
        id: str | None = None,
        bucket: str = "environment",
        auto: bool = False,
        origin: str | None = None,
        timeout: float | None = None,
        context: list[Mapping[str, Any]] | None = None,
    ) -> str:
        """投一条完整入站事件（参数与 ``agent.push()`` 对齐，见计划 §5.2）。

        ``onPush`` / ``onEvent`` handler 内禁止调用（会抛 ``RuntimeError``）：不需要
        递归深度 / 事件谱系 / 循环检测机制；监听者不能反过来影响事件流。
        """
        if self._in_push() or self._in_event():
            raise RuntimeError(
                "onPush / onEvent handler 内禁止 agile.push() / event_fire()（计划 §6.3）"
            )
        if not str(text or "").strip():
            raise ValueError("agile.push() 需要非空 text")
        chosen = str(bucket or "environment").strip().lower()
        if chosen not in BUCKETS:
            raise ValueError(f"agile.push() 的 bucket 必须是 {' / '.join(BUCKETS)}")
        if auto and chosen != "major":
            raise ValueError("agile.push(auto=True) 只允许 bucket='major'")
        payload = {
            "id": id,
            "text": text,
            "bucket": chosen,
            "auto": bool(auto),
            "origin": str(origin) if origin else f"agile:{self.agile_name}",
            "timeout": timeout,
            "context": [dict(item) for item in (context or [])],
        }
        result = await self._rpc("push", payload)
        return str((result or {}).get("id") or "")

    async def event_fire(
        self,
        event_name: str,
        data: Any = None,
        recall_description: str = "Agent 可读的描述",
        lifespan: int = 7200,
        priority: str = "normal",
    ) -> None:
        """faust 兼容的事件接口；映射到完整 push（事件名与 payload 不丢）。"""
        priority_map = {"interrupt": "immediate", "normal": "major", "batched": "batched"}
        bucket = priority_map.get(str(priority or "normal").strip().lower())
        if bucket is None:
            raise ValueError("event_fire 的 priority 只能是 interrupt / normal / batched")
        payload_text = json.dumps(data, ensure_ascii=False, default=str, sort_keys=True)
        text = (
            f"[agile:{self.agile_name}] 事件 {event_name}\n"
            f"{recall_description}\n"
            f"payload: {payload_text}"
        )
        await self.push(
            text,
            bucket=bucket,
            origin=f"agile:{self.agile_name}:{event_name}",
            timeout=float(lifespan) if lifespan else None,
        )

    # -- 日志 ----------------------------------------------------------

    async def log(self, level: str, msg: str) -> None:
        await self._rpc("log", {"level": str(level).upper(), "message": str(msg)})

    async def linfo(self, msg: str) -> None:
        await self.log("INFO", msg)

    async def ldebug(self, msg: str) -> None:
        await self.log("DEBUG", msg)

    async def lwarning(self, msg: str) -> None:
        await self.log("WARNING", msg)

    async def lerror(self, msg: str) -> None:
        await self.log("ERROR", msg)

    async def lcritical(self, msg: str) -> None:
        await self.log("CRITICAL", msg)

    # -- Processor -----------------------------------------------------

    async def processor(
        self,
        name: str,
        data: Any,
        *,
        config: dict[str, Any] | None = None,
        timeout: float | None = None,
        wait_timeout: float | None = None,
    ) -> Any:
        """调用受管 Processor（借出 → 等就绪 → invoke → 归还）。"""
        return await self._rpc(
            "processor",
            {
                "name": str(name),
                "data": data,
                "config": dict(config or {}),
                "timeout": timeout,
                "wait_timeout": wait_timeout,
            },
        )

    async def processor_status(self, name: str) -> dict[str, Any]:
        result = await self._rpc("processor_status", {"name": str(name)})
        return dict(result or {})


# ---------------------------------------------------------------------------
# 模块
# ---------------------------------------------------------------------------


class AgileModule:
    """一个 Agile 模块（作者构造，worker 加载）。"""

    def __init__(self, name: str, description: str, version: str = "1.0.0") -> None:
        self.name = str(name)
        self.hooks: dict[str, AgileHookBase] = {}
        self.description = str(description)
        self.version = str(version)

    def vfsContentFunc(
        self, path: str, cacheStrategy: str = "cache@10", description: str = ""
    ):
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            key = f"{AgileHookType.VFS_CONTENT.value}::{path}"
            self.hooks[key] = AgileHookBase(
                name=path,
                func=func,
                hookType=AgileHookType.VFS_CONTENT,
                attr={
                    "cacheStrategy": cacheStrategy,
                    "path": path,
                    "description": str(description or ""),
                },
            )
            return func

        return decorator

    def vfsEditHook(self, path: str):
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            key = f"{AgileHookType.VFS_EDIT.value}::{path}"
            self.hooks[key] = AgileHookBase(
                name=path, func=func, hookType=AgileHookType.VFS_EDIT, attr={"path": path}
            )
            return func

        return decorator

    def vfsWriteHook(self, path: str):
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            key = f"{AgileHookType.VFS_WRITE.value}::{path}"
            self.hooks[key] = AgileHookBase(
                name=path, func=func, hookType=AgileHookType.VFS_WRITE, attr={"path": path}
            )
            return func

        return decorator

    def registerInterval(self, intervalExpr: int):
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.hooks[func.__name__] = AgileHookBase(
                name=func.__name__,
                func=func,
                hookType=AgileHookType.INTERVAL_REGISTER,
                attr={"intervalExpr": intervalExpr},
            )
            return func

        return decorator

    def onloadHook(self):
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.hooks[func.__name__] = AgileHookBase(
                name=func.__name__, func=func, hookType=None, attr={"onload": True}
            )
            return func

        return decorator

    def onunloadHook(self):
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.hooks[func.__name__] = AgileHookBase(
                name=func.__name__, func=func, hookType=None, attr={"onunload": True}
            )
            return func

        return decorator

    def onPush(self):
        """注册入站事件 handler（每 Agent 至多一个已加载模块可以声明）。"""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            key = f"{AgileHookType.PUSH.value}::{func.__name__}"
            self.hooks[key] = AgileHookBase(
                name=func.__name__, func=func, hookType=AgileHookType.PUSH, attr={}
            )
            return func

        return decorator

    def onEvent(self):
        """注册出站事件监听（**只读**；每模块至多一个 handler）。

        handler 收到 :class:`EventView`（``type`` / ``payload`` / ``turn_id``），返回值
        被忽略，不能改事件、不能决定投递；异常只记日志。慢 handler 在队列满时丢最旧。
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            if any(
                hook.hookType is AgileHookType.EVENT for hook in self.hooks.values()
            ):
                raise ValueError("每模块至多一个 onEvent handler")
            key = f"{AgileHookType.EVENT.value}::{func.__name__}"
            self.hooks[key] = AgileHookBase(
                name=func.__name__, func=func, hookType=AgileHookType.EVENT, attr={}
            )
            return func

        return decorator

    def buildSignature(self) -> None:
        for hook in self.hooks.values():
            if hook.func is not None:
                try:
                    hook.func_signature = str(inspect.signature(hook.func))
                except (TypeError, ValueError):  # pragma: no cover - 内建函数
                    hook.func_signature = ""

    def getHooks(self) -> dict[str, AgileHookBase]:
        self.buildSignature()
        return self.hooks


# ---------------------------------------------------------------------------
# 调用器（依赖注入 + 同步兼容）
# ---------------------------------------------------------------------------


def build_invoker(func: Callable[..., Any], agile: AgileContext) -> Callable[..., Any]:
    """按 hook 函数签名构造 async 调用器。

    - 签名中**类型注解为 ``AgileContext``** 的参数（任意参数名）自动注入 ``agile``；
    - 位置参数按调用方给的顺序填（未声明对应形参的多余参数被忽略）；
    - 其余关键字参数按名匹配，``**kwargs`` 兜底；
    - **同步函数用 ``asyncio.to_thread``** 执行：模块 loop 不会被阻塞（计划决策表）。
    """
    sig = inspect.signature(func)
    pos_params = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    kw_params = [p for p in sig.parameters.values() if p.kind == inspect.Parameter.KEYWORD_ONLY]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    is_async = inspect.iscoroutinefunction(func)

    def _is_agile(param: inspect.Parameter) -> bool:
        """``AgileContext`` 注解（``from __future__ import annotations`` 时是字符串）。"""
        annotation = param.annotation
        return annotation is AgileContext or annotation == "AgileContext" or getattr(
            annotation, "__name__", ""
        ) == "AgileContext"

    def _bind(vfs_args: tuple[Any, ...], vfs_kwargs: dict[str, Any]) -> tuple[list, dict]:
        call_args: list[Any] = []
        call_kwargs: dict[str, Any] = {}
        rest = dict(vfs_kwargs)
        idx = 0
        for p in pos_params:
            if _is_agile(p):
                call_kwargs[p.name] = agile
            elif idx < len(vfs_args):
                call_args.append(vfs_args[idx])
                idx += 1
            elif p.name in rest:
                call_kwargs[p.name] = rest.pop(p.name)
            elif p.default is not inspect.Parameter.empty:
                continue
            else:
                raise TypeError(f"missing required argument: {p.name!r}")
        if has_var_pos and idx < len(vfs_args):
            call_args.extend(vfs_args[idx:])
        for p in kw_params:
            if _is_agile(p):
                call_kwargs[p.name] = agile
            elif p.name in rest:
                call_kwargs[p.name] = rest.pop(p.name)
        if has_var_kw:
            call_kwargs.update(rest)
        return call_args, call_kwargs

    async def invoke(*vfs_args: Any, **vfs_kwargs: Any) -> Any:
        call_args, call_kwargs = _bind(vfs_args, vfs_kwargs)
        if is_async:
            return await func(*call_args, **call_kwargs)
        result = await asyncio.to_thread(func, *call_args, **call_kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    return invoke


class _DynamicHookStore:
    """动态 handler（``vfs_write_symbolic`` / write / edit）的本地登记表。"""

    def __init__(self) -> None:
        self._items: dict[str, Callable[..., Any]] = {}
        self._seq = 0

    def register(self, func: Callable[..., Any]) -> str:
        if not callable(func):
            raise TypeError("动态 handler 必须是可调用对象")
        self._seq += 1
        hook_id = f"dyn:{self._seq}"
        self._items[hook_id] = func
        return hook_id

    def get(self, hook_id: str) -> Callable[..., Any] | None:
        return self._items.get(hook_id)


__all__ = [
    "AgileContext",
    "AgileHookBase",
    "AgileHookType",
    "AgileModule",
    "AgileStorage",
    "BUCKETS",
    "Continue",
    "Decision",
    "Escalate",
    "EventView",
    "HookKind",
    "Mute",
    "NodeView",
    "PushEntry",
    "_DynamicHookStore",
    "build_invoker",
]
