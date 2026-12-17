"""Araya 测试公共装配：真实 RealmContext / JSON state / 注入 SQLite store。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from liorium.agent import RealmContext
from liorium.agent.realm.base import JsonStateStore
from liorium.core.errors import RealmError
from liorium.core_tool.runner.modules import ExecuteModuleRegistry
from liorium.memory import MemoryRealm, SqliteMemoryStore
from liorium.vfs.fs import VirtualFileSystem


def new_registry() -> ExecuteModuleRegistry:
    return ExecuteModuleRegistry()


def _resolver(registry: ExecuteModuleRegistry):
    def resolve(name: str) -> Any:
        if name == "core.execute":
            return registry
        raise RealmError(f"未知测试能力: {name}")

    return resolve


async def start_araya_realm(
    tmp_path: Path,
    *,
    enabled: bool = True,
    chat_model: Any = None,
    registry: ExecuteModuleRegistry | None = None,
    store: SqliteMemoryStore | None = None,
    artifacts: Any = None,
) -> tuple[MemoryRealm, RealmContext, SqliteMemoryStore]:
    """装配一个真实 RealmContext 的 MemoryRealm（标准模式 store 注入）。"""
    if store is None:
        store = SqliteMemoryStore(tmp_path / "memory" / "memory.sqlite")
    config = {
        "vectors": False,
        "extraction": False,
        "maintenance_enabled": enabled,
    }
    realm = MemoryRealm(SimpleNamespace(config=config), store=store)
    state = JsonStateStore(tmp_path / "state" / "memory.json", realm_id="memory")
    state.load()
    chat_factory = (lambda: chat_model) if chat_model is not None else None
    if registry is not None:
        ctx = RealmContext(
            realm_id="memory",
            vfs=VirtualFileSystem(owner_id="memory"),
            state=state,
            config=config,
            agent_id="test-memory",
            inbox_dir=tmp_path,
            workspace_root=tmp_path,
            artifacts=artifacts,
            chat_model_factory=chat_factory,
            requires=("core",),
            capability_resolver=_resolver(registry),
        )
    else:
        ctx = RealmContext(
            realm_id="memory",
            vfs=VirtualFileSystem(owner_id="memory"),
            state=state,
            config=config,
            agent_id="test-memory",
            inbox_dir=tmp_path,
            workspace_root=tmp_path,
            artifacts=artifacts,
            chat_model_factory=chat_factory,
        )
    await realm.start(ctx)
    return realm, ctx, store


async def stop_araya_realm(
    realm: MemoryRealm,
    ctx: RealmContext,
    store: SqliteMemoryStore,
) -> None:
    await realm.stop(ctx)
    await ctx.tasks.cancel_all()
    store.close()


async def wait_for_predicate(
    predicate: Any,
    *,
    timeout: float = 5.0,
    interval: float = 0.01,
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if asyncio.iscoroutine(last):
            last = await last
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"等待条件超时（{timeout}s），最后结果: {last!r}")


async def wait_for_realm_idle(realm: MemoryRealm, *, timeout: float = 5.0) -> dict[str, Any]:
    maintainer = realm._maintainer  # noqa: SLF001 - 测试直接观察运行器

    async def ready() -> dict[str, Any] | None:
        snap = await maintainer.state.snapshot()
        if not maintainer.is_running and snap.get("last_run_status") != "running":
            return snap
        return None

    return await wait_for_predicate(ready, timeout=timeout)
