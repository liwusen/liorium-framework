"""Python 解释器解析（OMP 式顺序 + 探测 + 缓存）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from liorium.core.errors import ConfigError


def _candidate_from_prefix(prefix: str) -> Path | None:
    if not prefix:
        return None
    root = Path(prefix)
    candidates = (
        (root / "Scripts" / "python.exe", root / "python.exe")
        if os.name == "nt"
        else (root / "bin" / "python", root / "bin" / "python3")
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _candidates(workspace_root: Path, cwd: Path | None, explicit: str | None) -> list[Path]:
    out: list[Path] = []
    if explicit:
        out.append(Path(explicit))
        return out
    for prefix in (os.environ.get("VIRTUAL_ENV"), os.environ.get("CONDA_PREFIX")):
        found = _candidate_from_prefix(prefix or "")
        if found is not None:
            out.append(found)
    for base in (cwd, workspace_root):
        if base is None:
            continue
        for name in (".venv", "venv"):
            found = _candidate_from_prefix(str(Path(base) / name))
            if found is not None:
                out.append(found)
    out.append(Path(sys.executable))
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            out.append(Path(found))
    # 去重但保持顺序
    seen: set[str] = set()
    unique: list[Path] = []
    for item in out:
        key = str(item)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _probe(candidate: Path) -> bool:
    try:
        completed = subprocess.run(
            [str(candidate), "-c", "import sys; sys.exit(0)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


@lru_cache(maxsize=32)
def _resolve_cached(
    workspace_root: str, cwd: str, explicit: str | None
) -> str:
    candidates = _candidates(Path(workspace_root), Path(cwd) if cwd else None, explicit)
    for candidate in candidates:
        if _probe(candidate):
            return str(candidate)
    if explicit:
        raise ConfigError(f"LIORIUM_PYTHON/{explicit!r} 不是可用的 Python 解释器")
    raise ConfigError(
        "找不到可用的 Python 解释器（试过 VIRTUAL_ENV / CONDA_PREFIX / .venv / venv / "
        "sys.executable / PATH）；可用 LIORIUM_PYTHON 显式指定"
    )


def resolve_python(
    workspace_root: Path,
    *,
    cwd: Path | None = None,
    explicit: str | None = None,
) -> str:
    """解析并探测解释器；结果按 ``(workspace, cwd, explicit)`` 缓存。"""
    return _resolve_cached(
        str(Path(workspace_root).resolve()),
        str(Path(cwd).resolve()) if cwd is not None else "",
        explicit,
    )


__all__ = ["resolve_python"]
