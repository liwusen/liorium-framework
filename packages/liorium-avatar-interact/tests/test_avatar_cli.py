"""``liorium-avatar`` 独立 CLI：``--check`` 校验与退出码、根 app 的 healthz/分发器。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from liorium.avatar_interact.cli import (
    DISPATCHER_PREFIX,
    EXIT_CONFIG,
    EXIT_OK,
    build_app,
    build_parser,
    main,
)
from liorium.frontend.http import HttpMountRegistry, reset_registry
from liorium.pool import PoolRoute


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    reset_registry()


def _profile(tmp_path: Path, **overrides: Any) -> Path:
    data: dict[str, Any] = {
        "version": 1,
        "model": "fake::model",
        "frontends": [
            {
                "id": "avatar",
                "source": "liorium.avatar_interact:AvatarFrontend",
                "config": {"models_dir": str(tmp_path / "models")},
            }
        ],
    }
    data.update(overrides)
    path = tmp_path / "alice.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_check_prints_paths_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = _profile(tmp_path)
    code = main(["--profile", str(profile), "--check"])
    output = capsys.readouterr().out
    assert code == EXIT_OK
    assert f"profile: {profile}" in output
    assert "conversation: alice" in output
    assert "model: fake::model" in output
    assert "frontends: 1" in output
    assert "avatar.http_prefix: /avatar/alice" in output
    assert f"avatar.models_dir: {tmp_path / 'models'}" in output


def test_check_uses_conversation_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    profile = _profile(tmp_path)
    code = main(["--profile", str(profile), "--conversation", "bob", "--check"])
    output = capsys.readouterr().out
    assert code == EXIT_OK
    assert "conversation: bob" in output
    assert "avatar.http_prefix: /avatar/bob" in output


def test_check_missing_profile_is_config_error(tmp_path: Path) -> None:
    assert main(["--profile", str(tmp_path / "nope.json"), "--check"]) == EXIT_CONFIG


def test_check_invalid_profile_is_config_error(tmp_path: Path) -> None:
    profile = tmp_path / "broken.json"
    profile.write_text("{not json", encoding="utf-8")
    assert main(["--profile", str(profile), "--check"]) == EXIT_CONFIG


def test_check_unknown_frontend_source_is_config_error(tmp_path: Path) -> None:
    profile = _profile(
        tmp_path,
        frontends=[
            {"id": "avatar", "source": "liorium.avatar_interact:NoSuchFrontend", "config": {}}
        ],
    )
    assert main(["--profile", str(profile), "--check"]) == EXIT_CONFIG


class FakePool:
    """只记录 lifespan 调用的池替身。"""

    def __init__(self) -> None:
        self.added: list[PoolRoute] = []
        self.stopped = 0

    async def add(self, route: PoolRoute) -> None:
        self.added.append(route)

    async def stop(self) -> None:
        self.stopped += 1


def test_build_app_healthz_and_dispatcher(tmp_path: Path) -> None:
    pool = FakePool()
    registry = HttpMountRegistry()
    route = PoolRoute(conversation="alice", profile=str(tmp_path / "alice.json"))
    app = build_app(pool, registry, route=route, host="127.0.0.1", port=8090)
    with TestClient(app) as client:
        health = client.get("/healthz")
        unknown = client.get(f"{DISPATCHER_PREFIX}/nope")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "conversation": "alice"}
    assert unknown.status_code == 404
    assert pool.added == [route]
    assert pool.stopped == 1


def test_parser_defaults() -> None:
    args = build_parser().parse_args(["--profile", "p.json"])
    assert args.host == "127.0.0.1"
    assert args.port == 8090
    assert args.log_level == "INFO"
    assert args.conversation is None
    assert args.check is False


def test_dispatch_prefix_is_single_segment() -> None:
    assert re.fullmatch(r"/[A-Za-z0-9_-]+", DISPATCHER_PREFIX)
