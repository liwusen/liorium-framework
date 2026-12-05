"""GPT-SoVITS 安装器：布局修正、校验、增量备份/回滚、zip slip、取消。"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest

from liorium.speech.errors import SpeechConfigError, SpeechError, SpeechUnavailableError
from liorium.speech.gpt_sovits import discovery, installer

WEIGHT_BYTES = b"w" * 2048


@pytest.fixture(autouse=True)
def _windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(installer, "_is_windows", lambda: True)


def _write(path: Path, data: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _v5_files() -> dict[str, bytes]:
    return {
        "GPT_SoVITS/module/models_v5.py": b"# models_v5",
        "GPT_SoVITS/pretrained_models/gsv-v5-pretrained/s2Gv5turbo.pth": WEIGHT_BYTES,
        "GPT_SoVITS/pretrained_models/s1v3.ckpt": WEIGHT_BYTES,
    }


def _install_download(
    monkeypatch: pytest.MonkeyPatch,
    *,
    payload: bytes = b"fake-7z",
) -> list[tuple[str, Path]]:
    calls: list[tuple[str, Path]] = []

    def fake_download(url: str, destination: Any, **kwargs: Any) -> Path:
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        calls.append((url, path))
        callback = kwargs.get("progress")
        if callback is not None:
            callback("download", 50.0, "fake download")
        return path

    monkeypatch.setattr(installer, "download_file", fake_download)
    return calls


def _install_extract(
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, bytes],
) -> None:
    def fake_extract(archive: Any, destination: Any, **kwargs: Any) -> Path:
        target = Path(destination)
        for relative, data in files.items():
            _write(target / relative, data)
        callback = kwargs.get("progress")
        if callback is not None:
            callback("extract", 100.0, "fake extract")
        return target

    monkeypatch.setattr(installer, "extract_7z", fake_extract)


def _zip_payload(path: Path, entries: dict[str, bytes]) -> bytes:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path.read_bytes()


def test_install_flattens_nested_layout_and_verifies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub = tmp_path / "tts-hub"
    nested = f"GPT-SoVITS-v5-20261005/GPT-SoVITS-v5-20261005"
    files = {
        f"{nested}/api.py": b"# api",
        **{f"{nested}/{name}": data for name, data in _v5_files().items()},
    }
    calls = _install_download(monkeypatch)
    _install_extract(monkeypatch, files)
    stages: list[tuple[str, float | None]] = []

    result = installer.install(
        "standard",
        hub=hub,
        progress=lambda stage, percent, detail: stages.append((stage, percent)),
    )

    assert calls and calls[0][0] == installer.V5_STANDARD_URL
    assert result.root == hub / "GPT-SoVITS-v5-20261005"
    assert (result.root / "api.py").is_file()
    assert not (result.root / "GPT-SoVITS-v5-20261005").exists()
    assert result.kind == discovery.KIND_V5
    assert result.valid is True
    assert ("download", 40.0) in stages
    assert stages[-1][0] == "complete"
    assert not list(hub.glob(".install-*"))


def test_install_flat_archive_uses_container_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub = tmp_path / "tts-hub"
    files = {"api.py": b"# api", **_v5_files()}
    _install_download(monkeypatch)
    _install_extract(monkeypatch, files)

    result = installer.install("standard", hub=hub)

    assert result.root == hub
    assert (hub / "api.py").is_file()


def test_install_verify_failure_cleans_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub = tmp_path / "tts-hub"
    files = {"api.py": b"# api", "GPT_SoVITS/module/models_v5.py": b""}
    _install_download(monkeypatch)
    _install_extract(monkeypatch, files)

    with pytest.raises(SpeechConfigError, match="校验失败"):
        installer.install("standard", hub=hub)

    assert not list(hub.glob(".install-*"))


def test_install_cancel_cleans_temp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    _install_download(monkeypatch)
    _install_extract(monkeypatch, {"api.py": b"# api", **_v5_files()})
    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        return calls["n"] >= 2

    with pytest.raises(installer.InstallCancelled):
        installer.install("standard", hub=hub, cancel=cancel)

    assert not list(hub.glob(".install-*"))


def test_install_rejects_non_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(installer, "_is_windows", lambda: False)
    with pytest.raises(SpeechUnavailableError, match="Windows"):
        installer.install("standard", hub=tmp_path / "tts-hub")


def test_verify_reports_missing_and_small_weights(tmp_path: Path) -> None:
    root = tmp_path / "install"
    _write(root / "api.py")
    _write(root / discovery.V5_MODELS_MODULE)
    _write(root / discovery.V5_TURBO_WEIGHT, b"tiny")

    report = installer.verify(root)

    assert report.ok is False
    assert any("文件过小" in item for item in report.missing)
    assert discovery.V5_GPT_WEIGHT.as_posix() in report.missing

    _write(root / discovery.V5_TURBO_WEIGHT, WEIGHT_BYTES)
    _write(root / discovery.V5_GPT_WEIGHT, WEIGHT_BYTES)
    assert installer.verify(root).ok is True


def test_upgrade_applies_zip_and_cleans_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub = tmp_path / "tts-hub"
    root = hub / "GPT-SoVITS-Bundle"
    _write(root / "api.py", b"# api")
    _write(root / "a.txt", b"old")
    entries = {"a.txt": b"new", **_v5_files()}
    payload_path = tmp_path / "update.zip"
    payload = _zip_payload(payload_path, entries)
    _install_download(monkeypatch, payload=payload)

    result = installer.upgrade(hub=hub, root=root)

    assert result.kind == discovery.KIND_V5
    assert (root / "a.txt").read_bytes() == b"new"
    assert not (root / installer.BACKUP_DIR_NAME).exists()


def test_upgrade_failure_rolls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    root = hub / "GPT-SoVITS-Bundle"
    _write(root / "api.py", b"# api")
    _write(root / "a.txt", b"old")
    payload_path = tmp_path / "update.zip"
    payload = _zip_payload(payload_path, {"a.txt": b"new", "new.txt": b"created"})
    _install_download(monkeypatch, payload=payload)

    with pytest.raises(SpeechConfigError, match="校验失败"):
        installer.upgrade(hub=hub, root=root)

    assert (root / "a.txt").read_bytes() == b"old"
    assert not (root / "new.txt").exists()
    assert not (root / installer.BACKUP_DIR_NAME).exists()


def test_upgrade_rejects_zip_slip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hub = tmp_path / "tts-hub"
    root = hub / "GPT-SoVITS-Bundle"
    _write(root / "api.py", b"# api")
    _write(root / "a.txt", b"old")
    payload_path = tmp_path / "evil.zip"
    payload = _zip_payload(payload_path, {"../evil.txt": b"pwn", **_v5_files()})
    _install_download(monkeypatch, payload=payload)

    with pytest.raises(SpeechError, match="非法路径|越界"):
        installer.upgrade(hub=hub, root=root)

    assert not (hub / "evil.txt").exists()
    assert not (tmp_path / "evil.txt").exists()
    assert (root / "a.txt").read_bytes() == b"old"


def test_upgrade_cancel_before_extract_keeps_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub = tmp_path / "tts-hub"
    root = hub / "GPT-SoVITS-Bundle"
    _write(root / "api.py", b"# api")
    _write(root / "a.txt", b"old")
    payload_path = tmp_path / "update.zip"
    payload = _zip_payload(payload_path, {"a.txt": b"new", **_v5_files()})
    _install_download(monkeypatch, payload=payload)
    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        return calls["n"] >= 2

    with pytest.raises(installer.InstallCancelled):
        installer.upgrade(hub=hub, root=root, cancel=cancel)

    assert (root / "a.txt").read_bytes() == b"old"


def test_upgrade_refuses_v5_and_missing_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub = tmp_path / "tts-hub"
    root = hub / "v5"
    _write(root / "api.py")
    for relative, data in _v5_files().items():
        _write(root / relative, data)
    with pytest.raises(SpeechConfigError, match="已是 V5"):
        installer.upgrade(hub=hub, root=root)
    with pytest.raises(SpeechConfigError, match="未检测到"):
        installer.upgrade(hub=tmp_path / "empty", root=None)


def test_remove_requires_yes_and_keeps_reference_wav(tmp_path: Path) -> None:
    root = tmp_path / "install"
    _write(root / "api.py")
    refer = tmp_path / "my-voice.wav"
    _write(refer, b"voice")

    with pytest.raises(SpeechConfigError, match="--yes"):
        installer.remove(root, yes=False)
    with pytest.raises(SpeechConfigError, match="不是 GPT-SoVITS"):
        installer.remove(tmp_path, yes=True)

    installer.remove(root, yes=True)

    assert not root.exists()
    assert refer.read_bytes() == b"voice"
