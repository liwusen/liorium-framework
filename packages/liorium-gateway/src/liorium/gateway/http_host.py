"""Gateway 的 HTTP 宿主：固定路由 + 常驻分发器 + uvicorn 服务入口。

根应用启动期冻结路由；前端的子应用通过 :mod:`liorium.frontend.http` 的运行期挂载表
进入 ``/f`` 分发器。``workers`` 固定为 1：pool / Agent / registry 都是进程内单例，
多 worker 会重复起一片森林。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI

from liorium.frontend.http import DynamicDispatcher, HttpMountRegistry, bind_loop, get_registry

from .index import build_index_router

_LOG = logging.getLogger("liorium.gateway.http")

HTTP_WORKERS = 1


def _jsonable(value: Any) -> Any:
    """把 pool 的汇报类型转成可 JSON 化的普通对象（不依赖 pydantic）。"""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _mounts_payload(registry: HttpMountRegistry) -> list[dict[str, Any]]:
    items = sorted(registry.snapshot().values(), key=lambda mount: mount.prefix)
    return [
        {"prefix": mount.prefix, "owner": mount.owner, "retired": mount.retired}
        for mount in items
    ]


def build_app(pool: Any, registry: HttpMountRegistry) -> FastAPI:
    """构造根 FastAPI 应用；生命周期里启动/停止 pool 并关闭全部挂载。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bind_loop(asyncio.get_running_loop())
        report = None
        try:
            report = await pool.start()
        except Exception as exc:  # noqa: BLE001 - 启动失败不阻止 HTTP 起来
            _LOG.error("pool 启动失败: %s: %s", type(exc).__name__, exc, exc_info=exc)
        else:
            for key, error in getattr(report, "failed", ()):
                _LOG.error("会话 %s 启动失败: %s", key, error)
            _LOG.info(
                "pool 已启动：%d 个会话（失败 %d 个）",
                len(getattr(report, "started", ())),
                len(getattr(report, "failed", ())),
            )
        app.state.start_report = report
        try:
            yield
        finally:
            try:
                await registry.close_all()
            except Exception:  # noqa: BLE001 - 停机阶段尽力而为
                _LOG.warning("关闭 HTTP 挂载失败", exc_info=True)
            with contextlib.suppress(Exception):
                await pool.stop()

    app = FastAPI(title="liorium gateway", lifespan=lifespan)

    @app.api_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.api_route("/gateway/status", methods=["GET"], include_in_schema=False)
    async def gateway_status() -> Any:
        return _jsonable(pool.status())

    @app.api_route("/gateway/mounts", methods=["GET"], include_in_schema=False)
    async def gateway_mounts() -> list[dict[str, Any]]:
        return _mounts_payload(registry)

    app.include_router(build_index_router(pool))
    app.mount("/f", DynamicDispatcher(registry))
    # 前端拼页面地址时要知道分发器挂在哪一段（`/f`）；否则会漏掉前缀。
    registry.public_root = "/f"
    return app


async def serve(
    pool: Any,
    host: str = "127.0.0.1",
    port: int = 8080,
    *,
    no_http: bool = False,
    stop_event: asyncio.Event | None = None,
    registry: HttpMountRegistry | None = None,
    log_level: str = "info",
) -> Any:
    """启动 pool；有 HTTP 时同时跑 uvicorn，``stop_event`` 置位后优雅退出。

    返回 pool 的 ``StartReport``（非 HTTP 分支也返回）。``workers`` 固定 1。
    """
    stop_event = stop_event or asyncio.Event()

    if no_http:
        report = await pool.start()
        for key, error in getattr(report, "failed", ()):
            _LOG.error("会话 %s 启动失败: %s", key, error)
        try:
            await stop_event.wait()
        finally:
            with contextlib.suppress(Exception):
                await pool.stop()
        return report

    registry = registry if registry is not None else get_registry()
    app = build_app(pool, registry)
    # 前端在 on_start 里拼页面 URL（计划 §6.3）：把本进程真正监听的端口告诉它们。
    if port:
        os.environ["LIORIUM_GATEWAY_PORT"] = str(port)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        lifespan="on",
        workers=HTTP_WORKERS,
        log_level=log_level,
    )
    server = uvicorn.Server(config)

    async def _watch_stop() -> None:
        await stop_event.wait()
        server.should_exit = True

    watcher = asyncio.create_task(_watch_stop())
    try:
        _LOG.info(
            "gateway HTTP 监听 http://%s:%d（workers=%d）",
            host,
            port,
            HTTP_WORKERS,
        )
        await server.serve()
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
    return getattr(app.state, "start_report", None)


__all__ = ["HTTP_WORKERS", "build_app", "serve"]
