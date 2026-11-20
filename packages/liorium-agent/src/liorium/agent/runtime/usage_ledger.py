"""按 Agent 持久化的 token 用量账本（``inbox_dir/usage.json``）。

只记录 provider 上报的用量（经 :func:`liorium.agent.runtime.usage.normalize_usage`
归一化），**绝不本地估算**。写入用临时文件 + 原子替换；文件缺失或损坏时退回空账本，
不影响 Agent 启动。
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from liorium.core.log import get_logger

from .usage import Usage

log = get_logger("liorium.agent.usage")

_VERSION = 1
_FILE_NAME = "usage.json"


@dataclass(frozen=True, slots=True)
class UsageTotals:
    """一个 Agent 生命周期内的累计用量（``context_tokens`` 是最近一次调用的占用）。"""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    context_tokens: int = 0
    updated_at: str = ""

    def plus(self, usage: Usage, *, at: str = "") -> "UsageTotals":
        """累加一次调用；``context_tokens`` 只保留最近一次的值。"""
        return replace(
            self,
            calls=self.calls + 1,
            input_tokens=self.input_tokens + usage.input_tokens,
            output_tokens=self.output_tokens + usage.output_tokens,
            cache_read_tokens=self.cache_read_tokens + usage.cache_read_tokens,
            cache_creation_tokens=self.cache_creation_tokens + usage.cache_creation_tokens,
            reasoning_tokens=self.reasoning_tokens + usage.reasoning_tokens,
            total_tokens=self.total_tokens + usage.total_tokens,
            context_tokens=usage.context_tokens,
            updated_at=at or _now(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "context_tokens": self.context_tokens,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "UsageTotals":
        """从磁盘 JSON 恢复；非 dict / 非法字段一律按 0，绝不因账本损坏拒绝启动。"""
        if not isinstance(raw, dict):
            return cls()
        fields = {
            "calls": _count(raw.get("calls")),
            "input_tokens": _count(raw.get("input_tokens")),
            "output_tokens": _count(raw.get("output_tokens")),
            "cache_read_tokens": _count(raw.get("cache_read_tokens")),
            "cache_creation_tokens": _count(raw.get("cache_creation_tokens")),
            "reasoning_tokens": _count(raw.get("reasoning_tokens")),
            "total_tokens": _count(raw.get("total_tokens")),
            "context_tokens": _count(raw.get("context_tokens")),
            "updated_at": str(raw.get("updated_at") or ""),
        }
        return cls(**fields)


class UsageLedger:
    """一个 Agent 的用量账本；``record()`` 只改内存，``flush()`` 落盘。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._totals = UsageTotals()
        self._context_stale = False
        self._read()
        self._dirty = False
        self._lock = asyncio.Lock()

    @property
    def totals(self) -> UsageTotals:
        return self._totals

    @property
    def context_stale(self) -> bool:
        """压缩后尚未发生新的主模型调用：``totals.context_tokens`` 不可展示。"""
        return self._context_stale

    def mark_context_stale(self) -> None:
        """压缩成功时调用；下一次 :meth:`record` 会自动清除。"""
        self._context_stale = True
        self._dirty = True

    def record(self, usage: Usage | None) -> None:
        """记录一次 provider 上报的调用；零用量或 ``None`` 不计入。"""
        if usage is None:
            return
        if (
            usage.input_tokens <= 0
            and usage.output_tokens <= 0
            and usage.total_tokens <= 0
        ):
            return
        self._totals = self._totals.plus(usage)
        self._context_stale = False
        self._dirty = True

    async def flush(self) -> None:
        """把当前累计写盘；失败时保留 dirty，下次继续尝试。"""
        async with self._lock:
            if not self._dirty:
                return
            payload = {
                "version": _VERSION,
                **self._totals.to_dict(),
                "context_stale": self._context_stale,
            }
            self._dirty = False
            try:
                await asyncio.to_thread(_write_atomic, self.path, payload)
            except OSError:
                self._dirty = True
                raise

    async def reset(self) -> None:
        """清空累计并立即落盘（``/usage reset``）。"""
        async with self._lock:
            self._totals = UsageTotals(updated_at=_now())
            self._context_stale = False
            self._dirty = False
            await asyncio.to_thread(
                _write_atomic,
                self.path,
                {
                    "version": _VERSION,
                    **self._totals.to_dict(),
                    "context_stale": False,
                },
            )

    # -- 内部 -----------------------------------------------------------

    def _read(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as exc:
            log.warning("用量账本读取失败（按空账本继续）: %s: %s", self.path, exc)
            return
        if not isinstance(raw, dict):
            log.warning("用量账本不是 JSON 对象（按空账本继续）: %s", self.path)
            return
        version = raw.get("version")
        if version not in (None, _VERSION):
            log.warning("用量账本版本未知（按空账本继续）: %s version=%s", self.path, version)
            return
        self._totals = UsageTotals.from_dict(raw)
        self._context_stale = bool(raw.get("context_stale", False))


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


__all__ = ["UsageLedger", "UsageTotals"]
