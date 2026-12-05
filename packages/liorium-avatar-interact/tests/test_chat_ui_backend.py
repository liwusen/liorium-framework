"""计划 §4/§9.1：quick / commands / usage / 附件 / PTT / WS command。

全部走 ``build_router`` 的真实路由 + 假句柄；需要页面回执的路径用后台线程
在 WS 上回 ``avatar.command_result``。
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from liorium.avatar_interact import app as app_module
from liorium.avatar_interact.app import build_router
from liorium.avatar_interact.attachments import cleanup, list_stored

from avatar_testkit import DEFAULT_TOKEN, FakeHandle, make_frontend

TOKEN = DEFAULT_TOKEN


def _client(frontend: Any) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(frontend))
    return TestClient(app)


def _hello(ws: Any) -> dict[str, Any]:
    ws.send_json({"type": "hello", "version": 1, "client": "test"})
    return ws.receive_json()


def _models(tmp_path: Path, *names: str) -> Path:
    root = tmp_path / "models"
    for name in names:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}", encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def _tmp_attachments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIORIUM_AVATAR_TMP", str(tmp_path / "tmp"))


# ---------------------------------------------------------------------------
# quick
# ---------------------------------------------------------------------------


def test_quick_without_client_is_409(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/api/quick/stop", params={"token": TOKEN})
    assert response.status_code == 409
    assert response.json() == {"ok": False, "reason": "no_client"}


def test_quick_unknown_action_is_404(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/api/quick/nope", params={"token": TOKEN})
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["reason"] == "unknown_action"
    assert "stop" in detail["actions"]


def test_quick_requires_token(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/api/quick/stop")
    assert response.status_code == 401


def test_quick_ptt_requires_ptt_mode(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/api/quick/ptt.down", params={"token": TOKEN})
    assert response.status_code == 409
    assert response.json() == {"ok": False, "reason": "ptt_disabled"}


def test_quick_ack_roundtrip(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            state = _hello(ws)
            assert state["type"] == "state"
            assert state["avatar"]["ptt_mode"] is False
            result: dict[str, Any] = {}

            def post() -> None:
                result["response"] = client.post(
                    "/api/quick/asr.toggle",
                    params={"token": TOKEN},
                    json={"mode": "on"},
                )

            worker = threading.Thread(target=post)
            worker.start()
            frame = ws.receive_json()
            assert frame["type"] == "avatar.command"
            assert frame["command"] == "asr.toggle"
            assert frame["payload"] == {"mode": "on"}
            ws.send_json(
                {"type": "avatar.command_result", "id": frame["id"], "ok": True}
            )
            worker.join(timeout=5)
    assert not worker.is_alive()
    response = result["response"]
    assert response.status_code == 200
    assert response.json() == {"ok": True, "action": "asr.toggle", "acked": 1}


def test_quick_timeout_maps_to_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frontend = make_frontend(tmp_path)
    frontend.add_client()

    async def no_ack(*args: Any, **kwargs: Any) -> tuple[int, None]:
        return 1, None

    monkeypatch.setattr(frontend, "request_command", no_ack)
    with _client(frontend) as client:
        response = client.post("/api/quick/stop", params={"token": TOKEN})
    assert response.status_code == 409
    assert response.json() == {"ok": False, "reason": "timeout"}


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def test_commands_empty_query_returns_commands_only(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/api/commands", params={"token": TOKEN})
    assert response.status_code == 200
    items = response.json()["items"]
    assert {item["kind"] for item in items} == {"command"}
    assert {item["usage"] for item in items} >= {"/help", "/clear", "/compact", "/skill:"}


def test_commands_filter_skills_and_models(tmp_path: Path) -> None:
    models = _models(tmp_path, "2D/yumi.model3.json")
    frontend = make_frontend(
        tmp_path,
        models_dir=str(models),
        handle=FakeHandle(skills=("demo",)),
    )
    with _client(frontend) as client:
        skills = client.get(
            "/api/commands", params={"token": TOKEN, "q": "/sk"}
        ).json()["items"]
        model_items = client.get(
            "/api/commands", params={"token": TOKEN, "q": "/model 2D"}
        ).json()["items"]
    assert any(item["name"] == "/skill:demo" for item in skills)
    assert any(item["usage"] == "/skill:" for item in skills)
    assert model_items == [
        {
            "name": "2D/yumi.model3.json",
            "usage": "/model 2D/yumi.model3.json",
            "detail": "模型",
            "insert_text": "/model 2D/yumi.model3.json",
            "kind": "model",
        }
    ]


def test_skill_listing_failure_is_empty_not_500(tmp_path: Path) -> None:
    handle = FakeHandle()
    handle.skill_names = ()  # type: ignore[assignment]

    async def boom(path: str = "/") -> tuple[str, ...]:
        raise RuntimeError("没有 skills realm")

    handle.list_vfs = boom  # type: ignore[method-assign]
    frontend = make_frontend(tmp_path, handle=handle)
    with _client(frontend) as client:
        response = client.get("/api/commands", params={"token": TOKEN, "q": "/sk"})
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# usage
# ---------------------------------------------------------------------------


def test_usage_snapshot(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/api/usage", params={"token": TOKEN})
    assert response.status_code == 200
    payload = response.json()
    assert payload["context_window"] == 128000
    assert payload["context_ratio"] == pytest.approx(1024 / 128000)
    assert payload["totals"] == {"input_tokens": 10, "output_tokens": 20}


def test_usage_stale_hides_ratio(tmp_path: Path) -> None:
    handle = FakeHandle(
        usage={
            "model": "m",
            "context_tokens": 500,
            "context_window": 1000,
            "compact_threshold": 800,
            "context_stale": True,
            "context_reported": False,
        }
    )
    frontend = make_frontend(tmp_path, handle=handle)
    with _client(frontend) as client:
        payload = client.get("/api/usage", params={"token": TOKEN}).json()
    assert payload["context_stale"] is True
    assert payload["context_ratio"] is None


def test_usage_without_handle_is_503(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    frontend._handle = None
    with _client(frontend) as client:
        response = client.get("/api/usage", params={"token": TOKEN})
    assert response.status_code == 503


# ---------------------------------------------------------------------------
# 附件
# ---------------------------------------------------------------------------


def test_attachment_upload_and_deliver(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        upload = client.post(
            "/api/attachments",
            params={"token": TOKEN},
            files={"file": ("../../猫.png", b"png-bytes", "image/png")},
        )
        assert upload.status_code == 200
        item = upload.json()["items"][0]
        assert item["name"] == "猫.png"
        assert item["kind"] == "image"
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json(
                {
                    "type": "user_message",
                    "id": "m1",
                    "text": "看看这张图",
                    "attachment_ids": [item["id"]],
                }
            )
            ws.send_json({"type": "interrupt"})
    inbound = frontend._handle.delivered.get(timeout=2)
    assert inbound.text == "看看这张图"  # 正文不追回附件提示（deliver 自己加）
    assert len(inbound.attachments) == 1
    assert inbound.attachments[0].data == b"png-bytes"
    assert inbound.attachments[0].kind == "image"
    assert list_stored(frontend) == []


def test_attachment_only_message_is_allowed(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        item = client.post(
            "/api/attachments",
            params={"token": TOKEN},
            files={"file": ("note.txt", b"hi", "text/plain")},
        ).json()["items"][0]
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json(
                {
                    "type": "user_message",
                    "id": "m2",
                    "text": "",
                    "attachment_ids": [item["id"]],
                }
            )
            ws.send_json({"type": "interrupt"})
    inbound = frontend._handle.delivered.get(timeout=2)
    assert inbound.text == ""
    assert inbound.attachments[0].kind == "file"


def test_attachment_too_many_is_413(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, attachments_max_files=1)
    with _client(frontend) as client:
        response = client.post(
            "/api/attachments",
            params={"token": TOKEN},
            files=[
                ("file", ("a.txt", b"a", "text/plain")),
                ("file", ("b.txt", b"b", "text/plain")),
            ],
        )
    assert response.status_code == 413


def test_attachment_too_large_is_413(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, attachments_max_bytes=4)
    with _client(frontend) as client:
        response = client.post(
            "/api/attachments",
            params={"token": TOKEN},
            files={"file": ("big.bin", b"12345", "application/octet-stream")},
        )
    assert response.status_code == 413


def test_attachment_ttl_cleanup(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, attachments_ttl_seconds=10)
    with _client(frontend) as client:
        client.post(
            "/api/attachments",
            params={"token": TOKEN},
            files={"file": ("old.txt", b"x", "text/plain")},
        )
    assert len(list_stored(frontend)) == 1
    assert cleanup(frontend, ttl_seconds=10, now=10**12) == 1
    assert list_stored(frontend) == []


def test_missing_attachment_notifies_without_delivering(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json(
                {
                    "type": "user_message",
                    "id": "m3",
                    "text": "带附件",
                    "attachment_ids": ["deadbeef"],
                }
            )
            notice = ws.receive_json()
    assert notice["type"] == "notice"
    assert "过期" in notice["text"]
    with pytest.raises(Exception):
        frontend._handle.delivered.get_nowait()


# ---------------------------------------------------------------------------
# WS command
# ---------------------------------------------------------------------------


def test_ws_command_compact(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json({"type": "command", "id": "c1", "name": "compact", "args": ""})
            result = ws.receive_json()
    assert result == {
        "type": "command_result",
        "id": "c1",
        "ok": True,
        "detail": "压缩完成",
    }
    assert frontend._handle.compactions == 1


def test_ws_command_help_and_status(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json({"type": "command", "id": "h", "name": "/help"})
            help_frame = ws.receive_json()
            ws.send_json({"type": "command", "id": "s", "name": "/status"})
            status_frame = ws.receive_json()
    assert help_frame["ok"] is True
    assert "/api/quick/<action>" in help_frame["detail"]
    assert status_frame["ok"] is True
    assert "工具: read" in status_frame["detail"]


def test_ws_command_unknown(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json({"type": "command", "id": "u", "name": "/nope"})
            result = ws.receive_json()
    assert result["ok"] is False
    assert "未知命令" in result["detail"]


def test_ws_command_skill_delivers_text(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json(
                {"type": "command", "id": "k", "name": "/skill:demo", "args": "现在执行"}
            )
            result = ws.receive_json()
    assert result["ok"] is True
    inbound = frontend._handle.delivered.get(timeout=2)
    assert inbound.text == "/skill:demo 现在执行"


def test_ws_command_quick_waits_for_ack(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            _hello(ws)
            ws.send_json({"type": "command", "id": "q", "name": "/model", "args": "yumi"})
            command = ws.receive_json()
            assert command["type"] == "avatar.command"
            assert command["command"] == "model.set"
            assert command["payload"] == {"name": "yumi"}
            ws.send_json(
                {"type": "avatar.command_result", "id": command["id"], "ok": True}
            )
            result = ws.receive_json()
    assert result["id"] == "q"
    assert result["ok"] is True


def test_ack_for_unknown_id_is_ignored(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    assert frontend.resolve_ack("missing", True) is False


def test_forget_ws_drops_its_pending_mappings(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    ws_a, ws_b = object(), object()
    frontend.ws_acks["a"] = (ws_a, "r1", 0.0)
    frontend.ws_acks["b"] = (ws_b, "r2", 0.0)
    frontend.forget_ws(ws_a)
    assert list(frontend.ws_acks) == ["b"]


async def test_request_command_resolves_first_ack(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    client = frontend.add_client()

    async def respond() -> None:
        frame = await asyncio.wait_for(client.queue.get(), timeout=2)
        assert frame["command"] == "stop"
        frontend.resolve_ack(frame["id"], True, "ok")
        frontend.resolve_ack(frame["id"], False, "late")

    task = asyncio.create_task(respond())
    count, ack = await frontend.request_command("stop", {})
    await task
    assert count == 1
    assert ack == {"ok": True, "detail": "ok"}


def test_state_frame_reports_background_and_limits(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, background="#eef2ff", ptt_mode=True)
    with _client(frontend) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            state = _hello(ws)
    avatar = state["avatar"]
    assert avatar["background"] == "#eef2ff"
    assert avatar["ptt_mode"] is True
    assert avatar["attachments_max_files"] == 10
    assert avatar["attachments_max_bytes"] == 25 * 1024 * 1024


def test_speech_config_voice_override(tmp_path: Path) -> None:
    frontend = make_frontend(
        tmp_path,
        tts_refer_wav="voices/alice.wav",
        tts_prompt_text="你好",
        tts_prompt_language="zh",
    )
    gpt = frontend.resolve_speech_config().tts.gpt_sovits
    assert gpt.refer_wav == "voices/alice.wav"
    assert gpt.prompt_text == "你好"
    assert gpt.prompt_language == "zh"


def test_voice_override_empty_keeps_speech_json(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    gpt = frontend.resolve_speech_config().tts.gpt_sovits
    assert gpt.refer_wav == ""
    assert gpt.prompt_language in ("zh", "")


def test_quick_validation_error_is_400(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    frontend.add_client()
    with _client(frontend) as client:
        response = client.post(
            "/api/quick/model.set", params={"token": TOKEN}, json={}
        )
    assert response.status_code == 400


def test_json_module_reference() -> None:
    # 防止死导入：commands 里对 json 的局部使用不依赖模块级导入。
    assert json.loads("{}") == {}
    assert app_module.QUICK_ACTIONS["facs.set"].params[0][0] == "facs"


def test_rest_message_delivers_text(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post(
            "/api/message",
            params={"token": TOKEN},
            json={"text": "外部调用", "message_id": "ext-1"},
        )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "message_id": "ext-1"}
    inbound = frontend._handle.delivered.get(timeout=2)
    assert inbound.text == "外部调用"
    assert inbound.message_id == "ext-1"


def test_rest_message_empty_is_400(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/api/message", params={"token": TOKEN}, json={})
    assert response.status_code == 400


def test_rest_message_missing_attachment_is_410(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post(
            "/api/message",
            params={"token": TOKEN},
            json={"text": "x", "attachment_ids": ["gone"]},
        )
    assert response.status_code == 410


def test_rest_status_reports_agent_and_tools(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/api/status", params={"token": TOKEN})
    assert response.status_code == 200
    payload = response.json()
    assert payload["agent"] == {"agent_id": "fake", "running": True}
    assert payload["tools"] == ["read"]
    assert payload["usage"]["context_window"] == 128000


def test_rest_session_clear_and_compact(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        cleared = client.post("/api/session/clear", params={"token": TOKEN})
        compacted = client.post("/api/session/compact", params={"token": TOKEN})
    assert cleared.status_code == 200
    assert cleared.json() == {"ok": True}
    assert frontend._handle.resets.get(timeout=2) is True
    assert compacted.json() == {"ok": True}
    assert frontend._handle.compactions == 1
