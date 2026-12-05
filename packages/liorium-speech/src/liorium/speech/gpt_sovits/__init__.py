"""GPT-SoVITS 安装发现、安装器、服务管理与 CLI。"""

from __future__ import annotations

from .discovery import (
    Installation,
    default_home,
    default_hub,
    discover,
    find_best,
    find_for_root,
    inspect_root,
    normalize_model,
    normalize_variant,
    v5_weight_paths,
)

__all__ = [
    "Installation",
    "default_home",
    "default_hub",
    "discover",
    "find_best",
    "find_for_root",
    "inspect_root",
    "normalize_model",
    "normalize_variant",
    "v5_weight_paths",
]
