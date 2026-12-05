"""GPT-SoVITS 安装发现与 V5 权重解析。

只做磁盘布局判断：不 import torch、不启动服务，供 CLI 状态、TTS provider 与安装器复用。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ..errors import SpeechConfigError

#: V5 相对安装根的关键文件
V5_MODELS_MODULE = Path("GPT_SoVITS/module/models_v5.py")
V5_TURBO_WEIGHT = Path("GPT_SoVITS/pretrained_models/gsv-v5-pretrained/s2Gv5turbo.pth")
V5_DEV_WEIGHT = Path("GPT_SoVITS/pretrained_models/gsv-v5-pretrained/s2Gv5dev.pth")
V5_GPT_WEIGHT = Path("GPT_SoVITS/pretrained_models/s1v3.ckpt")

#: 安装种类，排序即优先级
KIND_V5 = "v5"
KIND_INCOMPLETE = "v5-incomplete"
KIND_LEGACY = "legacy"
KIND_RANK = {KIND_V5: 2, KIND_INCOMPLETE: 1, KIND_LEGACY: 0}

VARIANT_STANDARD = "standard"
VARIANT_NVIDIA50 = "nvidia50"


def normalize_model(value: str | None) -> str:
    """底模名归一化：只有 ``v5dev`` 是特例，其余都按 ``v5turbo``。"""
    return "v5dev" if str(value or "").strip().lower() == "v5dev" else "v5turbo"


def normalize_variant(value: str | None) -> str:
    """变体名归一化：``nvidia50`` / ``standard``。"""
    if str(value or "").strip().lower() == VARIANT_NVIDIA50:
        return VARIANT_NVIDIA50
    return VARIANT_STANDARD


def default_home() -> Path:
    """``$LIORIUM_HOME``（默认 ``~/.liorium``）。"""
    raw = os.environ.get("LIORIUM_HOME") or "~/.liorium"
    return Path(raw).expanduser().resolve()


def default_hub() -> Path:
    """默认安装容器目录：``<home>/components/tts-hub``。"""
    return default_home() / "components" / "tts-hub"


@dataclass(frozen=True)
class Installation:
    """一套 GPT-SoVITS 安装的只读快照。"""

    root: Path
    variant: str
    kind: str
    weights: tuple[str, ...]
    valid: bool
    detail: str = ""

    @property
    def is_v5(self) -> bool:
        """是否为完整 V5 安装（代码 + 至少一个 SoVITS 权重 + GPT 权重）。"""
        return self.kind == KIND_V5

    @property
    def available_models(self) -> tuple[str, ...]:
        """可用 V5 SoVITS 底模名（``v5turbo`` / ``v5dev``）。"""
        names = (("v5turbo", V5_TURBO_WEIGHT), ("v5dev", V5_DEV_WEIGHT))
        return tuple(name for name, relative in names if relative.as_posix() in self.weights)

    @property
    def gpt_weight(self) -> Path | None:
        """GPT 权重绝对路径；缺失返回 None。"""
        path = self.root / V5_GPT_WEIGHT
        return path if path.is_file() else None

    def as_dict(self) -> dict[str, object]:
        """CLI / HTTP 状态用的可 JSON 序列化视图。"""
        return {
            "root": str(self.root),
            "variant": self.variant,
            "kind": self.kind,
            "weights": list(self.weights),
            "available_models": list(self.available_models),
            "valid": self.valid,
            "detail": self.detail,
        }


def _weight_files() -> tuple[tuple[str, Path], ...]:
    return (
        ("v5turbo", V5_TURBO_WEIGHT),
        ("v5dev", V5_DEV_WEIGHT),
        ("gpt", V5_GPT_WEIGHT),
    )


def inspect_root(root: str | Path) -> Installation | None:
    """检查一个目录是否是 GPT-SoVITS 安装根；不是（无 ``api.py``）返回 None。"""
    path = Path(root).expanduser()
    if not path.is_dir() or not (path / "api.py").is_file():
        return None

    present: list[str] = []
    for _name, relative in _weight_files():
        if (path / relative).is_file():
            present.append(relative.as_posix())
    weights = tuple(present)
    has_v5_code = (path / V5_MODELS_MODULE).is_file()
    has_sovits = V5_TURBO_WEIGHT.as_posix() in weights or V5_DEV_WEIGHT.as_posix() in weights
    has_gpt = V5_GPT_WEIGHT.as_posix() in weights

    if has_v5_code and has_sovits and has_gpt:
        kind = KIND_V5
        detail = "V5 完整安装"
    elif has_v5_code:
        kind = KIND_INCOMPLETE
        missing = [name for name, ok in (("SoVITS", has_sovits), ("GPT", has_gpt)) if not ok]
        detail = "V5 代码存在但缺少权重：" + "、".join(missing)
    else:
        kind = KIND_LEGACY
        detail = "旧版安装（无 V5 代码）"

    variant = VARIANT_NVIDIA50 if "nvidia50" in path.name.lower() else VARIANT_STANDARD
    return Installation(
        root=path,
        variant=variant,
        kind=kind,
        weights=weights,
        valid=kind == KIND_V5,
        detail=detail,
    )


def _candidate_dirs(hub: Path) -> list[Path]:
    """容器目录下含 ``api.py`` 的目录；兼容整合包多套一层的旧布局。"""
    found: list[Path] = []
    if not hub.is_dir():
        return found
    for child in sorted(hub.iterdir(), key=lambda item: item.name.lower()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / "api.py").is_file():
            found.append(child)
            continue
        try:
            nested_dirs = sorted(child.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            continue
        for nested in nested_dirs:
            if (
                nested.is_dir()
                and not nested.name.startswith(".")
                and (nested / "api.py").is_file()
            ):
                found.append(nested)
    return found


def _rank(install: Installation) -> tuple[int, int, int, float, str]:
    """越大越优先：V5 > incomplete > legacy；V5 权重多者优先；旧版 Bundle 优先。"""
    try:
        modified = install.root.stat().st_mtime
    except OSError:
        modified = 0.0
    name = install.root.name.lower()
    if install.kind == KIND_V5:
        gpt_rank = 1 if install.gpt_weight is not None else 0
        return (2, gpt_rank, len(install.available_models), modified, name)
    if install.kind == KIND_INCOMPLETE:
        return (1, 0, len(install.available_models), modified, name)
    bundle_rank = 1 if "bundle" in name else 0
    return (0, bundle_rank, 0, modified, name)


def discover(
    hub: str | Path | None = None,
    *,
    extra_roots: Iterable[str | Path] = (),
) -> list[Installation]:
    """扫描安装容器与额外根，按优先级从高到低返回。"""
    container = Path(hub).expanduser() if hub is not None else default_hub()
    roots: list[Path] = []
    # 整合包也可能把内容直接解到容器根（没有版本子目录）。
    if inspect_root(container) is not None:
        roots.append(container)
    roots.extend(_candidate_dirs(container))
    for raw in extra_roots:
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        # 配置里通常直接给安装根；也容忍给容器目录。
        if inspect_root(candidate) is not None:
            roots.append(candidate)
        else:
            roots.extend(_candidate_dirs(candidate))

    unique: dict[Path, Installation] = {}
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        if resolved in unique:
            continue
        install = inspect_root(resolved)
        if install is not None:
            unique[resolved] = install
    return sorted(unique.values(), key=_rank, reverse=True)


def find_best(
    hub: str | Path | None = None,
    *,
    extra_roots: Iterable[str | Path] = (),
) -> Installation | None:
    """优先级最高的安装；没有则 None。"""
    found = discover(hub, extra_roots=extra_roots)
    return found[0] if found else None


def discover_installations(
    hub: str | Path | None = None,
    *,
    extra_roots: Iterable[str | Path] = (),
) -> list[Installation]:
    """``discover`` 的别名，供 doctor / 外部集成使用。"""
    return discover(hub, extra_roots=extra_roots)


def find_for_root(root: str | Path | None) -> Installation | None:
    """把配置里的 ``root`` 解析成安装快照（不是安装根时返回 None）。"""
    if not root:
        return None
    return inspect_root(str(root))


def v5_weight_paths(install: Installation, model: str | None = None) -> tuple[Path, Path]:
    """返回 (SoVITS 权重, GPT 权重) 绝对路径；缺失时给出可操作错误。"""
    selected = normalize_model(model)
    relative = V5_DEV_WEIGHT if selected == "v5dev" else V5_TURBO_WEIGHT
    sovits = install.root / relative
    if not sovits.is_file() and selected == "v5dev":
        selected = "v5turbo"
        sovits = install.root / V5_TURBO_WEIGHT
    if not sovits.is_file():
        raise SpeechConfigError(
            f"V5 SoVITS 权重缺失: {sovits}（请重新执行 gpt-sovits install 或 upgrade）"
        )

    gpt = install.root / V5_GPT_WEIGHT
    if not gpt.is_file():
        raise SpeechConfigError(
            f"V5 GPT 权重缺失: {gpt}（请重新执行 gpt-sovits install 或 upgrade）"
        )
    return sovits, gpt


__all__ = [
    "KIND_INCOMPLETE",
    "KIND_LEGACY",
    "KIND_V5",
    "V5_DEV_WEIGHT",
    "V5_GPT_WEIGHT",
    "V5_MODELS_MODULE",
    "V5_TURBO_WEIGHT",
    "VARIANT_NVIDIA50",
    "VARIANT_STANDARD",
    "Installation",
    "default_home",
    "default_hub",
    "discover",
    "discover_installations",
    "find_best",
    "find_for_root",
    "inspect_root",
    "normalize_model",
    "normalize_variant",
    "v5_weight_paths",
]
