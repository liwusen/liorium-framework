"""ASR 原生时间戳归一化：Provider 秒/毫秒 → :class:`TranscriptSegment` 的整数毫秒。"""

from __future__ import annotations

from typing import Any


def native_ms(value: Any, label: str) -> int:
    """原生毫秒值 → 整数毫秒；非数字抛 ``ValueError``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是数字（毫秒）: {value!r}")
    return int(round(float(value)))


def seconds_to_ms(value: Any, label: str) -> int:
    """原生秒值 → 整数毫秒；非数字抛 ``ValueError``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是数字（秒）: {value!r}")
    return int(round(float(value) * 1000))
