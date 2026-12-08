"""``build_router`` 的 HTTP 面：token/Origin 矩阵、静态与模型路径安全、语音端点、VAD。

全部用 ``TestClient`` + 假句柄，不需要真实 Agent / torch。VAD 只替换
``get_processor_manager``，帧→bytes 的传递与 lease 释放都断言到。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import liorium.speech as speech
from liorium.avatar_interact import app as app_module
from liorium.frontend import list_index_links, reset_index_links
from liorium.frontend.http import bind_loop, get_registry, reset_registry
from liorium.avatar_interact.app import COOKIE_NAME, _safe_relative, build_router, list_models

from avatar_testkit import DEFAULT_TOKEN, FakeLease, FakeManager, make_frontend

TOKEN = DEFAULT_TOKEN


def _client(frontend: Any) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(frontend))
    return TestClient(app)


def _web_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>avatar page</title>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    return dist


# ---------------------------------------------------------------------------
# token / Origin
# ---------------------------------------------------------------------------


def test_missing_token_is_401(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/api/models")
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_token_sources_bearer_cookie_query(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        bearer = client.get("/api/models", headers={"authorization": f"Bearer {TOKEN}"})
        cookie = client.get("/api/models", cookies={COOKIE_NAME: TOKEN})
        query = client.get("/api/models", params={"token": TOKEN})
        wrong = client.get("/api/models", params={"token": "nope"})
    assert bearer.status_code == cookie.status_code == query.status_code == 200
    assert wrong.status_code == 401


def test_cross_origin_is_403_but_same_origin_passes(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        cross = client.get(
            "/api/models",
            params={"token": TOKEN},
            headers={"origin": "http://evil.example"},
        )
        same = client.get(
            "/api/models",
            params={"token": TOKEN},
            headers={"origin": "http://testserver"},
        )
        none = client.get("/api/models", params={"token": TOKEN})
    assert cross.status_code == 403
    assert cross.json() == {"detail": "forbidden origin"}
    assert same.status_code == 200
    assert none.status_code == 200


def test_origin_allowlist_is_case_and_slash_insensitive(tmp_path: Path) -> None:
    frontend = make_frontend(
        tmp_path,
        allowed_origins=["http://Allowed.Example/"],
    )
    with _client(frontend) as client:
        allowed = client.get(
            "/api/models",
            params={"token": TOKEN},
            headers={"origin": "http://allowed.example"},
        )
        rejected = client.get(
            "/api/models",
            params={"token": TOKEN},
            headers={"origin": "http://other.example"},
        )
        # 白名单非空后，同源也不再自动放行（必须在表内）。
        same_origin = client.get(
            "/api/models",
            params={"token": TOKEN},
            headers={"origin": "http://testserver"},
        )
    assert allowed.status_code == 200
    assert rejected.status_code == 403
    assert same_origin.status_code == 403


# ---------------------------------------------------------------------------
# 页面 / 静态资源
# ---------------------------------------------------------------------------


def test_index_sets_cookie_and_serves_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _web_dist(tmp_path)
    monkeypatch.setenv("LIORIUM_AVATAR_WEB_DIST", str(dist))
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/", params={"token": TOKEN})
    assert response.status_code == 200
    assert "avatar page" in response.text
    cookie = response.headers["set-cookie"]
    assert f"{COOKIE_NAME}={TOKEN}" in cookie
    assert "Path=/" in cookie
    assert "SameSite=lax" in cookie


def test_index_without_build_prints_build_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIORIUM_AVATAR_WEB_DIST", str(tmp_path / "empty-dist"))
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/", params={"token": TOKEN})
    assert response.status_code == 200
    assert "npm run build -w liorium-avatar-web" in response.text
    assert "LIORIUM_AVATAR_WEB_DIST" in response.text


def test_packaged_web_dir_serves_the_built_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """包内 ``web/``（CI 构建产物）能直接开：页面 + 一个真实 asset 都 200。

    本地没构建前端时 skip —— 构建是 CI 的 ``web`` job 负责的，源码树不提交 dist。
    """
    packaged = Path(app_module.__file__).with_name("web")
    if not (packaged / "index.html").is_file():
        pytest.skip("包内 web/ 未构建（CI 的 web job 会把 web/dist 拷进来）")
    monkeypatch.delenv("LIORIUM_AVATAR_WEB_DIST", raising=False)
    frontend = make_frontend(tmp_path)
    assets = sorted((packaged / "assets").glob("*"))
    assert assets, "包内 web/assets 为空"

    with _client(frontend) as client:
        page = client.get("/", params={"token": TOKEN})
        asset = client.get(f"/assets/{assets[0].name}")

    assert page.status_code == 200
    assert "<div id=\"app\">" in page.text
    assert asset.status_code == 200
    assert len(asset.content) == assets[0].stat().st_size


def test_assets_served_and_missing_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = _web_dist(tmp_path)
    monkeypatch.setenv("LIORIUM_AVATAR_WEB_DIST", str(dist))
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        asset = client.get("/assets/app.js")
        missing = client.get("/assets/nope.js")
    assert asset.status_code == 200
    assert asset.headers["content-type"].startswith("application/javascript")
    assert asset.text == "console.log(1)"
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 路径安全
# ---------------------------------------------------------------------------


def test_safe_relative_rejects_traversal_and_absolute(tmp_path: Path) -> None:
    base = tmp_path / "models"
    base.mkdir()
    assert _safe_relative(base, "a/b.model3.json") is not None
    assert _safe_relative(base, "../secret.txt") is None
    assert _safe_relative(base, "a/../../secret.txt") is None
    assert _safe_relative(base, "..\\secret.txt") is None
    assert _safe_relative(base, "/etc/passwd") is None
    assert _safe_relative(base, "") is None
    assert _safe_relative(base, "a\x00b") is None


@pytest.mark.skipif(os.name == "nt", reason="Windows 盘符解析规则不同，单独跳过")
def test_safe_relative_rejects_windows_drive_path(tmp_path: Path) -> None:
    base = tmp_path / "models"
    base.mkdir()
    assert _safe_relative(base, "C:/Windows/win.ini") is None


def test_model_symlink_escape_is_404(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("符号链接越界只在 POSIX 上断言（Windows 需要额外权限）")
    models = tmp_path / "models"
    models.mkdir()
    outside = tmp_path / "outside.model3.json"
    outside.write_text("{}", encoding="utf-8")
    (models / "evil.model3.json").symlink_to(outside)
    frontend = make_frontend(tmp_path, models_dir=str(models))
    with _client(frontend) as client:
        response = client.get("/models/evil.model3.json", params={"token": TOKEN})
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 模型列表 / MIME
# ---------------------------------------------------------------------------


def test_models_listing_mime_and_404(tmp_path: Path) -> None:
    models = tmp_path / "models"
    (models / "alice" / "textures").mkdir(parents=True)
    (models / "alice" / "alice.model3.json").write_text("{}", encoding="utf-8")
    (models / "alice" / "textures" / "tex.png").write_bytes(b"\x89PNG")
    (models / "alice" / "alice.moc3").write_bytes(b"moc3")
    frontend = make_frontend(
        tmp_path,
        models_dir=str(models),
        default_model="alice/alice.model3.json",
    )
    with _client(frontend) as client:
        listing = client.get("/api/models", params={"token": TOKEN})
        model_json = client.get(
            "/models/alice/alice.model3.json", params={"token": TOKEN}
        )
        moc3 = client.get("/models/alice/alice.moc3", params={"token": TOKEN})
        png = client.get("/models/alice/textures/tex.png", params={"token": TOKEN})
        missing = client.get("/models/alice/nope.model3.json", params={"token": TOKEN})
        traversal = client.get("/models/..%2Fsecret.txt", params={"token": TOKEN})
    assert listing.json() == {
        "models": ["alice/alice.model3.json"],
        "default": "alice/alice.model3.json",
    }
    assert model_json.headers["content-type"].startswith("application/json")
    assert moc3.headers["content-type"] == "application/octet-stream"
    assert png.headers["content-type"] == "image/png"
    assert missing.status_code == 404
    assert traversal.status_code == 404


def test_models_scan_depth_limit(tmp_path: Path) -> None:
    models = tmp_path / "models"
    deep = models
    for index in range(5):
        deep = deep / f"d{index}"
    deep.mkdir(parents=True)
    (deep / "deep.model3.json").write_text("{}", encoding="utf-8")
    assert list_models(models) == []
    (models / "top.model3.json").write_text("{}", encoding="utf-8")
    assert list_models(models) == ["top.model3.json"]


# ---------------------------------------------------------------------------
# Cubism Core
# ---------------------------------------------------------------------------


def test_cubism_core_served_when_configured(tmp_path: Path) -> None:
    core = tmp_path / "live2dcubismcore.min.js"
    core.write_text("// core", encoding="utf-8")
    frontend = make_frontend(tmp_path, cubism_core_path=str(core))
    with _client(frontend) as client:
        response = client.get("/api/cubism-core", params={"token": TOKEN})
        unauthorized = client.get("/api/cubism-core")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/javascript")
    assert response.text == "// core"
    assert unauthorized.status_code == 401


def test_cubism_core_not_configured_or_missing(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        configured = client.get("/api/cubism-core", params={"token": TOKEN})
    assert configured.status_code == 404
    assert configured.json() == {"detail": "cubism core not configured"}

    missing = make_frontend(tmp_path, cubism_core_path=str(tmp_path / "nope.js"))
    with _client(missing) as client:
        response = client.get("/api/cubism-core", params={"token": TOKEN})
    assert response.status_code == 404
    assert response.json() == {"detail": "cubism core not found"}


# ---------------------------------------------------------------------------
# healthz
# ---------------------------------------------------------------------------


def test_healthz_needs_no_token(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "conversation": "alice"}


# ---------------------------------------------------------------------------
# TTS / ASR
# ---------------------------------------------------------------------------


def test_tts_forwards_text_and_lang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str | None]] = []

    async def fake_synthesize(text: str, lang: str | None = None, *, config: Any = None):
        calls.append((text, lang))
        return b"RIFFwav", "audio/wav"

    monkeypatch.setattr(speech, "synthesize", fake_synthesize)
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post(
            "/tts",
            json={"text": " 你好 ", "lang": "zh"},
            params={"token": TOKEN},
        )
    assert response.status_code == 200
    assert response.content == b"RIFFwav"
    assert response.headers["content-type"] == "audio/wav"
    assert calls == [("你好", "zh")]


def test_tts_empty_text_400(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/tts", json={"text": "   "}, params={"token": TOKEN})
    assert response.status_code == 400


def test_tts_speech_error_is_502(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: Any, **kwargs: Any):
        raise speech.SpeechConfigError("没有配置 TTS")

    monkeypatch.setattr(speech, "synthesize", boom)
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post("/tts", json={"text": "hi"}, params={"token": TOKEN})
    assert response.status_code == 502
    assert response.json() == {"detail": "没有配置 TTS"}


def test_asr_multipart_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[bytes, str, str]] = []

    async def fake_transcribe(
        audio: bytes,
        *,
        filename: str,
        mime: str,
        config: Any = None,
    ):
        calls.append((audio, filename, mime))
        return speech.Transcript(text="你好", language="zh")

    monkeypatch.setattr(speech, "transcribe", fake_transcribe)
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post(
            "/asr",
            params={"token": TOKEN},
            files={"file": ("clip.wav", b"abc", "audio/wav")},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "text": "你好"}
    assert calls == [(b"abc", "clip.wav", "audio/wav")]


def test_tts_and_asr_apply_provider_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tts_provider`` / ``asr_provider`` 只改选中的 provider，端点仍来自 speech.json。"""
    seen: list[tuple[str, str]] = []

    async def fake_synthesize(text: str, lang: str | None = None, *, config: Any = None):
        seen.append(("tts", config.tts.provider))
        return b"wav", "audio/wav"

    async def fake_transcribe(audio: bytes, *, filename: str, mime: str, config: Any = None):
        seen.append(("asr", config.asr.provider))
        return speech.Transcript(text="ok")

    monkeypatch.setattr(speech, "synthesize", fake_synthesize)
    monkeypatch.setattr(speech, "transcribe", fake_transcribe)
    frontend = make_frontend(tmp_path, tts_provider="edge", asr_provider="openai")
    with _client(frontend) as client:
        assert client.post("/tts", json={"text": "hi"}, params={"token": TOKEN}).status_code == 200
        response = client.post(
            "/asr",
            params={"token": TOKEN},
            files={"file": ("a.wav", b"abc", "audio/wav")},
        )
        assert response.status_code == 200
    assert seen == [("tts", "edge"), ("asr", "openai")]
    # 覆盖只影响 provider 选择：同一份配置的其它字段不变。
    assert frontend.resolve_speech_config().tts.gpt_sovits.port == 5000


