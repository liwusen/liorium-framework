"""settings：环境变量覆盖、默认值、expanduser/resolve。"""

from __future__ import annotations

from pathlib import Path

from liorium.processor import settings


def test_data_root_defaults_under_liorium_home(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("LIORIUM_HOME", str(home))
    monkeypatch.delenv("LIORIUM_PROCESSOR_DATA", raising=False)
    assert settings.home() == home.resolve()
    assert settings.data_root() == (home / "data").resolve()


def test_data_root_env_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LIORIUM_PROCESSOR_DATA", str(tmp_path / "root" / ".." / "root2"))
    assert settings.data_root() == (tmp_path / "root2").resolve()


def test_prune_and_idle_defaults_and_overrides(monkeypatch) -> None:
    monkeypatch.delenv("LIORIUM_PROCESSOR_PRUNE_INTERVAL", raising=False)
    monkeypatch.delenv("LIORIUM_PROCESSOR_IDLE_TIMEOUT", raising=False)
    assert settings.prune_interval() == 300.0
    assert settings.idle_timeout() == 600.0

    monkeypatch.setenv("LIORIUM_PROCESSOR_PRUNE_INTERVAL", "0")
    monkeypatch.setenv("LIORIUM_PROCESSOR_IDLE_TIMEOUT", "12.5")
    assert settings.prune_interval() == 0.0
    assert settings.idle_timeout() == 12.5

    # 非法值退回默认，不抛错
    monkeypatch.setenv("LIORIUM_PROCESSOR_PRUNE_INTERVAL", "not-a-number")
    assert settings.prune_interval() == 300.0


def test_worker_cwd_default_and_override(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("LIORIUM_PROCESSOR_WORKER_CWD", raising=False)
    assert settings.worker_cwd() == Path.cwd()

    monkeypatch.setenv("LIORIUM_PROCESSOR_WORKER_CWD", str(tmp_path / "wd"))
    assert settings.worker_cwd() == (tmp_path / "wd").resolve()


def test_resolve_data_dir_uses_settings(monkeypatch, tmp_path) -> None:
    from liorium.processor.base import resolve_data_dir

    monkeypatch.setenv("LIORIUM_PROCESSOR_DATA", str(tmp_path / "data"))
    assert resolve_data_dir("DEMO", None) == (tmp_path / "data" / "processors" / "DEMO")
    assert resolve_data_dir("DEMO", str(tmp_path / "legacy" / ".." / "legacy")) == (
        tmp_path / "legacy"
    ).resolve()
