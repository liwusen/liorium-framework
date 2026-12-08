from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from liorium.core.types import Event
from liorium.frontend import (
    FrontendSpec,
    list_index_links,
    register_frontend,
    reset_index_links,
    unregister_frontend,
)
from liorium.frontend.http import bind_loop, get_registry, reset_registry
from liorium.monitor.app import COOKIE_NAME, _safe_relative, build_router
from liorium.monitor import frontend as monitor_frontend
from liorium.monitor.frontend import MonitorFrontend

TOKEN = "s3cret"


class FakeHandle:
    def __init__(self, *, realm_state: str = "running") -> None:
        self.conversation = "alice"
        self.status_snapshot: dict[str, Any] = {
            "agent_id": "alice",
            "realms": [{"id": "monitor", "state": realm_state}],
        }
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.events_queue: asyncio.Queue[Any] = asyncio.Queue()

    def status(self) -> dict[str, Any]:
        return dict(self.status_snapshot)

    async def send_to_realm(
        self, realm_id: str, name: str, data: Mapping[str, Any] | None = None
    ) -> Any:
        payload = dict(data or {})
        self.calls.append((realm_id, name, payload))
        if name == "harness.usage":
            raise RuntimeError("boom")
        return {"action": name, "params": payload}

    async def events(self):
        while True:
            item = await self.events_queue.get()
            if item is None:
                return
            yield item


def make_frontend(
    tmp_path: Path, *, handle: FakeHandle | None = None, **config: Any
) -> MonitorFrontend:
    config.setdefault("token", TOKEN)
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>monitor</title>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    spec = FrontendSpec(id="monitor", conversation="alice", config=config)
    frontend = MonitorFrontend(spec)
    frontend._web_dir = dist
    frontend._handle = handle if handle is not None else FakeHandle()
    return frontend


def client_for(frontend: MonitorFrontend) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(frontend))
    return TestClient(app)


