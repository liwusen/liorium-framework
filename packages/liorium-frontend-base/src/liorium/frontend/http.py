"""进程级 HTTP 挂载表与常驻 ASGI 分发器（计划 §3，方案 A1）。

根应用在启动期冻结路由，只挂一个 :class:`DynamicDispatcher`；前端把自己的
``APIRouter`` 包成独立 FastAPI 子应用，注册到这里。reload 只换表项，不重启监听。

只依赖标准库与 ASGI 契约；``FastAPI`` 只在 :meth:`HttpMountRegistry.mount_router`
内部惰性 import，因此 ``liorium-frontend-base`` 不需要声明 fastapi 依赖。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

_LOG = logging.getLogger("liorium.frontend.http")

ASGIApp = Callable[[dict, Callable, Callable], Awaitable[None]]

DEFAULT_DRAIN_TIMEOUT = 5.0

_DRAIN_POLL_INTERVAL = 0.01

_NEED_LOOP_MESSAGE = (
    "HTTP 挂载需要先绑定事件循环：请先在 gateway/uvicorn 启动期调用 "
    "liorium.frontend.http.bind_loop(loop)"
)


# ---------------------------------------------------------------------------
# 挂载项
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class HttpMount:
    """一个前缀上的子应用。

    公开字段 ``prefix`` / ``owner`` / ``retired``；其余是挂载器的运行时状态。
    ``retired`` 置位后 :meth:`HttpMountRegistry.lookup` 立即不再命中，
    但在途请求排空、lifespan 退出之前仍留在表里。
    """

    prefix: str
    app: ASGIApp
    owner: str
    retired: bool = False
    _inflight: int = field(default=0, repr=False)
    _closing: bool = field(default=False, repr=False)
    _lifespan_cm: Any = field(default=None, repr=False)
    _lifespan_state: Mapping[str, Any] | None = field(default=None, repr=False)

    @property
    def inflight(self) -> int:
        """当前在途请求数。"""
        return self._inflight

    async def enter(self) -> bool:
        """在途计数 +1。已 retired 时返回 ``False``（调用方应按未命中处理）。"""
        if self.retired:
            return False
        self._inflight += 1
        return True

    async def exit(self) -> None:
        """在途计数 -1。"""
        if self._inflight > 0:
            self._inflight -= 1


# ---------------------------------------------------------------------------
# 前缀 / 路径工具
# ---------------------------------------------------------------------------


def _validate_prefix(prefix: str) -> None:
    if not isinstance(prefix, str) or not prefix:
        raise ValueError("HTTP 前缀必须是非空字符串")
    if not prefix.startswith("/"):
        raise ValueError(f"HTTP 前缀必须以 '/' 开头: {prefix!r}")
    if prefix == "/" or prefix.endswith("/"):
        raise ValueError(f"HTTP 前缀不能有尾斜杠: {prefix!r}")
    if ".." in prefix.split("/"):
        raise ValueError(f"HTTP 前缀不能包含 '..' 段: {prefix!r}")


def _route_path(scope: Mapping[str, Any]) -> str:
    """与 Starlette ``get_route_path`` 等价：去掉已经消费掉的 ``root_path``。"""
    path = str(scope.get("path") or "/")
    root = scope.get("root_path") or ""
    if not root:
        return path
    if path == root:
        return "/"
    if path.startswith(root) and path[len(root) : len(root) + 1] == "/":
        return path[len(root) :]
    return path


def _matches(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------


class HttpMountRegistry:
    """前缀 → 子应用的进程级注册表。

    写入用一把短 ``threading.Lock`` 做 copy-on-write（表项是不可变快照），
    请求热路径只读原子替换后的 :attr:`_routes` / :attr:`_snapshot`，无锁。
    """

    def __init__(self, *, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT) -> None:
        self.drain_timeout = float(drain_timeout)
        #: 宿主把这个 registry 的分发器挂在哪个路径下（gateway 是 ``/f``）。
        #: 前端拿它拼"对外的页面地址"（挂载前缀本身不含这一段）。
        self.public_root = ""
        self._lock = threading.Lock()
        self._mounts: dict[str, HttpMount] = {}
        self._snapshot: Mapping[str, HttpMount] = MappingProxyType({})
        self._routes: tuple[HttpMount, ...] = ()
        # 已经开始启动 lifespan、但尚未提交进表的保留前缀。
        self._reserved: dict[str, str] = {}

    def url_path(self, prefix: str) -> str:
        """挂载前缀 → 对外可见的 URL 路径（含 ``public_root``）。"""
        root = (self.public_root or "").rstrip("/")
        return f"{root}{prefix}" if root else prefix

    # -- 读 -------------------------------------------------------------

    def snapshot(self) -> Mapping[str, HttpMount]:
        """当前表项的只读快照（含尚未排空完的 retired 项）。"""
        return self._snapshot

    def lookup(self, path: str) -> HttpMount | None:
        """最长前缀、段边界匹配；跳过 retired 项。"""
        for mount in self._routes:
            if mount.retired:
                continue
            if _matches(path, mount.prefix):
                return mount
        return None

    # -- 写 -------------------------------------------------------------

    async def mount_app(self, prefix: str, app: ASGIApp, *, owner: str) -> HttpMount:
        """挂载一个 ASGI 应用，等它的 lifespan startup 完成才算 ready。"""
        return await self._run_here(lambda: self._mount_app(prefix, app, owner))

    async def mount_router(self, prefix: str, router: Any, *, owner: str) -> HttpMount:
        """把一个 ``APIRouter`` 包成独立 FastAPI 子应用后挂载。"""
        from fastapi import FastAPI  # 惰性：frontend-base 不依赖 fastapi

        sub = FastAPI()
        sub.include_router(router)
        return await self.mount_app(prefix, sub, owner=owner)

    async def unmount(self, mount: HttpMount) -> None:
        """标记 retired → 等在途归零 → 退出 lifespan（一次）→ 从表里删除。"""
        await self._run_here(lambda: self._unmount(mount))

    async def unmount_owner(self, owner: str) -> None:
        """关掉某个 owner 的全部挂载。"""
        await self._run_here(lambda: self._unmount_owner(owner))

    async def close_all(self) -> None:
        """关掉全部挂载（含已经 retired、正在排空的项）。"""
        await self._run_here(self._close_all)

    # -- 跨循环调度 -----------------------------------------------------

    async def _run_here(self, factory: Callable[[], Awaitable[Any]]) -> Any:
        loop = _bound_loop()
        if loop is None:
            raise RuntimeError(_NEED_LOOP_MESSAGE)
        running: asyncio.AbstractEventLoop | None
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 由 async 调用保证存在
            running = None
        if running is loop:
            return await factory()
        future = asyncio.run_coroutine_threadsafe(factory(), loop)
        return await asyncio.wrap_future(future)

    async def _mount_app(self, prefix: str, app: ASGIApp, owner: str) -> HttpMount:
        _validate_prefix(prefix)
        owner = str(owner)
        mount = HttpMount(prefix=prefix, app=app, owner=owner)

        with self._lock:
            existing = self._mounts.get(prefix)
            if existing is not None:
                raise ValueError(
                    f"HTTP 前缀 {prefix!r} 已被 owner={existing.owner!r} 占用"
                )
            reserved = self._reserved.get(prefix)
            if reserved is not None:
                raise ValueError(f"HTTP 前缀 {prefix!r} 已被 owner={reserved!r} 占用")
            self._reserved[prefix] = owner

        try:
            await self._start_lifespan(mount)
        except BaseException:
            with self._lock:
                self._reserved.pop(prefix, None)
            raise

        with self._lock:
            self._reserved.pop(prefix, None)
            competing = self._mounts.get(prefix)
            if competing is not None:
                raise ValueError(
                    f"HTTP 前缀 {prefix!r} 已被 owner={competing.owner!r} 占用"
                )
            mounts = dict(self._mounts)
            mounts[prefix] = mount
            self._publish(mounts)
        return mount

    def _publish(self, mounts: dict[str, HttpMount]) -> None:
        """调用方持锁；原子替换不可变快照。"""
        self._mounts = mounts
        self._snapshot = MappingProxyType(dict(mounts))
        self._routes = tuple(
            sorted(mounts.values(), key=lambda item: len(item.prefix), reverse=True)
        )

    async def _start_lifespan(self, mount: HttpMount) -> None:
        router = getattr(mount.app, "router", None)
        factory = getattr(router, "lifespan_context", None)
        if factory is None:
            return
        cm = factory(mount.app)
        state = await cm.__aenter__()
        mount._lifespan_cm = cm
        if isinstance(state, Mapping) and state:
            mount._lifespan_state = dict(state)

    async def _close_lifespan(self, mount: HttpMount) -> None:
        cm = mount._lifespan_cm
        if cm is None:
            return
        mount._lifespan_cm = None
        mount._lifespan_state = None
        try:
            await cm.__aexit__(None, None, None)
        except Exception:  # noqa: BLE001 - 停机阶段不把事件循环带崩
            _LOG.warning("子应用 lifespan shutdown 失败: %s", mount.prefix, exc_info=True)

    async def _unmount(self, mount: HttpMount) -> None:
        with self._lock:
            if self._mounts.get(mount.prefix) is not mount or mount._closing:
                return
            mount._closing = True
            mount.retired = True

        drained = await self._wait_drained(mount)
        if not drained:
            _LOG.warning(
                "等待挂载 %s 的在途请求超时（%.1fs，仍剩 %d 个），继续关闭",
                mount.prefix,
                self.drain_timeout,
                mount.inflight,
            )
        await self._close_lifespan(mount)

        with self._lock:
            if self._mounts.get(mount.prefix) is mount:
                mounts = dict(self._mounts)
                del mounts[mount.prefix]
                self._publish(mounts)

    async def _wait_drained(self, mount: HttpMount) -> bool:
        if mount.inflight <= 0:
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.drain_timeout
        while mount.inflight > 0:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_DRAIN_POLL_INTERVAL)
        return True

    async def _unmount_owner(self, owner: str) -> None:
        mounts = [item for item in self.snapshot().values() if item.owner == owner]
        for mount in mounts:
            await self._unmount(mount)

    async def _close_all(self) -> None:
        for mount in list(self.snapshot().values()):
            await self._unmount(mount)


# ---------------------------------------------------------------------------
# 分发器
# ---------------------------------------------------------------------------

_NOT_FOUND_BODY = b'{"detail": "not found"}'


class DynamicDispatcher:
    """常驻 ASGI 分发器：按 path 查表，改写 path/root_path 后转给子应用。"""

    __slots__ = ("_registry",)

    def __init__(self, registry: HttpMountRegistry) -> None:
        self._registry = registry

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self._not_found(scope, receive, send)
            return

        path = _route_path(scope)
        mount = self._registry.lookup(path)
        if mount is None or not await mount.enter():
            await self._not_found(scope, receive, send)
            return

        if scope.get("type") == "http" and path == mount.prefix:
            # 与 Starlette ``Mount`` 一致：`/f/avatar/alice` → `/f/avatar/alice/`。
            # 少了这个斜杠，页面里的相对资源（`./assets/*`）会解析到上一层前缀。
            root = scope.get("root_path") or ""
            await self._redirect(f"{root}{mount.prefix}/", scope, send)
            await mount.exit()
            return

        try:
            child = dict(scope)
            prefix = mount.prefix
            remainder = path[len(prefix) :] if path != prefix else "/"
            child["path"] = remainder or "/"
            child["root_path"] = (scope.get("root_path") or "") + prefix
            if mount._lifespan_state and isinstance(child.get("state"), dict):
                child["state"] = {**child["state"], **mount._lifespan_state}
            elif mount._lifespan_state:
                child["state"] = dict(mount._lifespan_state)
            await mount.app(child, receive, send)
        finally:
            await mount.exit()

    async def _redirect(self, location: str, scope: dict, send: Callable) -> None:
        """307 到挂载根（保留原查询串，例如 `?token=`）。"""
        query = scope.get("query_string") or b""
        target = location
        if query:
            target = f"{location}?{query.decode('latin-1')}"
        body = target.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 307,
                "headers": [
                    (b"location", target.encode("latin-1")),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"content-type", b"text/plain; charset=utf-8"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _not_found(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1000})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(_NOT_FOUND_BODY)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _NOT_FOUND_BODY})


# ---------------------------------------------------------------------------
# 进程单例与循环绑定
# ---------------------------------------------------------------------------

_registry: HttpMountRegistry | None = None
_registry_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def _bound_loop() -> asyncio.AbstractEventLoop | None:
    return _loop


def get_registry() -> HttpMountRegistry:
    """进程单例（幂等创建）。"""
    global _registry
    if _registry is not None:
        return _registry
    with _registry_lock:
        if _registry is None:
            _registry = HttpMountRegistry()
        return _registry


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    """登记 gateway/uvicorn 的事件循环；从其它线程挂载时投递到这里。"""
    global _loop
    _loop = loop


def reset_registry() -> None:
    """清空进程单例与循环绑定（只给测试用）。"""
    global _registry, _loop
    with _registry_lock:
        _registry = None
        _loop = None


__all__ = [
    "ASGIApp",
    "DEFAULT_DRAIN_TIMEOUT",
    "DynamicDispatcher",
    "HttpMount",
    "HttpMountRegistry",
    "bind_loop",
    "get_registry",
    "reset_registry",
]
