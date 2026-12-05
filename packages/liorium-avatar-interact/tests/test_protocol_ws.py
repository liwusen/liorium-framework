"""WS 协议 v1：hello 握手、帧分发、事件/realm 转发、多客户端与消息上限。

事件泵与 realm 泵用**假的异步生成器**喂数据：测试把 ``Event`` / ``Outbound`` 投进
``FakeHandle`` 的队列，客户端就应该收到对应帧。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from liorium.avatar_interact.app import build_router
from liorium.core.types import Event
from liorium.frontend import Outbound

from avatar_testkit import DEFAULT_TOKEN, FakeHandle, make_frontend

TOKEN = DEFAULT_TOKEN


def _app(frontend: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(build_router(frontend))
    return app


def _app_with_pumps(frontend: Any, handle: FakeHandle) -> tuple[FastAPI, dict[str, Any]]:
    """在 lifespan 里启动两条泵（模拟 ``on_start`` 的常驻任务）。"""
    holder: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        holder["loop"] = asyncio.get_running_loop()
        tasks = [
            asyncio.create_task(frontend._pump_events(handle)),
            asyncio.create_task(frontend._pump_realm(handle)),
        ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan)
    app.include_router(build_router(frontend))
    return app, holder


def _push(holder: dict[str, Any], queue: asyncio.Queue[Any], item: Any) -> None:
    """从测试线程往 portal 循环里的队列投一条（线程安全）。"""
    holder["loop"].call_soon_threadsafe(queue.put_nowait, item)


def _hello(ws: Any) -> None:
    ws.send_json({"type": "hello", "version": 1, "client": "web"})


def _outbound(name: str, data: dict[str, Any]) -> Outbound:
    return Outbound(
        conversation="alice",
        id=f"realm:avatar:{name}",
        source="realm",
        kind="realm",
        data=data,
        realm="avatar",
        name=name,
    )


# ---------------------------------------------------------------------------
# 连接即发的 state
# ---------------------------------------------------------------------------


def test_state_frame_on_connect(tmp_path: Path) -> None:
    handle = FakeHandle("alice", status={"agent_id": "fake", "running": True})
    frontend = make_frontend(
        tmp_path,
        handle=handle,
        tts_provider="edge",
        asr_provider="whisper",
        vad={"enabled": True},
        default_model="alice/alice.model3.json",
    )
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            state = ws.receive_json()
    assert state["type"] == "state"
    assert state["agent"] == {"agent_id": "fake", "running": True}
    assert state["models"] == []
    assert state["avatar"] == {
        "conversation": "alice",
        "tts": True,
        "asr": True,
        "vad": True,
        "cubism_core_url": "",
        "ptt_mode": False,
        "background": "",
        "attachments_max_files": 10,
        "attachments_max_bytes": 25 * 1024 * 1024,
    }


def test_state_frame_cubism_core_url(tmp_path: Path) -> None:
    core = tmp_path / "core.js"
    core.write_text("//", encoding="utf-8")
    frontend = make_frontend(tmp_path, cubism_core_path=str(core))
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            state = ws.receive_json()
    assert state["avatar"]["cubism_core_url"] == "/api/cubism-core"


def test_cubism_core_url_includes_mount_root_path(tmp_path: Path) -> None:
    core = tmp_path / "core.js"
    core.write_text("//", encoding="utf-8")
    frontend = make_frontend(tmp_path, cubism_core_path=str(core))
    sub = FastAPI()
    sub.include_router(build_router(frontend))
    root = FastAPI()
    root.mount("/f/avatar/alice", sub)
    with TestClient(root) as client:
        with client.websocket_connect(f"/f/avatar/alice/ws?token={TOKEN}") as ws:
            state = ws.receive_json()
    assert state["avatar"]["cubism_core_url"] == "/f/avatar/alice/api/cubism-core"


# ---------------------------------------------------------------------------
# hello 握手
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "interrupt"},
        {"type": "hello", "version": 2, "client": "web"},
        {"type": "hello", "version": 1},
    ],
)
def test_bad_hello_closes_1002(tmp_path: Path, frame: dict[str, Any]) -> None:
    frontend = make_frontend(tmp_path)
    with TestClient(_app(frontend)) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
                ws.receive_json()  # state
                ws.send_json(frame)
                ws.receive_json()
    assert excinfo.value.code == 1002


def test_malformed_json_before_hello_closes_1002(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with TestClient(_app(frontend)) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
                ws.receive_json()
                ws.send_text("{not json")
                ws.receive_json()
    assert excinfo.value.code == 1002


def test_binary_frame_before_hello_closes_1002(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with TestClient(_app(frontend)) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
                ws.receive_json()
                ws.send_bytes(b"hello")
                ws.receive_json()
    assert excinfo.value.code == 1002


def test_ws_requires_token_and_notifies(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect("/ws") as ws:
            assert ws.receive_json() == {"type": "notice", "text": "unauthorized"}
            with pytest.raises(WebSocketDisconnect) as excinfo:
                ws.receive_json()
    assert excinfo.value.code == 1008


# ---------------------------------------------------------------------------
# 消息分发
# ---------------------------------------------------------------------------


def test_user_message_delivers_inbound(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)
            ws.send_json({"type": "user_message", "id": "m1", "text": "你好"})
            inbound = handle.delivered.get(timeout=2)
    assert inbound.conversation == "alice"
    assert inbound.message_id == "m1"
    assert inbound.sender == "web"
    assert inbound.text == "你好"


def test_empty_user_message_is_notice(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)
            ws.send_json({"type": "user_message", "id": "m1", "text": "   "})
            frame = ws.receive_json()
    assert frame["type"] == "notice"
    assert handle.delivered.empty()


def test_interrupt_and_reset_dialog(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)
            ws.send_json({"type": "interrupt"})
            assert handle.interrupts.get(timeout=2) == "user"
            ws.send_json({"type": "reset_dialog"})
            assert handle.resets.get(timeout=2) is True


def test_avatar_capabilities_and_interaction(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)
            ws.send_json(
                {"type": "avatar.capabilities", "capabilities": {"motions": ["Idle"]}}
            )
            capabilities = handle.realm_calls.get(timeout=2)
            ws.send_json(
                {"type": "avatar.interaction", "interaction": {"kind": "tap"}}
            )
            interaction = handle.realm_calls.get(timeout=2)
    assert capabilities == (
        "avatar",
        "avatar.report_capabilities",
        {"capabilities": {"motions": ["Idle"]}},
    )
    assert interaction == (
        "avatar",
        "avatar.interaction",
        {"interaction": {"kind": "tap"}},
    )


def test_command_result_and_unknown_type(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with TestClient(_app(frontend)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)
            ws.send_json(
                {"type": "avatar.command_result", "id": "c1", "ok": True, "detail": ""}
            )
            # 连接仍活着：未知类型回 notice，而不是关闭。
            ws.send_json({"type": "nope"})
            frame = ws.receive_json()
    assert frame == {"type": "notice", "text": "未知消息类型: 'nope'"}


# ---------------------------------------------------------------------------
# 消息上限
# ---------------------------------------------------------------------------


def test_oversized_frame_closes_1009(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, max_message_bytes=200)
    with TestClient(_app(frontend)) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
                ws.receive_json()
                _hello(ws)
                ws.send_json({"type": "user_message", "id": "m1", "text": "x" * 500})
                ws.receive_json()
    assert excinfo.value.code == 1009


def test_oversized_frame_before_hello_still_1009(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, max_message_bytes=32)
    with TestClient(_app(frontend)) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
                ws.receive_json()
                ws.send_text(json.dumps({"type": "hello", "pad": "x" * 100}))
                ws.receive_json()
    assert excinfo.value.code == 1009


# ---------------------------------------------------------------------------
# 泵：事件 / realm
# ---------------------------------------------------------------------------


def test_turn_events_forwarded_to_socket(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    app, holder = _app_with_pumps(frontend, handle)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)
            _push(holder, handle.events_queue, Event("delta", {"content": "你好"}))
            frame = ws.receive_json()
    assert frame == {"type": "turn", "event": {"type": "delta", "content": "你好"}}


def test_realm_frames_forwarded_to_socket(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    app, holder = _app_with_pumps(frontend, handle)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            _hello(ws)

            _push(
                holder,
                handle.outbound_queue,
                _outbound(
                    "avatar.command",
                    {"command": "AVATAR_EMOTION", "payload": {"name": "happy"}},
                ),
            )
            command = ws.receive_json()

            _push(holder, handle.outbound_queue, _outbound("avatar.request_capabilities", {}))
            request = ws.receive_json()

            _push(
                holder,
                handle.outbound_queue,
                _outbound(
                    "avatar.state",
                    {"capabilities": {"motions": ["Idle"]}, "interactions": []},
                ),
            )
            state = ws.receive_json()

            _push(holder, handle.outbound_queue, _outbound("avatar.unknown", {"text": "嗨"}))
            notice = ws.receive_json()

    assert command == {
        "type": "avatar.command",
        "command": "AVATAR_EMOTION",
        "payload": {"name": "happy"},
    }
    assert request == {"type": "avatar.request_capabilities"}
    assert state == {
        "type": "avatar.state",
        "capabilities": {"motions": ["Idle"]},
        "interactions": [],
    }
    assert notice == {"type": "notice", "text": "嗨"}
    # 泵按契约只订阅 realm/avatar。
    assert handle.outbound_kwargs == {
        "sources": ("realm",),
        "kinds": ("realm",),
        "realms": ("avatar",),
    }


def test_multiple_clients_share_broadcast_and_survive_disconnect(tmp_path: Path) -> None:
    handle = FakeHandle("alice")
    frontend = make_frontend(tmp_path, handle=handle)
    app, holder = _app_with_pumps(frontend, handle)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as second:
            second.receive_json()
            with client.websocket_connect(f"/ws?token={TOKEN}") as first:
                first.receive_json()
                _hello(first)
                _hello(second)
                _push(holder, handle.events_queue, Event("done", {"turn_id": "t1"}))
                assert first.receive_json()["event"]["type"] == "done"
                assert second.receive_json()["event"]["type"] == "done"
            # 第一个连接已关闭；第二个仍在同一会话里收广播。
            _push(holder, handle.events_queue, Event("done", {"turn_id": "t2"}))
            assert second.receive_json()["event"]["turn_id"] == "t2"
