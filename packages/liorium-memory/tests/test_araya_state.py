"""Araya 状态 / 空闲触发 / 水位 / 失败规则。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from liorium.memory import SqliteMemoryStore
from liorium_testkit import ScriptedChatModel

from araya_helpers import (
    start_araya_realm,
    stop_araya_realm,
    wait_for_predicate,
    wait_for_realm_idle,
)
from liorium.memory.araya import (
    DEFAULT_IDLE_MINUTES,
    MaintenanceStateError,
    default_maintenance_state,
    normalize_maintenance_state,
    validate_idle_minutes,
)


def test_state_defaults_and_running_recovery() -> None:
    base = default_maintenance_state(now=100.0)
    assert base["idle_minutes"] == DEFAULT_IDLE_MINUTES
    assert base["last_user_activity_ts"] == 100.0
    assert base["watermark_ts"] == 0.0
    assert base["last_run_status"] == "idle"
    assert base["last_run"] is None
    assert base["pending_trigger"] is None
    assert base["run_seq"] == 0

    raw = {
        "idle_minutes": 12.5,
        "watermark_ts": 50.0,
        "last_run_status": "running",
        "last_error": "",
        "current_run": {
            "run_id": "20261216_120000",
            "reason": "idle",
            "started_at": 60.0,
            "window_start": 50.0,
            "scan_ts": 61.0,
            "changes_count": 3,
        },
        "pending_trigger": {"reason": "manual"},
        "run_seq": 4,
        "user_turn_active": True,
    }
    norm = normalize_maintenance_state(raw, now=200.0)
    assert norm["idle_minutes"] == 12.5
    assert norm["watermark_ts"] == 50.0  # 崩溃恢复不推进水位
    assert norm["last_run_status"] == "error"
    assert norm["last_error"] == "interrupted by restart"
    assert norm["current_run"] is None
    assert norm["last_run"]["status"] == "error"
    assert norm["last_run"]["run_id"] == "20261216_120000"
    assert norm["pending_trigger"] == {"reason": "manual"}
    assert norm["run_seq"] == 4
    assert norm["user_turn_active"] is False


def test_validate_idle_minutes() -> None:
    assert validate_idle_minutes(30) == 30.0
    for bad in (0, -1, True, None, float("nan"), float("inf")):
        with pytest.raises(MaintenanceStateError):
            validate_idle_minutes(bad)


async def test_idle_trigger_only_after_inactivity_and_changes(tmp_path: Path) -> None:
    chat = ScriptedChatModel(responses=["done", "done 2"])
    realm, ctx, store = await start_araya_realm(tmp_path, chat_model=chat)
    try:
        maintainer = realm._maintainer  # noqa: SLF001
        await maintainer.configure(0.001)  # 1 分钟 * 0.001 = 0.06s
        user_turn = SimpleNamespace(origin="user")

        # 活跃用户回合期间不触发
        await realm.on_turn_start(user_turn)
        assert await maintainer.check_idle(now=time.time() + 100.0) is False
        await realm.on_turn_end(user_turn)
        first_activity = float((await maintainer.state.snapshot())["last_user_activity_ts"])

        # 有变更 + 空闲到期：触发 idle 维护
        store.write("/notes/a.md", "窗口内的变化")
        await __import__("asyncio").sleep(0.08)
        assert await maintainer.check_idle() is True
        done = await wait_for_realm_idle(realm)
        assert done["last_run_status"] == "done"
        assert done["last_run"]["reason"] == "idle"
        assert done["last_run"]["status"] == "done"
        assert done["watermark_ts"] == pytest.approx(done["last_run"]["scan_ts"])
        assert done["current_run"] is None
        assert len(chat.calls) == 1
        first_watermark = done["watermark_ts"]

        # 同一空闲期不重复；新用户回合后重置
        assert await maintainer.check_idle(now=time.time() + 100.0) is False
        await realm.on_turn_start(user_turn)
        await realm.on_turn_end(user_turn)
        snap = await maintainer.state.snapshot()
        assert snap["last_user_activity_ts"] > first_activity
        store.write("/notes/b.md", "第二轮变化")
        await __import__("asyncio").sleep(0.08)
        snap = await maintainer.state.snapshot()
        assert snap["last_trigger_ts"] < snap["last_user_activity_ts"]
        assert await maintainer.check_idle() is True
        done2 = await wait_for_realm_idle(realm)
        assert done2["watermark_ts"] > first_watermark
        assert len(chat.calls) == 2
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_idle_without_changes_advances_watermark_without_model(tmp_path: Path) -> None:
    chat = ScriptedChatModel(responses=["done"])
    realm, ctx, store = await start_araya_realm(tmp_path, chat_model=chat)
    try:
        maintainer = realm._maintainer  # noqa: SLF001
        await maintainer.configure(0.001)
        await realm.on_turn_end(SimpleNamespace(origin="user"))
        snap = await maintainer.state.snapshot()
        idle_now = float(snap["last_user_activity_ts"]) + 1.0
        assert await maintainer.check_idle(now=idle_now) is False
        after = await maintainer.state.snapshot()
        assert after["watermark_ts"] == pytest.approx(idle_now)
        assert after["last_run_status"] == "idle"  # 没有运行
        assert after["last_run"] is None
        assert chat.calls == []
        assert store.node("/araya/log") is None
        # 同一空闲期不再扫描
        assert await maintainer.check_idle(now=idle_now + 100.0) is False
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_manual_trigger_skips_idle_and_change_checks(tmp_path: Path) -> None:
    chat = ScriptedChatModel(responses=["manual done"])
    realm, ctx, store = await start_araya_realm(tmp_path, chat_model=chat)
    try:
        maintainer = realm._maintainer  # noqa: SLF001
        assert await maintainer.trigger("manual") == {"status": "scheduled"}
        done = await wait_for_realm_idle(realm)
        assert done["last_run_status"] == "done"
        assert done["last_run"]["reason"] == "manual"
        assert len(chat.calls) == 1
        # 手动触发在无任何变更时也会写运行日志
        assert store.node("/araya/log") is not None
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_failed_run_does_not_advance_watermark(tmp_path: Path) -> None:
    store = SqliteMemoryStore(tmp_path / "memory" / "memory.sqlite")
    store.write("/old.md", "before")
    realm, ctx, store = await start_araya_realm(
        tmp_path, chat_model=None, store=store
    )
    try:
        maintainer = realm._maintainer  # noqa: SLF001
        before = await maintainer.state.snapshot()
        assert before["watermark_ts"] == 0.0
        assert await maintainer.trigger("manual") == {"status": "scheduled"}
        done = await wait_for_realm_idle(realm)
        assert done["last_run_status"] == "error"
        assert "没有可用的主模型" in done["last_error"]
        assert done["watermark_ts"] == 0.0  # 失败不推进水位
        assert done["last_run"]["status"] == "error"
        assert store.node("/araya/log") is not None
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_running_trigger_is_merged_into_one_pending_run(tmp_path: Path) -> None:
    entered = __import__("asyncio").Event()
    release = __import__("asyncio").Event()

    class BlockingModel(ScriptedChatModel):
        async def _astream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any):
            entered.set()
            await release.wait()
            async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                yield chunk

    chat = BlockingModel(responses=["first done", "second done"])
    realm, ctx, store = await start_araya_realm(tmp_path, chat_model=chat)
    try:
        maintainer = realm._maintainer  # noqa: SLF001
        assert await maintainer.trigger("manual") == {"status": "scheduled"}
        await wait_for_predicate(entered.is_set)
        assert await maintainer.trigger("manual") == {"status": "queued_after_current"}
        assert await maintainer.trigger("manual") == {"status": "queued_after_current"}
        release.set()
        # 第一轮结束后自动执行合并的一轮，且只有这一轮（不堆积）
        done = await wait_for_predicate(
            lambda: _finished_two_runs(maintainer),
            timeout=5.0,
        )
        snap = done
        assert snap["last_run"]["reason"] == "manual"
        assert len(chat.calls) == 2
    finally:
        release.set()
        await stop_araya_realm(realm, ctx, store)


async def test_stop_interrupts_running_maintenance_without_watermark(tmp_path: Path) -> None:
    import asyncio

    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingModel(ScriptedChatModel):
        async def _astream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any):
            entered.set()
            await release.wait()
            async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                yield chunk

    model = BlockingModel(responses=["never"])
    realm, ctx, store = await start_araya_realm(tmp_path, chat_model=model)
    try:
        assert await realm._maintainer.trigger("manual") == {"status": "scheduled"}  # noqa: SLF001
        await wait_for_predicate(entered.is_set)
        await realm.stop(ctx)
        await ctx.tasks.cancel_all()
        # 直接从 state 文件读（realm._maintainer 已清空）
        state = ctx.state
        maintenance = await state.get("maintenance")
        assert maintenance is not None
        assert maintenance["last_run_status"] == "interrupted"
        assert maintenance["watermark_ts"] == 0.0
        assert maintenance["current_run"] is None
        log_path = f"/araya/log/{maintenance['last_run']['run_id']}.md"
        assert store.node(log_path) is not None
    finally:
        release.set()
        store.close()


async def _finished_two_runs(maintainer: Any) -> dict[str, Any] | None:
    snap = await maintainer.state.snapshot()
    if maintainer.is_running or snap.get("last_run_status") != "done":
        return None
    runs = (await maintainer.realm._araya_api.runs(limit=10))  # noqa: SLF001
    if len(runs) >= 2:
        return snap
    return None
