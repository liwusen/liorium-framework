"""GPT-SoVITS V5 全量安装、增量升级、校验与卸载。

安装包只支持 Windows（runtime 里带 ``python.exe``）。下载/解压全部支持
``progress(stage, percent, detail)`` 回调与 ``cancel()`` 轮询；取消或失败时清理临时目录，
增量升级失败会回滚被覆盖/新增的文件。
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from ..errors import SpeechConfigError, SpeechError, SpeechNetworkError, SpeechUnavailableError
from .discovery import (
    V5_DEV_WEIGHT,
    V5_GPT_WEIGHT,
    V5_MODELS_MODULE,
    V5_TURBO_WEIGHT,
    Installation,
    default_home,
    default_hub,
    find_best,
    find_for_root,
    inspect_root,
    normalize_variant,
)

log = logging.getLogger("liorium.speech.gpt_sovits.installer")

V5_STANDARD_URL = (
    "https://www.modelscope.cn/models/FlowerCry/gpt-sovits-7z-pacakges/resolve/master/"
    "GPT-SoVITS-v5-20261005.7z"
)
V5_NVIDIA50_URL = (
    "https://www.modelscope.cn/models/FlowerCry/gpt-sovits-7z-pacakges/resolve/master/"
    "GPT-SoVITS-v5-20261005nvidia50x0.7z"
)
V5_UPDATE_URL = (
    "https://www.modelscope.cn/models/FlowerCry/gpt-sovits-7z-pacakges/resolve/master/"
    "GPT-SoVITS_v5update20261006.zip"
)
V5_UPDATE_ARCHIVE = "GPT-SoVITS_v5update20261006.zip"

#: 权重文件最小合理大小：下载中断会留下 0 字节文件。
MIN_WEIGHT_BYTES = 1024
#: 增量升级的备份目录（位于安装根内，隐藏目录不会被安装发现器当成候选）。
BACKUP_DIR_NAME = ".v5-upgrade-backup"

ProgressCallback = Callable[[str, float | None, str], None]
CancelCheck = Callable[[], bool | None]


class InstallCancelled(SpeechError):
    """用户取消安装/升级。"""


@dataclass(frozen=True)
class VerifyReport:
    """V5 安装校验结果。"""

    root: Path
    ok: bool
    missing: tuple[str, ...]
    weights: tuple[str, ...]
    detail: str

    def as_dict(self) -> dict[str, object]:
        return {
            "root": str(self.root),
            "ok": self.ok,
            "missing": list(self.missing),
            "weights": list(self.weights),
            "detail": self.detail,
        }


def _is_windows() -> bool:
    return os.name == "nt"


def _require_windows() -> None:
    if not _is_windows():
        raise SpeechUnavailableError("GPT-SoVITS 安装包只支持 Windows（runtime 内含 python.exe）")


def _emit(
    progress: ProgressCallback | None,
    stage: str,
    percent: float | None,
    detail: str,
) -> None:
    if progress is None:
        return
    progress(stage, percent, detail)


def _check_cancel(cancel: CancelCheck | None) -> None:
    """轮询取消标记；``cancel()`` 返回真或抛 ``KeyboardInterrupt`` 都视为取消。"""
    if cancel is None:
        return
    try:
        flagged = cancel()
    except KeyboardInterrupt as exc:
        raise InstallCancelled("安装已取消") from exc
    if flagged:
        raise InstallCancelled("安装已取消")


def _downloads_dir(hub: Path) -> Path:
    return hub / ".downloads"


def _archive_spec(variant: str) -> tuple[str, str]:
    """变体 → (URL, 文件名)。"""
    if normalize_variant(variant) == "nvidia50":
        return V5_NVIDIA50_URL, "GPT-SoVITS-v5-20261005nvidia50x0.7z"
    return V5_STANDARD_URL, "GPT-SoVITS-v5-20261005.7z"


def download_file(
    url: str,
    destination: str | Path,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> Path:
    """流式下载；失败或取消时删除半成品文件。测试可直接 monkeypatch 本函数。"""
    import httpx

    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    _check_cancel(cancel)
    _emit(progress, "download", 0.0, f"开始下载 {target.name}")
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(600.0, connect=30.0),
        ) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                total = int(response.headers.get("content-length", 0) or 0)
                downloaded = 0
                with target.open("wb") as handle:
                    for chunk in response.iter_bytes(1024 * 1024):
                        _check_cancel(cancel)
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            percent = min(100.0, round(downloaded / total * 100, 1))
                            _emit(
                                progress,
                                "download",
                                percent,
                                f"下载中 {percent:.1f}% — {target.name}",
                            )
    except httpx.HTTPError as exc:
        target.unlink(missing_ok=True)
        raise SpeechNetworkError(f"下载失败 {url}: {exc}") from exc
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    _emit(progress, "download", 100.0, f"下载完成 {target.name}")
    return target


def extract_7z(
    archive: str | Path,
    destination: str | Path,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> Path:
    """解压 7z（固态压缩下 extractall 比逐文件快得多）。测试可 monkeypatch。"""
    import py7zr

    source = Path(archive)
    target = Path(destination)
    target.mkdir(parents=True, exist_ok=True)
    _check_cancel(cancel)
    _emit(progress, "extract", 0.0, f"开始解压 {source.name}")
    try:
        with py7zr.SevenZipFile(source, mode="r") as handle:
            handle.extractall(path=target)
    except py7zr.exceptions.Bad7zFile as exc:
        raise SpeechError(f"7z 安装包损坏: {source}: {exc}") from exc
    _check_cancel(cancel)
    _emit(progress, "extract", 100.0, "解压完成")
    return target


def _merge_tree(source: Path, destination: Path) -> None:
    """把 ``source`` 下的条目并入 ``destination``（同名目录递归合并）。"""
    destination.mkdir(parents=True, exist_ok=True)
    for item in sorted(source.iterdir(), key=lambda entry: entry.name.lower()):
        target = destination / item.name
        if not target.exists():
            shutil.move(str(item), str(target))
            continue
        if item.is_dir() and target.is_dir():
            _merge_tree(item, target)
            item.rmdir()
            continue
        log.debug("布局修正：保留已有文件 %s", target)


def normalize_layout(
    hub: str | Path,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> None:
    """修正整合包多套一层的目录结构（内层含 ``api.py`` 时把内容摊平）。"""
    container = Path(hub)
    _emit(progress, "normalize", 93.0, "修正目录结构...")
    if not container.is_dir():
        return
    for parent in sorted(container.iterdir(), key=lambda item: item.name.lower()):
        _check_cancel(cancel)
        if not parent.is_dir() or parent.name.startswith(".") or (parent / "api.py").is_file():
            continue
        try:
            children = sorted(parent.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            continue
        nested = [
            child
            for child in children
            if child.is_dir() and not child.name.startswith(".") and (child / "api.py").is_file()
        ]
        if len(nested) != 1:
            continue
        inner = nested[0]
        _merge_tree(inner, parent)
        try:
            inner.rmdir()
        except OSError:
            pass


def verify(root: str | Path) -> VerifyReport:
    """校验 V5 关键文件与权重文件大小。"""
    path = Path(root).expanduser()
    missing: list[str] = []

    for relative in (Path("api.py"), V5_MODELS_MODULE):
        if not (path / relative).is_file():
            missing.append(relative.as_posix())

    present_weights: list[str] = []
    for name, relative in (("v5turbo", V5_TURBO_WEIGHT), ("v5dev", V5_DEV_WEIGHT)):
        target = path / relative
        if not target.is_file():
            continue
        if target.stat().st_size < MIN_WEIGHT_BYTES:
            missing.append(f"{relative.as_posix()}（文件过小，疑似下载中断）")
            continue
        present_weights.append(name)

    gpt = path / V5_GPT_WEIGHT
    if not gpt.is_file():
        missing.append(V5_GPT_WEIGHT.as_posix())
    elif gpt.stat().st_size < MIN_WEIGHT_BYTES:
        missing.append(f"{V5_GPT_WEIGHT.as_posix()}（文件过小，疑似下载中断）")
    else:
        present_weights.append("gpt")

    if not any(name in present_weights for name in ("v5turbo", "v5dev")):
        if not any(item.startswith(V5_TURBO_WEIGHT.as_posix()) for item in missing):
            missing.append(f"{V5_TURBO_WEIGHT.as_posix()} 或 {V5_DEV_WEIGHT.as_posix()}")

    ok = not missing
    detail = "V5 安装校验通过" if ok else "缺少: " + "；".join(missing)
    return VerifyReport(
        root=path,
        ok=ok,
        missing=tuple(missing),
        weights=tuple(present_weights),
        detail=detail,
    )


def _locate_installed_root(hub: Path, archive: Path) -> Installation | None:
    preferred = hub / archive.stem
    install = inspect_root(preferred)
    if install is not None:
        return install
    return find_best(hub)


def install(
    variant: str = "standard",
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
    hub: str | Path | None = None,
) -> Installation:
    """下载 7z → 解压 → 修正布局 → 校验 V5，返回安装快照（不写配置）。"""
    _require_windows()
    container = Path(hub).expanduser() if hub is not None else default_hub()
    selected = normalize_variant(variant)
    url, filename = _archive_spec(selected)
    container.mkdir(parents=True, exist_ok=True)
    archive = _downloads_dir(container) / filename
    tmp_root = Path(tempfile.mkdtemp(prefix=".install-", dir=str(container)))

    def _scaled(stage: str, percent: float | None, detail: str) -> None:
        if stage == "download" and percent is not None:
            _emit(progress, stage, percent * 0.8, detail)
        elif stage == "extract" and percent is not None:
            _emit(progress, stage, 80.0 + percent * 0.12, detail)
        else:
            _emit(progress, stage, percent, detail)

    try:
        _check_cancel(cancel)
        download_file(url, archive, progress=_scaled, cancel=cancel)
        _check_cancel(cancel)
        extract_7z(archive, tmp_root, progress=_scaled, cancel=cancel)
        _check_cancel(cancel)
        _merge_tree(tmp_root, container)
        normalize_layout(container, progress=progress, cancel=cancel)
        _check_cancel(cancel)

        install_root = _locate_installed_root(container, archive)
        if install_root is None:
            raise SpeechError(f"解压后未找到含 api.py 的 GPT-SoVITS 安装目录: {container}")
        _emit(progress, "verify", 97.0, "校验 V5 安装...")
        report = verify(install_root.root)
        if not report.ok:
            raise SpeechConfigError(f"V5 安装校验失败：{report.detail}")
        _emit(progress, "complete", 100.0, "V5 全量包安装完成")
        return install_root
    except BaseException:
        _emit(progress, "error", None, "安装失败，已清理临时目录")
        raise
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _safe_zip_target(root: Path, member_name: str) -> Path:
    """把 zip 成员名解析到安装根内；拒绝绝对路径、``..`` 与盘符。"""
    normalized = str(member_name or "").replace("\\", "/")
    pure = PurePosixPath(normalized)
    if (
        pure.is_absolute()
        or ".." in pure.parts
        or (pure.parts and str(pure.parts[0]).endswith(":"))
    ):
        raise SpeechError(f"增量包包含非法路径: {member_name}")

    root_resolved = root.resolve()
    target = (root / Path(*pure.parts)).resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise SpeechError(f"增量包路径越界: {member_name}")
    return target


def _is_symlink_member(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def _backup_zip_targets(
    root: Path,
    archive: zipfile.ZipFile,
) -> tuple[Path, list[Path], list[Path]]:
    """备份将被覆盖的文件，记录本次新增文件，供失败回滚。"""
    backup_dir = root / BACKUP_DIR_NAME
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True)

    overwritten: list[Path] = []
    created: list[Path] = []
    for info in archive.infolist():
        if info.is_dir() or _is_symlink_member(info):
            continue
        target = _safe_zip_target(root, info.filename)
        try:
            relative = target.relative_to(root.resolve())
        except ValueError:
            relative = Path(info.filename)
        if target.exists():
            destination = backup_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, destination)
            overwritten.append(relative)
        else:
            created.append(target)
    return backup_dir, overwritten, created


def _rollback_upgrade(
    root: Path,
    backup_dir: Path,
    overwritten: list[Path],
    created: list[Path],
) -> None:
    root_resolved = root.resolve()
    for relative in overwritten:
        source = backup_dir / relative
        destination = root_resolved / relative
        if source.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    for path in reversed(created):
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


def extract_zip_over(
    archive: str | Path,
    root: str | Path,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
) -> tuple[Path, list[Path], list[Path]]:
    """安全地把增量 zip 覆盖到安装根，返回 (备份目录, 被覆盖文件, 新增文件)。"""
    target_root = Path(root)
    source = Path(archive)
    with zipfile.ZipFile(source, "r") as handle:
        backup_dir, overwritten, created = _backup_zip_targets(target_root, handle)
        members = [
            info
            for info in handle.infolist()
            if not info.is_dir() and not _is_symlink_member(info)
        ]
        total_bytes = sum(info.file_size for info in members) or 1
        copied_bytes = 0
        try:
            for info in members:
                _check_cancel(cancel)
                target = _safe_zip_target(target_root, info.filename)
                target.parent.mkdir(parents=True, exist_ok=True)
                with handle.open(info, "r") as reader, target.open("wb") as writer:
                    while True:
                        _check_cancel(cancel)
                        chunk = reader.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        writer.write(chunk)
                        copied_bytes += len(chunk)
                        if progress is not None:
                            percent = min(99.0, 80.0 + copied_bytes / total_bytes * 17.0)
                            _emit(
                                progress,
                                "extract",
                                percent,
                                f"解压 {info.filename}（{percent:.0f}%）",
                            )
        except BaseException:
            _rollback_upgrade(target_root, backup_dir, overwritten, created)
            raise
    return backup_dir, overwritten, created


def _resolve_installation(
    root: str | Path | None,
    hub: str | Path | None,
) -> Installation | None:
    """配置的 root 既可能是安装根，也可能是 tts-hub 容器。"""
    if root:
        install = find_for_root(root)
        if install is not None:
            return install
        install = find_best(root)
        if install is not None:
            return install
    container = Path(hub).expanduser() if hub is not None else default_hub()
    return find_best(container)


def upgrade(
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelCheck | None = None,
    hub: str | Path | None = None,
    root: str | Path | None = None,
) -> Installation:
    """下载 V5 增量 zip → 备份 → 解压 → 校验；任一步失败回滚到备份。"""
    _require_windows()
    install = _resolve_installation(root, hub)
    if install is None:
        raise SpeechConfigError("未检测到可升级的 GPT-SoVITS 安装：请先执行 gpt-sovits install")
    if install.kind == "v5":
        raise SpeechConfigError("当前安装已是 V5，无需增量升级")

    container = Path(hub).expanduser() if hub is not None else install.root.parent
    archive = _downloads_dir(container) / V5_UPDATE_ARCHIVE

    def _scaled(stage: str, percent: float | None, detail: str) -> None:
        if stage == "download" and percent is not None:
            _emit(progress, stage, percent * 0.8, detail)
        else:
            _emit(progress, stage, percent, detail)

    try:
        _check_cancel(cancel)
        download_file(V5_UPDATE_URL, archive, progress=_scaled, cancel=cancel)
        _check_cancel(cancel)
        backup_dir, overwritten, created = extract_zip_over(
            archive, install.root, progress=progress, cancel=cancel
        )
        try:
            _emit(progress, "verify", 98.0, "校验 V5 安装...")
            report = verify(install.root)
            if not report.ok:
                raise SpeechConfigError(f"V5 增量升级校验失败：{report.detail}")
        except BaseException:
            _rollback_upgrade(install.root, backup_dir, overwritten, created)
            shutil.rmtree(backup_dir, ignore_errors=True)
            raise
        shutil.rmtree(backup_dir, ignore_errors=True)
    except BaseException:
        _emit(progress, "error", None, "升级失败，已回滚")
        raise

    updated = inspect_root(install.root)
    if updated is None:
        raise SpeechError(f"升级后安装根不可用: {install.root}")
    _emit(progress, "complete", 100.0, "V5 增量升级完成")
    return updated


def remove(root: str | Path, *, yes: bool = False) -> None:
    """删除安装根（需要 ``yes=True``）；绝不触碰配置里的参考音路径。"""
    if not yes:
        raise SpeechConfigError("删除 GPT-SoVITS 安装需要 --yes 确认")
    target = Path(root).expanduser().resolve()
    if not target.is_dir():
        raise SpeechConfigError(f"安装目录不存在: {target}")
    if not (target / "api.py").is_file():
        raise SpeechConfigError(f"目标不是 GPT-SoVITS 安装根（缺少 api.py）: {target}")
    if target == Path(target.anchor) or target == Path.home().resolve():
        raise SpeechConfigError(f"拒绝删除危险路径: {target}")
    if target == default_home():
        raise SpeechConfigError(f"拒绝删除 Liorium 配置根: {target}")
    shutil.rmtree(target)
    log.info("已删除 GPT-SoVITS 安装: %s", target)


__all__ = [
    "BACKUP_DIR_NAME",
    "InstallCancelled",
    "MIN_WEIGHT_BYTES",
    "ProgressCallback",
    "V5_NVIDIA50_URL",
    "V5_STANDARD_URL",
    "V5_UPDATE_ARCHIVE",
    "V5_UPDATE_URL",
    "VerifyReport",
    "download_file",
    "extract_7z",
    "extract_zip_over",
    "install",
    "normalize_layout",
    "remove",
    "upgrade",
    "verify",
]