def test_asr_speech_error_is_502(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: Any, **kwargs: Any):
        raise speech.SpeechUnavailableError("本地 ASR 不可用")

    monkeypatch.setattr(speech, "transcribe", boom)
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post(
            "/asr",
            params={"token": TOKEN},
            files={"file": ("clip.wav", b"abc", "audio/wav")},
        )
    assert response.status_code == 502
    assert response.json() == {"detail": "本地 ASR 不可用"}


def test_asr_empty_file_400(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        response = client.post(
            "/asr",
            params={"token": TOKEN},
            files={"file": ("clip.wav", b"", "audio/wav")},
        )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# VAD WS
# ---------------------------------------------------------------------------


def test_vad_stream_forwards_frame_and_releases_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = FakeLease({"probability": 0.62, "is_speech": True})
    manager = FakeManager(lease)
    monkeypatch.setattr(app_module, "get_processor_manager", lambda: manager)
    frontend = make_frontend(tmp_path, vad={"enabled": True, "threshold": 0.3})

    frame = b"\x00" * 2048
    with _client(frontend) as client:
        with client.websocket_connect(f"/vad?token={TOKEN}") as ws:
            ws.send_bytes(frame)
            result = ws.receive_json()
        assert result == {"probability": 0.62, "is_speech": True}

    assert manager.calls == [("VAD", "avatar:alice", {"threshold": 0.3})]
    assert lease.invocations == [{"audio": frame}]
    assert lease.acquired == 1
    assert lease.released == 1
    assert lease.ready_timeouts == [app_module.VAD_READY_TIMEOUT]


def test_vad_bad_frame_closes_1003(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = FakeLease()
    monkeypatch.setattr(app_module, "get_processor_manager", lambda: FakeManager(lease))
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/vad?token={TOKEN}") as ws:
                ws.send_bytes(b"\x00" * 1024)
                ws.receive_json()
    assert excinfo.value.code == 1003
    assert lease.released == 1


def test_vad_unavailable_keeps_socket_and_sends_error_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    class BrokenManager:
        def require(self, name: str, requirer: str, *, config: dict[str, Any] | None = None):
            calls.append((name, requirer, config))
            raise RuntimeError("torch missing")

    monkeypatch.setattr(app_module, "get_processor_manager", lambda: BrokenManager())
    frontend = make_frontend(tmp_path, vad={"enabled": True, "threshold": 0.3})
    frame = b"\x00" * 2048

    with _client(frontend) as client:
        with client.websocket_connect(f"/vad?token={TOKEN}") as ws:
            ws.send_bytes(frame)
            first = ws.receive_json()
            ws.send_bytes(frame)
            second = ws.receive_json()

    assert first["probability"] == 0.0
    assert first["is_speech"] is False
    assert "torch missing" in first["error"]
    assert second == first
    # 30s 退避内不重复创建 Processor。
    assert len(calls) == 1


def test_vad_disabled_closes_1013(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, vad={"enabled": False})
    with _client(frontend) as client:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(f"/vad?token={TOKEN}") as ws:
                ws.receive_json()
    assert excinfo.value.code == 1013


def test_vad_requires_token(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path)
    with _client(frontend) as client:
        with client.websocket_connect("/vad") as ws:
            notice = ws.receive_json()
            assert notice == {"type": "notice", "text": "unauthorized"}
            with pytest.raises(WebSocketDisconnect) as excinfo:
                ws.receive_json()
    assert excinfo.value.code == 1008


# ---------------------------------------------------------------------------
# 页面 URL / 生命周期
# ---------------------------------------------------------------------------


def test_page_url_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIORIUM_GATEWAY_PORT", raising=False)
    frontend = make_frontend(tmp_path, conversation="bob")
    frontend.token = "tok"
    assert frontend.prefix == "/avatar/bob"
    assert frontend.page_url() == "/avatar/bob/?token=tok"

    monkeypatch.setenv("LIORIUM_GATEWAY_PORT", "8090")
    assert frontend.page_url() == "http://127.0.0.1:8090/avatar/bob/?token=tok"
    assert frontend.page_url(origin="http://h:1") == "http://h:1/avatar/bob/?token=tok"

    # 宿主分发器前缀（gateway 挂在 `/f`）由 registry 记录，页面地址必须带上它：
    # 少了 `/f` 打到的就是根应用，而不是这个前端。
    get_registry().public_root = "/f"
    assert frontend.public_path() == "/f/avatar/bob"
    assert frontend.page_url() == "http://127.0.0.1:8090/f/avatar/bob/?token=tok"
    assert frontend.page_url(origin="http://h:1") == "http://h:1/f/avatar/bob/?token=tok"
    get_registry().public_root = ""


def test_page_url_prefers_public_url(tmp_path: Path) -> None:
    frontend = make_frontend(
        tmp_path,
        public_url="https://live.example/avatar/bob/",
    )
    frontend.token = "tok"
    assert frontend.page_url() == "https://live.example/avatar/bob/?token=tok"

    with_query = make_frontend(tmp_path, public_url="https://live.example/a?theme=dark")
    with_query.token = "tok"
    assert with_query.page_url() == "https://live.example/a?theme=dark&token=tok"


@pytest.mark.asyncio
async def test_on_start_mounts_and_on_stop_unmounts(tmp_path: Path) -> None:
    reset_registry()
    reset_index_links()
    bind_loop(asyncio.get_running_loop())
    try:
        frontend = make_frontend(tmp_path)
        frontend.config.token = ""
        frontend.token = ""
        await frontend.start(frontend.handle)
        assert frontend.state == "running"
        assert frontend.token and frontend.token != DEFAULT_TOKEN
        mount = get_registry().lookup("/avatar/alice")
        assert mount is not None
        assert mount.owner == "avatar:alice"
        links = list_index_links()
        assert len(links) == 1
        assert links[0].conversation == "alice"
        assert links[0].frontend_id == "avatar"
        assert links[0].title == "Avatar"
        assert "/avatar/alice/" in links[0].url
        assert "token=" in links[0].url

        client = frontend.add_client()

        async def fake_connection() -> None:
            frame = await client.queue.get()
            assert frame == {"type": "notice", "text": "会话已停止"}
            assert client.stop_code == 1001
            frontend.remove_client(client)

        drain = asyncio.ensure_future(fake_connection())
        await frontend.stop()
        await drain
        assert get_registry().lookup("/avatar/alice") is None
        assert not frontend.clients
        assert list_index_links() == []
    finally:
        reset_registry()
        reset_index_links()
