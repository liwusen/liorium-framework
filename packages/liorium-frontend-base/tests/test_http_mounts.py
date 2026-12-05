"""HTTP 挂载表与动态分发器：多子应用、HTTP/WS 改写、在途排空、跨线程。"""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient

from liorium.frontend.http import (
    DynamicDispatcher,
    HttpMountRegistry,
    bind_loop,
    get_registry,
    reset_registry,
)


async def _plain_app(scope: dict, receive: Callable, send: Callable) -> None:
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    reset_registry()
    yield
    reset_registry()


@pytest.fixture
def loop_runner() -> Iterator[Callable[[Awaitable[Any]], Any]]:
    """后台事件循环线程：让 TestClient 的 portal 循环与注册表循环彼此独立。"""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run() -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_run, name="http-registry-loop", daemon=True)
    thread.start()
    assert ready.wait(5)
    bind_loop(loop)

    def run(coro: Awaitable[Any], timeout: float = 10.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)

    yield run

    try:
        run(getattr(get_registry(), "close_all")(), timeout=10)
    except Exception:  # noqa: BLE001 - 清理尽力而为
        pass
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    if not loop.is_closed():
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


def _root_app(registry: HttpMountRegistry) -> FastAPI:
    app = FastAPI()
    app.mount("/f", DynamicDispatcher(registry))
    return app


def _models_app(name: str) -> FastAPI:
    app = FastAPI()

    @app.get("/api/models")
    async def models(request: Request) -> dict[str, str]:
        return {
            "app": name,
            "root_path": request.scope["root_path"],
            "path": request.scope["path"],
            "url_path": request.url.path,
        }

    return app


def test_two_apps_do_not_cross_and_unknown_prefix_404(loop_runner) -> None:
    registry = HttpMountRegistry()
    loop_runner(registry.mount_app("/avatar/alice", _models_app("alice"), owner="alice:web"))
    loop_runner(registry.mount_app("/avatar/bob", _models_app("bob"), owner="bob:web"))

    with TestClient(_root_app(registry)) as client:
        alice = client.get("/f/avatar/alice/api/models")
        bob = client.get("/f/avatar/bob/api/models")
        missing = client.get("/f/avatar/carol/api/models")

    assert alice.status_code == 200
    assert alice.json() == {
        "app": "alice",
        "root_path": "/f/avatar/alice",
        "path": "/api/models",
        "url_path": "/api/models",
    }
    assert bob.status_code == 200
    assert bob.json()["app"] == "bob"
    assert bob.json()["root_path"] == "/f/avatar/bob"
    assert missing.status_code == 404
    assert missing.json() == {"detail": "not found"}


