"""Gateway CLI：路径发现、``--check`` 退出码、信号停机与部分失败退出码。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import pytest

import liorium.gateway.app as app_module
from liorium.gateway import main, resolve_pool_path
from liorium.pool import PoolConfigError, StartReport


def _pool(tmp_path: Path) -> Path:
    (tmp_path / "persona.json").write_text(
        json.dumps({"version": 1, "id": "alice", "inbox": "agents/alice"}),
        encoding="utf-8",
    )
    path = tmp_path / "pool.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": [
                    {"conversation": "c1", "profile": "persona.json"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_resolve_pool_path_explicit_and_discovery(tmp_path: Path) -> None:
    path = _pool(tmp_path)
    assert resolve_pool_path(path) == path

    with pytest.raises(PoolConfigError, match="不存在"):
        resolve_pool_path(tmp_path / "missing.json")

    default_dir = tmp_path / ".liorium"
    default_dir.mkdir()
    discovered = default_dir / "pool.json"
    discovered.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    assert resolve_pool_path(None, cwd=tmp_path) == discovered


def test_check_success_prints_conversations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _pool(tmp_path)
    code = main(["--check", "--pool", str(path)])
    output = capsys.readouterr().out
    assert code == 0
    assert "conversations: 1" in output
    assert "c1 -> persona.json" in output


def test_check_reports_config_errors(tmp_path: Path) -> None:
    bad = tmp_path / "pool.json"
    bad.write_text(json.dumps({"version": 2}), encoding="utf-8")
    assert main(["--check", "--pool", str(bad)]) == 1
    assert main(["--check", "--pool", str(tmp_path / "nope.json")]) == 1


async def test_serve_returns_partial_failure_code(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    class FakePool:
        async def start(self) -> StartReport:
            return StartReport(("c1",), (("c2", "boom"),))

        async def stop(self) -> None:
            started.append("stopped")

    def fake_install(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
        stop.set()

    monkeypatch.setattr(app_module, "_install_signals", fake_install)
    code = await app_module._serve(FakePool())  # noqa: SLF001
    assert code == 2
    assert started == ["stopped"]


async def test_serve_returns_zero_when_all_started(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePool:
        async def start(self) -> StartReport:
            return StartReport(("c1",), ())

        async def stop(self) -> None:
            return None

    monkeypatch.setattr(
        app_module, "_install_signals", lambda loop, stop: stop.set()
    )
    assert await app_module._serve(FakePool()) == 0  # noqa: SLF001


def test_parser_defaults() -> None:
    args = app_module.build_parser().parse_args([])
    assert args.pool is None
    assert args.check is False
    assert args.log_level == "INFO"
