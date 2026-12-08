"""``TriggerRealm``：四类触发器 + 四档优先级 + 持久化 + VFS 文档。

测试不 import ``liorium.agent``：用 ``RealmContext`` + 假宿主端口就能覆盖投递行为，
``auto_poll=False`` 让时间完全由 ``poll_once(now=...)`` 注入。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from liorium.core.errors import RealmError
from liorium.realm_base import JsonStateStore, RealmContext, RealmMessage, TurnInfo
from liorium.trigger_realm import (
    DOCS_PREFIX,
    PRIORITIES,
    TRIGGER_TYPES,
    EventTrigger,
    TriggerPriority,
    TriggerRealm,
    parse_trigger,
    render_trigger_text,
)
from liorium.vfs.fs import VirtualFileSystem


class _RecordingHost:
    """记录 ``push`` / ``emit`` 的假宿主端口。"""

    def __init__(self) -> None:
        self.pushed: list[dict[str, Any]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, name: str, data: dict[str, Any]) -> None:
        self.events.append((name, data))

    def push(
        self, text: str, *, bucket: str = "environment", origin: str = "", timeout=None
    ) -> str:
        entry_id = f"realm:trigger:{len(self.pushed) + 1}"
        self.pushed.append(
            {"text": text, "bucket": bucket, "origin": origin, "timeout": timeout, "id": entry_id}
        )
        return entry_id

    def interrupt(self, reason: str = "realm") -> bool:
        return False

    def turn_info(self):
        return None


async def started(
    tmp_path: Path,
    *,
    params: dict[str, Any] | None = None,
    host: Any = None,
    auto_poll: bool = False,
) -> tuple[TriggerRealm, RealmContext]:
    config = {"auto_poll": auto_poll, "poll_interval": 0.01}
    config.update(params or {})
    realm = TriggerRealm(SimpleNamespace(params=config))
    ctx = RealmContext(
        realm_id="trigger",
        vfs=VirtualFileSystem(owner_id="trigger"),
        state=JsonStateStore(tmp_path / "realm_state" / "trigger.json", realm_id="trigger"),
        config=config,
        host=host,
    )
    ctx.state.load()
    await realm.start(ctx)
    return realm, ctx


def state_file(tmp_path: Path) -> Path:
    return tmp_path / "realm_state" / "trigger.json"


# ---------------------------------------------------------------------------
# 契约 / VFS
# ---------------------------------------------------------------------------


async def test_class_contract_and_tool_names(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    assert realm.id == "trigger"
    assert realm.state_scope == "agent"
    assert realm.config["auto_poll"] is False
    assert {tool.name for tool in realm.tools()} == {
        "trigger_list",
        "trigger_add",
        "trigger_remove",
    }
    fragment = realm.prompt_fragment()
    assert "trigger_list" in fragment
    assert "immediate" in fragment
    assert "IMMEDIATE" not in fragment
    assert PRIORITIES == ("immediate", "major", "batched", "environment")
    assert TRIGGER_TYPES == ("datetime", "interval", "py-eval", "event")


async def test_docs_are_read_only_vfs_nodes(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    mounts = realm.mounts()
    assert set(mounts) == {DOCS_PREFIX}
    assert mounts[DOCS_PREFIX].readonly is True
    vfs = mounts[DOCS_PREFIX].vfs
    assert vfs is not None
    text = await vfs.read_text("/TRIGGER.md")
    assert text.startswith("# 触发器")
    for needle in ("immediate", "major", "batched", "environment", "py-eval", "trigger_add"):
        assert needle in text


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------


def test_priority_defaults_and_validation() -> None:
    trigger = EventTrigger(id="t1", type="event", event_name="e")
    assert trigger.priority is TriggerPriority.MAJOR
    with pytest.raises(Exception):
        parse_trigger(
            {"id": "t1", "type": "event", "event_name": "e", "priority": "urgent"}
        )
    upper = parse_trigger(
        {"id": "upper", "type": "event", "event_name": "e", "priority": "IMMEDIATE"}
    )
    assert upper.priority is TriggerPriority.IMMEDIATE
    for value in PRIORITIES:
        parsed = parse_trigger(
            {"id": f"t-{value}", "type": "event", "event_name": "e", "priority": value}
        )
        assert parsed.priority.value == value


def test_datetime_target_accepts_two_formats() -> None:
    a = parse_trigger(
        {"id": "a", "type": "datetime", "target": "2026-11-21 09:30:00"}
    )
    b = parse_trigger(
        {"id": "b", "type": "datetime", "target": "2026-11-21T09:30:00+08:00"}
    )
    assert a.target.year == 2026 and a.target.hour == 9  # type: ignore[union-attr]
    assert b.target.utcoffset() is not None  # type: ignore[union-attr]
    with pytest.raises(Exception):
        parse_trigger({"id": "c", "type": "datetime", "target": "not-a-date"})


def test_render_trigger_text_keeps_faust_shape() -> None:
    trigger = EventTrigger(
        id="ci",
        type="event",
        event_name="build.done",
        priority=TriggerPriority.BATCHED,
        payload={"status": "ok"},
    )
    text = render_trigger_text(trigger)
    assert text.startswith("<Trigger>触发器唤醒了你")
    assert '"priority": "batched"' in text
    assert '"build.done"' in text


# ---------------------------------------------------------------------------
# 读写 / 持久化
# ---------------------------------------------------------------------------


async def test_add_list_remove_and_persist(tmp_path: Path) -> None:
    realm, ctx = await started(tmp_path)
    await realm.add_trigger(
        {
            "id": "heartbeat",
            "type": "interval",
            "interval_seconds": 300,
            "priority": "major",
            "recall_description": "自检",
        }
    )
    assert realm.get_trigger("heartbeat") is not None
    payload = json.loads(state_file(tmp_path).read_text(encoding="utf-8"))
    assert [item["id"] for item in payload["triggers"]] == ["heartbeat"]
    assert json.loads(realm.trigger_information())["triggers"][0]["interval_seconds"] == 300

    await realm.stop(ctx)
    realm2, _ctx2 = await started(tmp_path)
    restored = realm2.get_trigger("heartbeat")
    assert restored is not None and restored["recall_description"] == "自检"

    assert await realm2.remove_trigger("heartbeat") is True
    assert realm2.list_triggers() == []
    assert json.loads(state_file(tmp_path).read_text(encoding="utf-8"))["triggers"] == []
    assert await realm2.remove_trigger("heartbeat") is False


async def test_add_replaces_same_id_and_update_changes_fields(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await realm.add_trigger(
        {"id": "a", "type": "interval", "interval_seconds": 10, "priority": "major"}
    )
    await realm.update_trigger("a", {"type": "interval", "interval_seconds": 20})
    only = realm.get_trigger("a")
    assert only is not None
    assert only["interval_seconds"] == 20
    assert len(realm.list_triggers()) == 1


async def test_clear_triggers(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await realm.add_trigger({"id": "a", "type": "interval", "interval_seconds": 10})
    await realm.add_trigger({"id": "b", "type": "event", "event_name": "e"})
    assert await realm.clear_triggers() == 2
    assert realm.list_triggers() == []
    assert await realm.clear_triggers() == 0


# ---------------------------------------------------------------------------
# 轮询 / 四档投递
# ---------------------------------------------------------------------------


async def test_datetime_fires_once_with_immediate_bucket(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    target = dt.datetime(2020, 1, 1, 0, 0, 0)
    await realm.add_trigger(
        {
            "id": "d",
            "type": "datetime",
            "target": target.strftime("%Y-%m-%d %H:%M:%S"),
            "priority": "immediate",
        }
    )
    fired = await realm.poll_once(now=target.timestamp() + 1)
    assert len(fired) == 1
    assert host.pushed[0]["bucket"] == "immediate"
    assert host.pushed[0]["origin"] == "trigger:d"
    assert realm.get_trigger("d") is None
    assert await realm.poll_once(now=target.timestamp() + 2) == []


async def test_interval_updates_last_triggered_and_repeats(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger(
        {
            "id": "i",
            "type": "interval",
            "interval_seconds": 60,
            "last_triggered": 1000.0,
        }
    )
    assert len(await realm.poll_once(now=1059.0)) == 0
    assert len(await realm.poll_once(now=1060.0)) == 1
    stored = realm.get_trigger("i")
    assert stored is not None and stored["last_triggered"] == 1060.0
    assert await realm.poll_once(now=1100.0) == []
    assert len(await realm.poll_once(now=1121.0)) == 1


async def test_event_fires_once_with_batched_bucket(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger(
        {
            "id": "e",
            "type": "event",
            "event_name": "ci.done",
            "priority": "batched",
            "payload": {"status": "ok"},
        }
    )
    fired = await realm.poll_once(now=2000.0)
    assert len(fired) == 1
    assert host.pushed[0]["bucket"] == "batched"
    assert "ci.done" in host.pushed[0]["text"]
    assert realm.get_trigger("e") is None
    assert await realm.poll_once(now=2001.0) == []


async def test_environment_priority_pushes_environment_bucket(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger(
        {
            "id": "env",
            "type": "event",
            "event_name": "weather",
            "priority": "environment",
        }
    )
    assert len(await realm.poll_once(now=3000.0)) == 1
    assert host.pushed[0]["bucket"] == "environment"


async def test_lifespan_expires_without_firing(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger(
        {
            "id": "short",
            "type": "datetime",
            "target": "2099-01-01 00:00:00",
            "created_at": 1000.0,
            "lifespan": 10,
        }
    )
    assert await realm.poll_once(now=1010.0) == []
    assert realm.get_trigger("short") is None
    assert host.pushed == []


async def test_pyeval_uses_constants_and_repeats(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger(
        {
            "id": "py",
            "type": "py-eval",
            "eval_code": "HOUR >= 0 and EPOCH > 0 and FREETIME_MIN >= 0",
            "priority": "environment",
        }
    )
    assert len(await realm.poll_once(now=4000.0)) == 1
    assert len(await realm.poll_once(now=4001.0)) == 1
    assert realm.get_trigger("py") is not None
    assert host.pushed[0]["bucket"] == "environment"


async def test_pyeval_error_is_logged_and_trigger_survives(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger({"id": "bad", "type": "py-eval", "eval_code": "1/0"})
    assert await realm.poll_once(now=5000.0) == []
    assert realm.get_trigger("bad") is not None
    assert host.pushed == []


async def test_poll_without_host_does_not_crash(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)  # host=None
    await realm.add_trigger({"id": "e", "type": "event", "event_name": "x"})
    assert await realm.poll_once(now=6000.0) == []
    # 没有投递成功，所以一次性事件没有被删除
    assert realm.get_trigger("e") is not None


async def test_turn_start_tracks_user_idle_only_for_user_origin(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    realm._last_interaction_ts = 1000.0
    await realm.on_turn_start(TurnInfo(index=1, id="t1", origin="trigger:x"))
    assert realm._last_interaction_ts == 1000.0
    idle = realm._pyeval_context(1030.0)
    assert idle["USER_IDLE_SEC"] == 30.0 and idle["FREETIME_MIN"] == 0.5
    await realm.on_turn_start(TurnInfo(index=2, id="t2", origin="user"))
    assert realm._last_interaction_ts > 0


# ---------------------------------------------------------------------------
# 后台轮询
# ---------------------------------------------------------------------------


async def test_background_scheduler_fires(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, ctx = await started(tmp_path, host=host, auto_poll=True)
    try:
        await realm.add_trigger(
            {"id": "e", "type": "event", "event_name": "now", "priority": "major"}
        )
        for _ in range(100):
            if host.pushed:
                break
            await asyncio.sleep(0.01)
        assert host.pushed, "后台轮询没有在 1 秒内投递"
        assert host.pushed[0]["bucket"] == "major"
        assert realm.get_trigger("e") is None
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# 工具 / 宿主消息 / 事件
# ---------------------------------------------------------------------------


async def test_tools_return_text_errors_instead_of_raising(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    tools = {tool.name: tool for tool in realm.tools()}
    bad = await tools["trigger_add"].ainvoke({"trigger_json": "{not json"})
    assert "添加触发器出错" in bad
    missing = await tools["trigger_remove"].ainvoke({"trigger_id": "nope"})
    assert "错误" in missing
    ok = await tools["trigger_add"].ainvoke(
        {
            "trigger_json": json.dumps(
                {"id": "a", "type": "interval", "interval_seconds": 10}
            )
        }
    )
    assert "触发器添加成功" in ok
    listed = json.loads(await tools["trigger_list"].ainvoke({}))
    assert [item["id"] for item in listed["triggers"]] == ["a"]


async def test_on_message_add_update_remove_list_and_unknown(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    added = await realm.on_message(
        RealmMessage(
            realm_id="trigger",
            name="trigger.add",
            data={"id": "a", "type": "interval", "interval_seconds": 10},
        )
    )
    assert "已添加触发器 a" in added
    updated = await realm.on_message(
        RealmMessage(realm_id="trigger", name="trigger.update", data={"id": "a", "interval_seconds": 20})
    )
    assert "已更新触发器 a" in updated
    listed = json.loads(
        await realm.on_message(RealmMessage(realm_id="trigger", name="trigger.list"))
    )
    assert listed["triggers"][0]["interval_seconds"] == 20
    removed = await realm.on_message(
        RealmMessage(realm_id="trigger", name="trigger.remove", data={"id": "a"})
    )
    assert "已删除触发器 a" in removed
    missing = await realm.on_message(
        RealmMessage(realm_id="trigger", name="trigger.remove", data={"id": "a"})
    )
    assert "错误" in missing
    assert "已清空 0 个触发器" in await realm.on_message(
        RealmMessage(realm_id="trigger", name="trigger.clear")
    )
    with pytest.raises(RealmError):
        await realm.on_message(RealmMessage(realm_id="trigger", name="trigger.nope"))


async def test_mutations_and_fires_emit_events(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)
    await realm.add_trigger({"id": "e", "type": "event", "event_name": "x"})
    await realm.poll_once(now=7000.0)
    names = [name for name, _ in host.events]
    assert names == ["trigger.changed", "trigger.fired"]
    changed = host.events[0][1]
    assert changed["action"] == "added" and changed["ids"] == ["e"]
    fired = host.events[1][1]
    assert fired["id"] == "e" and fired["entry_id"] == "realm:trigger:1"