def test_mount_root_without_trailing_slash_redirects(loop_runner) -> None:
    """`/f/avatar/alice` → `/f/avatar/alice/`（保留查询串）。

    少了这个斜杠，页面里的相对资源会解析到上一层前缀（`./assets/*` 打到 `/f/assets`）。
    """
    registry = HttpMountRegistry()
    app = FastAPI()

    @app.get("/")
    async def index() -> dict[str, str]:
        return {"page": "alice"}

    @app.get("/api/models")
    async def models() -> dict[str, str]:
        return {"app": "alice"}

    loop_runner(registry.mount_app("/avatar/alice", app, owner="alice:web"))

    with TestClient(_root_app(registry)) as client:
        response = client.get("/f/avatar/alice?token=t0k", follow_redirects=False)
        followed = client.get("/f/avatar/alice?token=t0k")
        subpath = client.get("/f/avatar/alice/api/models", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/f/avatar/alice/?token=t0k"
    assert followed.status_code == 200
    assert followed.json() == {"page": "alice"}
    assert subpath.status_code == 200


def test_websocket_echo_through_dispatcher(loop_runner) -> None:
    registry = HttpMountRegistry()
    app = FastAPI()

    @app.websocket("/ws")
    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        text = await websocket.receive_text()
        await websocket.send_text(
            f'{websocket.scope["root_path"]}|{websocket.scope["path"]}|{text}'
        )
        await websocket.close()

    loop_runner(registry.mount_app("/avatar/alice", app, owner="alice:web"))

    with TestClient(_root_app(registry)) as client:
        with client.websocket_connect("/f/avatar/alice/ws") as ws:
            ws.send_text("ping")
            assert ws.receive_text() == "/f/avatar/alice|/ws|ping"


def test_mount_and_unmount_at_runtime_without_restart(loop_runner) -> None:
    registry = HttpMountRegistry()
    a = _models_app("a")
    b = _models_app("b")

    with TestClient(_root_app(registry)) as client:
        assert client.get("/f/one/api/models").status_code == 404

        mount_a = loop_runner(registry.mount_app("/one", a, owner="a"))
        assert client.get("/f/one/api/models").json()["app"] == "a"

        loop_runner(registry.mount_app("/two", b, owner="b"))
        assert client.get("/f/two/api/models").json()["app"] == "b"

        loop_runner(registry.unmount(mount_a))
        assert client.get("/f/one/api/models").status_code == 404
        # 另一条前缀完全无感，说明监听没有重启。
        assert client.get("/f/two/api/models").json()["app"] == "b"


def test_unmount_waits_inflight_and_runs_shutdown_once(loop_runner) -> None:
    registry = HttpMountRegistry(drain_timeout=5.0)
    started = threading.Event()
    shutdowns: list[int] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        shutdowns.append(1)

    app = FastAPI(lifespan=lifespan)

    @app.get("/slow")
    async def slow() -> dict[str, str]:
        started.set()
        await asyncio.sleep(0.3)
        return {"ok": "yes"}

    mount = loop_runner(registry.mount_app("/slow", app, owner="slow"))

    result: list[Any] = []

    with TestClient(_root_app(registry)) as client:

        def _request() -> None:
            result.append(client.get("/f/slow/slow"))

        worker = threading.Thread(target=_request)
        worker.start()
        assert started.wait(5)

        loop_runner(registry.unmount(mount))
        worker.join(5)

        assert shutdowns == [1]
        assert result and result[0].status_code == 200
        assert result[0].json() == {"ok": "yes"}
        assert client.get("/f/slow/slow").status_code == 404

    # unmount 已经退出过 lifespan；close_all 不应再跑一次。
    loop_runner(registry.close_all())
    assert shutdowns == [1]


async def test_prefix_validation_and_conflict() -> None:
    registry = HttpMountRegistry()
    bind_loop(asyncio.get_running_loop())

    for bad in ("", "avatar/alice", "/avatar/alice/", "/", "/avatar/../alice"):
        with pytest.raises(ValueError):
            await registry.mount_app(bad, _plain_app, owner="bad")

    mount = await registry.mount_app("/same", _plain_app, owner="first:web")
    with pytest.raises(ValueError, match="first:web"):
        await registry.mount_app("/same", _plain_app, owner="second:web")

    assert registry.lookup("/same/x") is mount
    assert registry.lookup("/sameish") is None
    await registry.unmount(mount)
    assert registry.lookup("/same") is None


async def test_cross_thread_mount_after_bind() -> None:
    registry = HttpMountRegistry()
    loop = asyncio.get_running_loop()
    bind_loop(loop)

    def _worker() -> Any:
        future = asyncio.run_coroutine_threadsafe(
            registry.mount_app("/thread", _plain_app, owner="thread:web"), loop
        )
        return future.result(5)

    mount = await asyncio.to_thread(_worker)
    assert mount.prefix == "/thread"
    assert registry.lookup("/thread/x") is mount
    await registry.unmount(mount)


async def test_mount_without_bind_loop_raises() -> None:
    registry = HttpMountRegistry()
    with pytest.raises(RuntimeError, match="bind_loop"):
        await registry.mount_app("/nobind", _plain_app, owner="x")


async def test_registry_singleton_is_idempotent() -> None:
    assert get_registry() is get_registry()
    reset_registry()
    assert get_registry() is not None

