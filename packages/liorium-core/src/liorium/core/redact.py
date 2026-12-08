"""把配置 / 运行时快照收敛成可展示 JSON，并遮掉明显的秘密字段。

只用于 Monitor 一类**受信但仍需防误展示**的只读视图：不做加密，不替代鉴权。
未知对象不 ``str()``（``repr`` 可能带 token），统一变成类型占位符。
"""

from __future__ import annotations

import dataclasses
import enum
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = ["redact_secrets"]

_SECRET_KEYS = {
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "apikey",
    "secret",
    "client_secret",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "private_key",
}
_SECRET_SUFFIXES = ("_token", "_secret", "_password", "_passwd", "_api_key", "_private_key")
_KEY_NORMALIZER = re.compile(r"[^a-z0-9]+")
_MAX_DEPTH = 8
_MAX_STRING = 4000


def _is_secret_key(key: str) -> bool:
    normalized = _KEY_NORMALIZER.sub("_", key.strip().lower()).strip("_")
    return normalized in _SECRET_KEYS or normalized.endswith(_SECRET_SUFFIXES)


def redact_secrets(value: Any, *, key: str = "", _depth: int = 0) -> Any:
    """递归返回 JSON 友好结构；键名像密码/token 的值替换为 ``"***"``。"""
    if key and _is_secret_key(key):
        return "***"
    if _depth >= _MAX_DEPTH:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= _MAX_STRING else value[:_MAX_STRING] + "…"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes:{len(value)}>"
    if isinstance(value, enum.Enum):
        return redact_secrets(value.value, _depth=_depth + 1)
    if isinstance(value, Path):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return redact_secrets(dataclasses.asdict(value), _depth=_depth + 1)
    if isinstance(value, Mapping):
        return {
            str(item_key): redact_secrets(
                item_value, key=str(item_key), _depth=_depth + 1
            )
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_secrets(item, _depth=_depth + 1) for item in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return redact_secrets(dump(mode="json"), _depth=_depth + 1)
        except Exception:  # noqa: BLE001 - 值只用于展示，失败退回类型名
            pass
    return f"<{type(value).__name__}>"
