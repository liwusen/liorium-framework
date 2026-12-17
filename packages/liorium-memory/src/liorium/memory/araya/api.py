"""Araya execute 模块 API（``araya`` 白名单）。

方法：``status`` / ``changes`` / ``runs`` / ``log`` / ``trigger`` / ``configure``。
总开关只来自 profile；``configure`` 不允许修改 ``enabled``。
"""

from __future__ import annotations

import re
import time
from typing import Any, TYPE_CHECKING

from .state import MaintenanceStateError
from .tools import query_changes

if TYPE_CHECKING:  # pragma: no cover - 仅类型
    from ..realm import MemoryRealm
    from .runner import ArayaMaintainer

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")


class ArayaAPI:
    """通过 ``ExecuteModuleRegistry`` 暴露给模型的白名单接口。"""

    def __init__(self, realm: "MemoryRealm", maintainer: "ArayaMaintainer") -> None:
        self.realm = realm
        self.maintainer = maintainer

    async def status(self) -> dict[str, Any]:
        snap = await self.maintainer.state.snapshot()
        now = time.time()
        current = snap.get("current_run")
        if not isinstance(current, dict):
            current = {}
        run_id = self.maintainer.current_run_id or (
            str(current.get("run_id")) if current.get("run_id") else None
        )
        running = bool(self.maintainer.is_running or current)
        last_activity = float(snap.get("last_user_activity_ts") or 0.0)
        idle_seconds = 0.0 if snap.get("user_turn_active") else max(0.0, now - last_activity)
        return {
            "enabled": bool(getattr(self.realm.config, "maintenance_enabled", False)),
            "running": running,
            "run_id": run_id,
            "idle_minutes": float(snap.get("idle_minutes") or 30.0),
            "idle_seconds": idle_seconds,
            "watermark_ts": float(snap.get("watermark_ts") or 0.0),
            "pending_trigger": snap.get("pending_trigger"),
            "last_run": snap.get("last_run"),
            "last_error": str(snap.get("last_error") or ""),
        }

    async def changes(
        self,
        since_ts: float | None = None,
        scope: str = "/",
        tags: str = "",
        include_entities: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        snap = await self.maintainer.state.snapshot()
        since = float(snap.get("watermark_ts") or 0.0) if since_ts is None else float(since_ts)
        store = self.realm.store
        if store is None:
            raise RuntimeError("MemoryRealm 没有启动，记忆 store 不可用")
        return query_changes(
            store,
            since_ts=since,
            scope=scope or "/",
            tags=tags,
            include_entities=bool(include_entities),
            limit=limit,
            offset=offset,
            exclude_araya=True,
            maximum=500,
        )

    async def runs(self, limit: int = 10) -> list[dict[str, Any]]:
        store = self.realm.store
        if store is None:
            raise RuntimeError("MemoryRealm 没有启动，记忆 store 不可用")
        if store.node("/araya/log") is None:
            return []
        try:
            page_limit = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            page_limit = 10
        nodes = store.children("/araya/log", limit=None)
        files = [
            node
            for node in nodes
            if node.kind == "file" and node.name.endswith(".md")
        ]
        files.sort(key=lambda node: node.name, reverse=True)
        result: list[dict[str, Any]] = []
        for node in files[:page_limit]:
            result.append(
                {
                    "run_id": node.name[:-3],
                    "path": node.path,
                    "updated_at": node.updated_at,
                    "description": node.description,
                }
            )
        return result

    async def log(self, run_id: str | None = None) -> dict[str, Any]:
        store = self.realm.store
        if store is None:
            raise RuntimeError("MemoryRealm 没有启动，记忆 store 不可用")
        ident = str(run_id).strip() if run_id is not None else ""
        if not ident:
            recent = await self.runs(limit=1)
            if not recent:
                raise FileNotFoundError("没有运行日志")
            ident = str(recent[0]["run_id"])
        if not _RUN_ID_RE.fullmatch(ident):
            raise ValueError(f"非法 run_id: {run_id!r}")
        path = f"/araya/log/{ident}.md"
        entry = store.read(path)
        return {
            "run_id": ident,
            "path": path,
            "content": entry.text or "",
            "updated_at": entry.updated_at,
        }

    async def trigger(self, reason: str = "manual") -> dict[str, Any]:
        if not bool(getattr(self.realm.config, "maintenance_enabled", False)):
            raise RuntimeError("maintenance disabled in profile")
        return await self.maintainer.trigger(reason)

    async def configure(
        self,
        idle_minutes: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if kwargs:
            name = next(iter(kwargs))
            raise ValueError(
                f"未知配置参数 {name!r}：configure 只支持 idle_minutes；"
                "maintenance 总开关由 profile 控制"
            )
        if idle_minutes is None:
            snap = await self.maintainer.state.snapshot()
            return {"status": "ok", "idle_minutes": float(snap.get("idle_minutes") or 30.0)}
        try:
            minutes = await self.maintainer.configure(idle_minutes)
        except MaintenanceStateError as exc:
            raise ValueError(str(exc)) from exc
        return {"status": "ok", "idle_minutes": minutes}


__all__ = ["ArayaAPI"]
