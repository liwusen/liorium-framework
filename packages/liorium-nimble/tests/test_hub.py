from __future__ import annotations

import aiohttp
import pytest

from liorium.nimble import NimbleFrontendConfig, NimbleHub


@pytest.fixture
async def hub():
    instance = NimbleHub()
    instance.configure(NimbleFrontendConfig(tunnel=False))
    received: list[tuple[str, object, bool]] = []

    async def handler(window_id: str, payload: object, wake: bool) -> bool:
        received.append((window_id, payload, wake))
        return True

    instance.register_frontend(("agent", "inbox"), handler)
    instance.received = received  # type: ignore[attr-defined]
    yield instance
    await instance.stop()


async def _window(hub: NimbleHub):
    return await hub.create_window(
        title="测试窗口",
        html="<div id='hello'>hi</div>",
        owner=("agent", "inbox"),
        recall_text="测试",
        lifespan=60,
    )


async def test_page_and_unknown_token(hub):
    window = await _window(hub)
    async with aiohttp.ClientSession() as session:
        async with session.get(hub.window_link(window)) as response:
            assert response.status == 200
            text = await response.text()
            assert "测试窗口" in text
            assert f"/n/{window.token}/client.js" in text
            assert "<div id='hello'>hi</div>" in text
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers["Referrer-Policy"] == "no-referrer"
        async with session.get(hub.local_base + "/n/not-a-token") as response:
            assert response.status == 404
        async with session.get(hub.local_base + "/n/" + window.token + "/client.js") as response:
            assert response.status == 200
            assert "window.nimble" in await response.text()


async def test_http_message_and_debounce(hub):
    window = await _window(hub)
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{hub.local_base}/n/{window.token}/api/message",
            json={"payload": {"a": 1}, "wake": True},
        ) as response:
            assert response.status == 200
            assert (await response.json())["ok"] is True
        async with session.post(
            f"{hub.local_base}/n/{window.token}/api/message",
            json={"payload": {"a": 2}, "wake": True},
        ) as response:
            assert response.status == 200
    assert hub.received[0][1] == {"a": 1}
    assert hub.received[0][2] is True
    assert hub.received[1][1] == {"a": 2}
    assert hub.received[1][2] is False  # 500ms 内合并唤醒


async def test_websocket_replay_and_ack(hub):
    window = await _window(hub)
    await hub.publish(window.window_id, {"type": "move", "pos": [0, 0]})
    url = f"{hub.local_base.replace('http://', 'ws://')}/n/{window.token}/ws"
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(url, params={"after": 0}) as ws:
            replay = await ws.receive_json()
            assert replay["type"] == "message"
            assert replay["seq"] == 1
            assert replay["payload"] == {"type": "move", "pos": [0, 0]}
            await ws.send_json(
                {"type": "message", "request_id": "r1", "payload": {"x": 1}, "wake": True}
            )
            ack = await ws.receive_json()
            assert ack == {"type": "ack", "request_id": "r1", "ok": True}
            await hub.publish(window.window_id, {"type": "move", "pos": [1, 1]})
            live = await ws.receive_json()
            assert live["seq"] == 2
            assert live["payload"]["pos"] == [1, 1]
    assert hub.received[-1][1] == {"x": 1}


async def test_close_route_routes_through_handler(hub):
    window = await _window(hub)
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{hub.local_base}/n/{window.token}/api/close",
            json={"reason": "closed_by_user"},
        ) as response:
            assert response.status == 200
            assert (await response.json())["closed"] is True
    assert hub.received[-1][1] == {
        "type": "window-closed",
        "reason": "closed_by_user",
        "by_agent": False,
    }
    assert hub.get(window.window_id) is None
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{hub.local_base}/n/{window.token}") as response:
            assert response.status == 404


async def test_no_frontend_returns_503():
    hub = NimbleHub()
    hub.configure(NimbleFrontendConfig(tunnel=False))
    window = await hub.create_window(
        title="x", html="<div>x</div>", owner=("nobody", ""), recall_text="", lifespan=60
    )
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{hub.local_base}/n/{window.token}/api/message",
            json={"payload": {}, "wake": True},
        ) as response:
            assert response.status == 503
            assert "frontend" in (await response.json())["error"]
    await hub.stop()