def test_missing_and_wrong_token_is_401(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with client_for(frontend) as client:
        missing = client.get("/api/health")
        wrong = client.get("/api/health", params={"token": "nope"})
        bearer = client.get("/api/health", headers={"authorization": f"Bearer {TOKEN}"})
        cookie = client.get("/api/health", cookies={COOKIE_NAME: TOKEN})
        query = client.get("/api/health", params={"token": TOKEN})
    assert missing.status_code == wrong.status_code == 401
    assert bearer.status_code == cookie.status_code == query.status_code == 200
    assert query.json()["realm_id"] == "monitor"


def test_origin_matrix(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with client_for(frontend) as client:
        cross = client.get(
            "/api/health", params={"token": TOKEN}, headers={"origin": "http://evil.example"}
        )
        same = client.get(
            "/api/health", params={"token": TOKEN}, headers={"origin": "http://testserver"}
        )
        none = client.get("/api/health", params={"token": TOKEN})
    assert cross.status_code == 403
    assert same.status_code == none.status_code == 200


def test_origin_allowlist(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, allowed_origins=["http://Allowed.Example/"])
    with client_for(frontend) as client:
        allowed = client.get(
            "/api/health",
            params={"token": TOKEN},
            headers={"origin": "http://allowed.example"},
        )
        rejected = client.get(
            "/api/health",
            params={"token": TOKEN},
            headers={"origin": "http://testserver"},
        )
    assert allowed.status_code == 200
    assert rejected.status_code == 403


def test_index_sets_scoped_cookie_and_assets_work(tmp_path: Path) -> None:
    reset_registry()
    try:
        get_registry().public_root = "/f"
        frontend = make_frontend(tmp_path)
        with client_for(frontend) as client:
            page = client.get("/", params={"token": TOKEN})
            asset = client.get("/assets/app.js")
            missing = client.get("/assets/nope.js")
    finally:
        reset_registry()
    assert page.status_code == 200
    assert "monitor" in page.text
    cookie = page.headers["set-cookie"]
    assert f"{COOKIE_NAME}={TOKEN}" in cookie
    assert "Path=/f/monitor/alice" in cookie
    assert asset.status_code == 200
    assert asset.text == "console.log(1)"
    assert missing.status_code == 404


def test_packaged_web_dir_serves_built_page(tmp_path: Path) -> None:
    packaged = Path(monitor_frontend.__file__).with_name("web")
    if not (packaged / "index.html").is_file():
        pytest.skip("包内 web/ 未构建（CI 的 web job 会把 web/dist 拷进来）")
    frontend = make_frontend(tmp_path)
    frontend._web_dir = packaged
    assets = sorted((packaged / "assets").glob("*"))
    assert assets
    with client_for(frontend) as client:
        page = client.get("/", params={"token": TOKEN})
        asset = client.get(f"/assets/{assets[0].name}")
    assert page.status_code == 200
    assert '<div id="app">' in page.text
    assert asset.status_code == 200
    assert len(asset.content) == assets[0].stat().st_size


def test_safe_relative_rejects_traversal(tmp_path: Path) -> None:
    base = tmp_path / "assets"
    base.mkdir()
    assert _safe_relative(base, "a/b.js") is not None
    assert _safe_relative(base, "../secret") is None
    assert _safe_relative(base, "/etc/passwd") is None
    assert _safe_relative(base, "a\x00b") is None


def test_frontend_catalog_rpc_redacts_config(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    register_frontend(
        conversation="alice",
        frontend_id="monitor",
        instance=None,
        config={"token": "very-secret", "http_prefix": "/monitor/alice"},
        state="running",
        source="tests.monitor",
    )
    try:
        with client_for(frontend) as client:
            listing = client.post(
                "/api/rpc",
                json={"action": "harness.frontends"},
                headers={"authorization": f"Bearer {TOKEN}"},
            ).json()
            detail = client.post(
                "/api/rpc",
                json={"action": "harness.frontend", "params": {"id": "monitor"}},
                headers={"authorization": f"Bearer {TOKEN}"},
            ).json()
            missing = client.post(
                "/api/rpc",
                json={"action": "harness.frontend", "params": {"id": "nope"}},
                headers={"authorization": f"Bearer {TOKEN}"},
            ).json()
    finally:
        unregister_frontend("alice", "monitor")
    assert listing["ok"] is True
    assert listing["result"]["frontends"][0]["id"] == "monitor"
    assert listing["result"]["frontends"][0]["config"]["token"] == "***"
    assert detail["ok"] is True
    assert detail["result"]["frontend"]["state"] == "running"
    assert missing["ok"] is False
    assert "不存在" in missing["error"]["message"]


def test_rpc_maps_to_realm_and_rejects_bad_requests(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    handle = frontend.handle
    with client_for(frontend) as client:
        ok = client.post(
            "/api/rpc",
            params={"token": TOKEN},
            json={"action": "vfs.list", "params": {"path": "/"}},
        )
        unknown = client.post(
            "/api/rpc",
            params={"token": TOKEN},
            json={"action": "nope", "params": {}},
        )
        bad_params = client.post(
            "/api/rpc",
            params={"token": TOKEN},
            json={"action": "vfs.list", "params": []},
        )
        failure = client.post(
            "/api/rpc",
            params={"token": TOKEN},
            json={"action": "harness.usage", "params": {}},
        )
    assert ok.status_code == 200
    assert ok.json() == {
        "ok": True,
        "result": {"action": "vfs.list", "params": {"path": "/"}},
    }
    assert handle.calls[0] == ("monitor", "vfs.list", {"path": "/"})
    assert unknown.status_code == 400
    assert bad_params.status_code == 400
    assert failure.status_code == 200
    assert failure.json()["ok"] is False
    assert failure.json()["error"]["type"] == "RuntimeError"


def test_rpc_body_limit(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, max_body_bytes=16)
    with client_for(frontend) as client:
        response = client.post(
            "/api/rpc",
            params={"token": TOKEN},
            content=b'{"action":"harness.info","params":{}}',
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413


def test_buffer_and_client_queue_are_bounded(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, event_buffer=2, client_queue=2)
    frontend._append(Event("start", {"turn_id": "t1"}))
    frontend._append(Event("delta", {"content": "a"}))
    frontend._append(Event("delta", {"content": "b"}))
    assert [frame["seq"] for frame in frontend.snapshot()] == [2, 3]
    client = frontend.add_client()
    frontend.broadcast({"type": "event", "seq": 4, "event": {"type": "done"}})
    frontend.broadcast({"type": "event", "seq": 5, "event": {"type": "done"}})
    frontend.broadcast({"type": "event", "seq": 6, "event": {"type": "done"}})
    assert client.queue.qsize() == 2
    first = client.queue.get_nowait()
    second = client.queue.get_nowait()
    assert first["seq"] == 5
    assert second["seq"] == 6


def test_ws_unauthorized_sends_notice_then_closes(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with client_for(frontend) as client:
        with client.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "notice"
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
        assert exc.value.code == 1008


def test_ws_hello_contains_buffer(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    frontend._append(Event("start", {"turn_id": "t1"}))
    with client_for(frontend) as client:
        with client.websocket_connect("/ws", params={"token": TOKEN}) as ws:
            hello = ws.receive_json()
    assert hello["type"] == "hello"
    assert hello["conversation"] == "alice"
    assert hello["agent_id"] == "alice"
    assert hello["events"][0]["event"]["turn_id"] == "t1"


@pytest.mark.asyncio
async def test_start_mounts_and_stop_unmounts(tmp_path: Path) -> None:
    reset_registry()
    reset_index_links()
    bind_loop(asyncio.get_running_loop())
    try:
        frontend = make_frontend(tmp_path)
        frontend.config.token = ""
        frontend.token = ""
        await frontend.start(frontend.handle)
        assert frontend.state == "running"
        assert frontend.token
        assert get_registry().lookup("/monitor/alice") is not None
        assert get_registry().lookup("/monitor/alice").owner == "monitor:alice"
        links = list_index_links()
        assert len(links) == 1
        assert links[0].conversation == "alice"
        assert links[0].frontend_id == "monitor"
        assert links[0].title == "Agent Monitor"
        assert "/monitor/alice/" in links[0].url
        assert "token=" in links[0].url

        client = frontend.add_client()

        async def drain() -> None:
            frame = await client.queue.get()
            assert frame["type"] == "closed"
            assert client.stop_code == 1001
            frontend.remove_client(client)

        task = asyncio.ensure_future(drain())
        await frontend.stop()
        await task
        assert get_registry().lookup("/monitor/alice") is None
        assert list_index_links() == []
    finally:
        reset_registry()
        reset_index_links()


@pytest.mark.asyncio
async def test_start_fails_when_realm_not_running(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, handle=FakeHandle(realm_state="stopped"))
    with pytest.raises(RuntimeError, match="monitor realm 未运行"):
        await frontend.start(frontend.handle)
    assert frontend.state == "failed"
