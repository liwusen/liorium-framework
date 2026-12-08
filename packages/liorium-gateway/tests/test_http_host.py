"""Gateway HTTP 宿主：固定路由、pool 生命周期、CLI 参数。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import liorium.gateway.http_host as http_host
from liorium.frontend import register_index_link, reset_index_links
from liorium.frontend.http import HttpMountRegistry, reset_registry
from liorium.gateway import build_parser, main
from liorium.gateway.index import COOKIE_NAME
from liorium.pool import StartReport


@dataclasses.dataclass(frozen=True)
class _FrontendState:
    id: str
    state: str
    error: str | None = None


@dataclasses.dataclass(frozen=True)
class _ConversationState:
    conversation: str
    running: bool
    frontends: tuple[_FrontendState, ...] = ()


@dataclasses.dataclass(frozen=True)
class _PoolState:
    conversations: tuple[_ConversationState, ...] = ()


class FakePool:
    def __init__(
        self,
        report: StartReport | None = None,
        *,
        index_password: str = "",
        conversations: tuple[str, ...] = ("c1",),
    ) -> None:
        self.report = report if report is not None else StartReport(("c1",), ())
        self.index_password = index_password
        self._conversations = conversations
        self.started = 0
        self.stopped = 0

    async def start(self) -> StartReport:
        self.started += 1
        return self.report

    async def stop(self) -> None:
        self.stopped += 1

    def status(self) -> _PoolState:
        return _PoolState(
            (
                _ConversationState(
                    "c1", True, (_FrontendState("web", "running"),)
                ),
            )
        )

    def conversations(self) -> tuple[str, ...]:
        return self._conversations


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    reset_registry()
    reset_index_links()
    yield
    reset_registry()
    reset_index_links()


def test_build_app_routes_and_lifespan() -> None:
    pool = FakePool()
    registry = HttpMountRegistry()
    app = http_host.build_app(pool, registry)
    assert registry.public_root == "/f"
    assert registry.url_path("/avatar/alice") == "/f/avatar/alice"

    with TestClient(app) as client:
        assert pool.started == 1
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/gateway/mounts").json() == []
        status = client.get("/gateway/status").json()
        assert status["conversations"][0]["conversation"] == "c1"
        assert status["conversations"][0]["frontends"][0] == {
            "id": "web",
            "state": "running",
            "error": None,
        }
        assert client.get("/f/whatever/api").status_code == 404

    assert pool.stopped == 1


def test_healthz_still_served_when_pool_start_fails() -> None:
    class BrokenPool(FakePool):
        async def start(self) -> StartReport:
            raise RuntimeError("boom")

    pool = BrokenPool()
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/gateway/status").json()["conversations"][0]["conversation"] == "c1"

    assert pool.stopped == 1


def test_no_http_serve_starts_and_stops_pool() -> None:
    pool = FakePool()
    stop = asyncio.Event()

    async def _run() -> StartReport:
        asyncio.get_running_loop().call_soon(stop.set)
        return await http_host.serve(pool, no_http=True, stop_event=stop)

    report = asyncio.run(_run())
    assert report.started == ("c1",)
    assert pool.started == 1
    assert pool.stopped == 1


def test_parser_http_flags() -> None:
    parser = build_parser()
    args = parser.parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 8080
    assert args.no_http is False

    args = parser.parse_args(["--host", "0.0.0.0", "--port", "9001", "--no-http"])
    assert args.host == "0.0.0.0"
    assert args.port == 9001
    assert args.no_http is True

    help_text = parser.format_help()
    assert "--host" in help_text
    assert "--port" in help_text
    assert "--no-http" in help_text


def test_check_does_not_build_http_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "persona.json").write_text(
        json.dumps({"version": 1, "id": "alice", "inbox": "agents/alice"}),
        encoding="utf-8",
    )
    pool_path = tmp_path / "pool.json"
    pool_path.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": [{"conversation": "c1", "profile": "persona.json"}],
            }
        ),
        encoding="utf-8",
    )

    def _explode(*_: Any, **__: Any) -> Any:
        raise AssertionError("--check 不应构造 HTTP app")

    monkeypatch.setattr(http_host, "build_app", _explode)
    assert main(["--check", "--pool", str(pool_path)]) == 0
    assert "conversations: 1" in capsys.readouterr().out


def test_index_is_disabled_without_password() -> None:
    pool = FakePool(index_password="")
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        assert client.get("/").status_code == 404
        assert client.post("/index/login", data={"password": "x"}).status_code == 404


def test_index_login_links_grouping_and_logout() -> None:
    register_index_link(
        conversation="c1",
        frontend_id="monitor",
        title="Agent Monitor",
        url="/f/monitor/c1/?token=m-token",
        description="事件与工具",
        order=20,
    )
    register_index_link(
        conversation="c2",
        frontend_id="avatar",
        title="Avatar",
        url="https://example.test/f/avatar/c2/?token=a-token",
        order=10,
    )
    pool = FakePool(index_password="secret", conversations=("c1", "c2"))
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        login_page = client.get("/")
        assert login_page.status_code == 200
        assert 'action="/index/login"' in login_page.text
        assert "主索引" in login_page.text
        assert "Agent Monitor" not in login_page.text

        wrong = client.post(
            "/index/login", data={"password": "bad"}, follow_redirects=False
        )
        assert wrong.status_code == 401
        assert "密码错误" in wrong.text
        assert COOKIE_NAME not in wrong.cookies

        login = client.post(
            "/index/login", data={"password": "secret"}, follow_redirects=False
        )
        assert login.status_code == 303
        assert login.headers["location"] == "/"
        assert COOKIE_NAME in login.cookies

        page = client.get("/")
        assert page.status_code == 200
        assert "c1" in page.text and "c2" in page.text
        assert "Agent Monitor" in page.text and "Avatar" in page.text
        assert 'href="/f/monitor/c1/?token=m-token"' in page.text
        assert 'href="https://example.test/f/avatar/c2/?token=a-token"' in page.text
        assert "已带 token" in page.text
        assert page.text.count("m-token") == 1
        assert page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]

        logout = client.post("/index/logout", follow_redirects=False)
        assert logout.status_code == 303
        assert 'action="/index/login"' in client.get("/").text


def test_index_sessions_invalidate_when_password_changes() -> None:
    pool = FakePool(index_password="first")
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        login = client.post(
            "/index/login", data={"password": "first"}, follow_redirects=False
        )
        assert login.status_code == 303
        assert "Agent Monitor" not in client.get("/").text
        pool.index_password = "second"
        assert 'action="/index/login"' in client.get("/").text


def test_index_login_is_rate_limited() -> None:
    pool = FakePool(index_password="secret")
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        for _ in range(8):
            assert (
                client.post(
                    "/index/login", data={"password": "bad"}, follow_redirects=False
                ).status_code
                == 401
            )
        blocked = client.post(
            "/index/login", data={"password": "bad"}, follow_redirects=False
        )
        assert blocked.status_code == 429
        assert "尝试次数过多" in blocked.text
        assert (
            client.post(
                "/index/login", data={"password": "secret"}, follow_redirects=False
            ).status_code
            == 429
        )


def test_index_accepts_non_ascii_password() -> None:
    pool = FakePool(index_password="主密码")
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        assert (
            client.post(
                "/index/login", data={"password": "主密码"}, follow_redirects=False
            ).status_code
            == 303
        )


def test_index_escapes_link_content() -> None:
    register_index_link(
        conversation="<c1>",
        frontend_id="f",
        title="<b>聊天</b>",
        url="/f/x/?token=t",
        description="<script>alert(1)</script>",
    )
    pool = FakePool(index_password="secret", conversations=("<c1>",))
    app = http_host.build_app(pool, HttpMountRegistry())

    with TestClient(app) as client:
        client.post("/index/login", data={"password": "secret"}, follow_redirects=True)
        page = client.get("/").text

    assert "<b>聊天</b>" not in page
    assert "&lt;b&gt;聊天&lt;/b&gt;" in page
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
