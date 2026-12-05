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
from liorium.frontend.http import HttpMountRegistry, reset_registry
from liorium.gateway import build_parser, main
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
    def __init__(self, report: StartReport | None = None) -> None:
        self.report = report if report is not None else StartReport(("c1",), ())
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


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    reset_registry()
    yield
    reset_registry()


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
