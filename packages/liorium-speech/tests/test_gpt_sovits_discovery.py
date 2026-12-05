"""GPT-SoVITS 安装发现：布局识别、排序与权重路径。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from liorium.speech.errors import SpeechConfigError
from liorium.speech.gpt_sovits import discovery

WEIGHT_BYTES = b"x" * 2048


def _write(path: Path, data: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_install(
    root: Path,
    *,
    api: bool = True,
    code: bool = True,
    turbo: bool = True,
    dev: bool = False,
    gpt: bool = True,
    mtime: float | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if api:
        _write(root / "api.py", b"# api")
    if code:
        _write(root / discovery.V5_MODELS_MODULE, b"# models_v5")
    if turbo:
        _write(root / discovery.V5_TURBO_WEIGHT, WEIGHT_BYTES)
    if dev:
        _write(root / discovery.V5_DEV_WEIGHT, WEIGHT_BYTES)
    if gpt:
        _write(root / discovery.V5_GPT_WEIGHT, WEIGHT_BYTES)
    if mtime is not None:
        os.utime(root, (mtime, mtime))
    return root


def test_discover_ranks_v5_incomplete_legacy(tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    legacy = _make_install(hub / "GPT-SoVITS-Bundle", code=False)
    _make_install(hub / "GPT-SoVITS-v5-incomplete", turbo=False, gpt=False)
    v5 = _make_install(hub / "GPT-SoVITS-v5-20261005")

    found = discovery.discover(hub)

    assert [item.kind for item in found] == [
        discovery.KIND_V5,
        discovery.KIND_INCOMPLETE,
        discovery.KIND_LEGACY,
    ]
    assert found[0].root == v5
    assert found[0].valid is True
    assert "v5turbo" in found[0].available_models
    assert discovery.V5_GPT_WEIGHT.as_posix() in found[0].weights
    assert found[1].valid is False
    assert found[2].root == legacy
    assert "旧版" in found[2].detail


def test_bundle_preferred_among_legacy(tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    plain = _make_install(hub / "gpt-sovits-copy", code=False, mtime=4_000_000_000)
    bundle = _make_install(hub / "GPT-SoVITS-Bundle", code=False, mtime=1_000_000_000)

    found = discovery.discover(hub)

    assert [item.root for item in found] == [bundle, plain]


def test_nested_legacy_layout_is_discovered(tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    inner = _make_install(hub / "wrapper" / "GPT-SoVITS-nested", code=False)

    found = discovery.discover(hub)

    assert [item.root for item in found] == [inner]


def test_missing_api_or_hidden_dirs_ignored(tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    no_api = hub / "no-api"
    _write(no_api / "readme.txt", b"")
    _make_install(hub / ".downloads" / "hidden")
    _write(hub / "broken.json", b"{not json")

    assert discovery.discover(hub) == []


def test_flat_container_is_treated_as_install_root(tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    _make_install(hub)

    found = discovery.find_best(hub)

    assert found is not None
    assert found.root == hub
    assert found.kind == discovery.KIND_V5


def test_extra_roots_and_missing_weight_fields(tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    hub.mkdir()
    external = _make_install(tmp_path / "elsewhere", code=True, turbo=True, gpt=False)

    found = discovery.discover(hub, extra_roots=[external])

    assert [item.root for item in found] == [external]
    assert found[0].kind == discovery.KIND_INCOMPLETE
    assert "GPT" in found[0].detail


def test_v5_weight_paths_and_errors(tmp_path: Path) -> None:
    root = _make_install(tmp_path / "install", turbo=False, dev=True)
    install = discovery.inspect_root(root)
    assert install is not None

    sovits, gpt = discovery.v5_weight_paths(install, "v5dev")
    assert sovits == root / discovery.V5_DEV_WEIGHT
    assert gpt == root / discovery.V5_GPT_WEIGHT

    # v5dev 缺失时回退 v5turbo
    root2 = _make_install(tmp_path / "install2", turbo=True, dev=False)
    install2 = discovery.inspect_root(root2)
    assert install2 is not None
    assert discovery.v5_weight_paths(install2, "v5dev")[0] == root2 / discovery.V5_TURBO_WEIGHT

    broken = _make_install(tmp_path / "broken", turbo=False, dev=False, gpt=False)
    broken_install = discovery.inspect_root(broken)
    assert broken_install is not None
    with pytest.raises(SpeechConfigError):
        discovery.v5_weight_paths(broken_install)


def test_inspect_root_rejects_non_install(tmp_path: Path) -> None:
    assert discovery.inspect_root(tmp_path) is None
    _write(tmp_path / "api.py", b"")
    install = discovery.inspect_root(tmp_path)
    assert install is not None
    assert install.kind == discovery.KIND_LEGACY
    assert install.variant == discovery.VARIANT_STANDARD


def test_default_hub_reads_liorium_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LIORIUM_HOME", str(tmp_path / "home"))

    assert discovery.default_hub() == tmp_path / "home" / "components" / "tts-hub"


def test_variant_by_directory_name(tmp_path: Path) -> None:
    build = _make_install(tmp_path / "GPT-SoVITS-v5-nvidia50")
    install = discovery.inspect_root(build)
    assert install is not None
    assert install.variant == "nvidia50"
