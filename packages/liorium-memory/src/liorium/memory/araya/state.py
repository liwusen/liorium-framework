"""Araya 维护状态：schema、默认值、崩溃恢复与原子落盘。

状态全部存在 realm state 的 ``maintenance`` 键下（``JsonStateStore``），不放进
``MemoryConfig``（profile 只保留总开关 ``maintenance_enabled``）。
"""

from __future__ import annotations

import asyncio
import copy
import math
import time
from typing import Any

STATE_KEY = "maintenance"
DEFAULT_IDLE_MINUTES = 30.0


class MaintenanceStateError(ValueError):
    """维护状态 / 设置值非法。"""


def validate_idle_minutes(value: Any) -> float:
    """校验 ``idle_minutes``：必须为有限正数（拒绝 bool / NaN / inf / <=0）。"""
    if isinstance(value, bool) or value is None:
        raise MaintenanceStateError("idle_minutes 必须是大于 0 的有限数值")
    try:
        minutes = float(value)
    except (TypeError, ValueError) as exc:
        raise MaintenanceStateError("idle_minutes 必须是大于 0 的有限数值") from exc
    if not math.isfinite(minutes) or minutes <= 0:
        raise MaintenanceStateError("idle_minutes 必须是大于 0 的有限数值")
    return minutes


def _ts(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number) or number < 0:
        return float(default)
    return number


def _int(value: Any, default: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return int(default)
    return number if number >= 0 else int(default)


def _dict_or_none(value: Any) -> dict[str, Any] | None:
    return copy.deepcopy(value) if isinstance(value, dict) else None


def default_maintenance_state(now: float | None = None) -> dict[str, Any]:
    """首次创建时的维护状态。"""
    stamp = time.time() if now is None else float(now)
    return {
        "idle_minutes": DEFAULT_IDLE_MINUTES,
        "last_user_activity_ts": stamp,
        "last_trigger_ts": 0.0,
        "watermark_ts": 0.0,
        "last_run_status": "idle",
        "last_error": "",
        "last_run": None,
        "pending_trigger": None,
        "run_seq": 0,
        "user_turn_active": False,
        "current_run": None,
    }


def normalize_maintenance_state(
    raw: Any,
    *,
    now: float | None = None,
    recover_running: bool = True,
) -> dict[str, Any]:
    """把磁盘上的状态归一化成当前 schema，并恢复上次崩溃遗留的 ``running``。

    - 缺失字段补默认；缺失 ``last_user_activity_ts`` 时用 ``now``（避免升级后立刻触发）；
    - ``last_run_status == "running"``：改为 ``error``，``last_error="interrupted by restart"``，
      清掉 ``current_run``，不修改水位；
    - 用户回合活跃标记不跨进程保留。
    """
    stamp = time.time() if now is None else float(now)
    source = raw if isinstance(raw, dict) else {}
    fresh = not source
    data: dict[str, Any] = default_maintenance_state(stamp)
    data["last_user_activity_ts"] = stamp if fresh or "last_user_activity_ts" not in source else _ts(
        source.get("last_user_activity_ts"), stamp
    )
    try:
        data["idle_minutes"] = validate_idle_minutes(
            source.get("idle_minutes", DEFAULT_IDLE_MINUTES)
        )
    except MaintenanceStateError:
        data["idle_minutes"] = DEFAULT_IDLE_MINUTES
    data["last_trigger_ts"] = _ts(source.get("last_trigger_ts"))
    data["watermark_ts"] = _ts(source.get("watermark_ts"))
    data["last_run_status"] = str(source.get("last_run_status") or "idle")
    data["last_error"] = str(source.get("last_error") or "")
    data["last_run"] = _dict_or_none(source.get("last_run"))
    data["pending_trigger"] = _dict_or_none(source.get("pending_trigger"))
    data["run_seq"] = _int(source.get("run_seq"))
    data["user_turn_active"] = False
    data["current_run"] = _dict_or_none(source.get("current_run"))

    if recover_running and data["last_run_status"] == "running":
        data["last_run_status"] = "error"
        data["last_error"] = "interrupted by restart"
        current = data.get("current_run")
        if isinstance(current, dict):
            recovered = dict(current)
            recovered["status"] = "error"
            recovered["error"] = "interrupted by restart"
            recovered["ended_at"] = stamp
            data["last_run"] = recovered
        elif isinstance(data.get("last_run"), dict):
            data["last_run"]["status"] = "error"
            data["last_run"]["error"] = "interrupted by restart"
            data["last_run"].setdefault("ended_at", stamp)
        data["current_run"] = None
    return data


class MaintenanceState:
    """``ctx.state["maintenance"]`` 的串行读写封装（asyncio.Lock + JsonStateStore）。"""

    def __init__(self, state_store: Any) -> None:
        self._store = state_store
        self._lock = asyncio.Lock()
        self._data: dict[str, Any] | None = None

    @property
    def store(self) -> Any:
        return self._store

    async def _ensure_locked(self) -> dict[str, Any]:
        if self._data is None:
            raw = await self._store.get(STATE_KEY, None)
            self._data = normalize_maintenance_state(raw)
        return self._data

    async def _persist_locked(self) -> None:
        assert self._data is not None
        await self._store.set(STATE_KEY, copy.deepcopy(self._data))
        flush = getattr(self._store, "flush", None)
        if callable(flush):
            flush()

    async def load(self, now: float | None = None) -> dict[str, Any]:
        """从 realm state 读入并归一化；总是写回规范化后的状态。"""
        stamp = time.time() if now is None else float(now)
        async with self._lock:
            raw = await self._store.get(STATE_KEY, None)
            self._data = normalize_maintenance_state(raw, now=stamp)
            await self._persist_locked()
            return copy.deepcopy(self._data)

    async def snapshot(self) -> dict[str, Any]:
        async with self._lock:
            data = await self._ensure_locked()
            return copy.deepcopy(data)

    async def update(self, **changes: Any) -> dict[str, Any]:
        if "idle_minutes" in changes:
            changes["idle_minutes"] = validate_idle_minutes(changes["idle_minutes"])
        async with self._lock:
            data = await self._ensure_locked()
            data = copy.deepcopy(data)
            data.update(changes)
            self._data = data
            await self._persist_locked()
            return copy.deepcopy(data)

    async def take_pending(self) -> dict[str, Any] | None:
        """原子取出并清空待运行触发（供单飞 worker 合并使用）。"""
        async with self._lock:
            data = await self._ensure_locked()
            pending = data.get("pending_trigger")
            if not isinstance(pending, dict):
                return None
            self._data = copy.deepcopy(data)
            self._data["pending_trigger"] = None
            await self._persist_locked()
            return copy.deepcopy(pending)


__all__ = [
    "DEFAULT_IDLE_MINUTES",
    "STATE_KEY",
    "MaintenanceState",
    "MaintenanceStateError",
    "default_maintenance_state",
    "normalize_maintenance_state",
    "validate_idle_minutes",
]
