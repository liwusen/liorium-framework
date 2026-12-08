"""``TodoRealm``：可写 ``todo://todo.md`` + 状态持久化 + 每 50 回合的周期上下文。

这里只用 ``RealmContext`` + ``JsonStateStore`` 起 realm，**不 import ``liorium.agent``**
—— 这也是一条证据：写一个功能完整的 realm 不需要背 Agent 运行时。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from liorium.core.errors import RealmError
from liorium.core.types import Text
from liorium.realm_base import JsonStateStore, RealmContext, RealmMessage, TurnInfo
from liorium.todo_realm import (
    DOC_NAME,
    MOUNT_PREFIX,
    STATES,
    TodoRealm,
    render_context,
    render_document,
)
from liorium.vfs.fs import VirtualFileSystem


class _RecordingHost:
    """只收 ``emit`` 的假宿主端口（2026-11-14 的 ``ctx.emit``）。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, name: str, data: dict[str, Any]) -> None:
        self.events.append((name, data))

    def push(self, text: str, *, bucket: str = "environment", origin: str = "", timeout=None) -> str:
        raise AssertionError("todo realm 不该 push")

    def interrupt(self, reason: str = "realm") -> bool:
        raise AssertionError("todo realm 不该 interrupt")

    def turn_info(self):
        return None


async def started(
    tmp_path: Path,
    *,
    params: dict[str, Any] | None = None,
    host: Any = None,
) -> tuple[TodoRealm, RealmContext]:
    realm = TodoRealm(SimpleNamespace(params=dict(params or {})))
    ctx = RealmContext(
        realm_id="todo",
        vfs=None,  # type: ignore[arg-type] - realm 用自己挂载的 VFS，不碰 ctx.vfs
        state=JsonStateStore(tmp_path / "realm_state" / "todo.json", realm_id="todo"),
        config=dict(params or {}),
        host=host,
    )
    # 与 RealmManager.start() 一致：先 load 再 start
    ctx.state.load()
    await realm.start(ctx)
    return realm, ctx


def state_file(tmp_path: Path) -> Path:
    return tmp_path / "realm_state" / "todo.json"


def todo_vfs(realm: TodoRealm) -> VirtualFileSystem:
    return realm.mounts()[MOUNT_PREFIX].vfs


async def write_doc(realm: TodoRealm, body: str) -> str:
    return await todo_vfs(realm).write_async(f"/{DOC_NAME}", Text(body))


async def read_doc(realm: TodoRealm) -> str:
    return await todo_vfs(realm).read_text(f"/{DOC_NAME}")


def doc(*lines: str) -> str:
    return "# 待办\n\n" + "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# VFS 面
# ---------------------------------------------------------------------------


async def test_no_tools_and_writable_todo_document(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    assert realm.tools() == []
    mounts = realm.mounts()
    assert set(mounts) == {MOUNT_PREFIX}
    assert mounts[MOUNT_PREFIX].readonly is False
    node = await todo_vfs(realm).stat(f"/{DOC_NAME}")
    assert node is not None and not node.is_directory
    assert node.should_be_included_in_search is False
    # 投影节点不属于资源搜索（realm 状态不是资源）
    assert await todo_vfs(realm).find("*.md") == []
    assert await read_doc(realm) == "# 待办\n"


async def test_write_adds_items_and_persists(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    ack = await write_doc(realm, doc("- [pending] 写周报", "- [pending] 回邮件"))
    assert "未完成 2 条" in ack

    payload = json.loads(state_file(tmp_path).read_text(encoding="utf-8"))
    assert [item["text"] for item in payload["items"]] == ["写周报", "回邮件"]
    assert payload["next_id"] == 3
    assert [item.id for item in realm.todos()] == ["t1", "t2"]
    assert (await read_doc(realm)) == doc("- [pending] t1 写周报", "- [pending] t2 回邮件")


async def test_every_mutation_emits_todo_changed(tmp_path: Path) -> None:
    """2026-11-14：写入 / 编辑都广播 ``todo.changed``（宿主 UI 不用等 50 回合）。"""
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)

    await write_doc(realm, doc("- [pending] 写周报"))
    await todo_vfs(realm).edit(f"/{DOC_NAME}", "- [pending] t1 写周报", "- [finished] t1 写周报")
    await write_doc(realm, doc())

    assert [name for name, _ in host.events] == ["todo.changed"] * 3
    added = host.events[0][1]
    assert added["ids"] == ["t1"] and added["counts"]["pending"] == 1
    updated = host.events[1][1]
    assert updated["counts"]["finished"] == 1
    removed = host.events[2][1]
    assert removed["ids"] == [] and sum(removed["counts"].values()) == 0


async def test_edit_changes_text_and_status(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(realm, doc("- [pending] 写周报"))
    await todo_vfs(realm).edit(f"/{DOC_NAME}", "- [pending] t1 写周报", "- [processing] t1 写周报初稿")
    item = json.loads(state_file(tmp_path).read_text(encoding="utf-8"))["items"][0]
    assert item["text"] == "写周报初稿"
    assert item["state"] == "processing"
    assert item["created_at"] and item["updated_at"]


async def test_remove_never_reuses_id(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(realm, doc("- [pending] 甲", "- [pending] 乙"))

    await todo_vfs(realm).edit(f"/{DOC_NAME}", "- [pending] t1 甲\n", "")
    assert [item.id for item in realm.todos()] == ["t2"]

    # 删掉的 id 不复用：新条目（不带 id）拿到 t3
    await write_doc(realm, doc("- [pending] t2 乙", "- [pending] 丙"))
    assert [item.id for item in realm.todos()] == ["t2", "t3"]
    assert json.loads(state_file(tmp_path).read_text(encoding="utf-8"))["next_id"] == 4


async def test_document_order_is_processing_pending_blocked_finished(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(
        realm,
        doc(
            "- [pending] 待做",
            "- [pending] 在做",
            "- [pending] 卡住",
            "- [pending] 做完",
        ),
    )
    await write_doc(
        realm,
        doc(
            "- [processing] t2 在做",
            "- [pending] t1 待做",
            "- [blocked] t3 卡住",
            "- [finished] t4 做完",
        ),
    )
    ids = [
        line.split()[2]
        for line in (await read_doc(realm)).splitlines()
        if line.startswith("- ")
    ]
    assert ids == ["t2", "t1", "t3", "t4"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# 待办\n\n随便一行\n", "不是待办条目"),
        ("# 待办\n\n- [bogus] 文本\n", "未知状态"),
        ("# 待办\n\n- [pending] t9 文本\n", "没有 id 为 't9' 的待办"),
        ("# 待办\n\n- [pending] t1 甲\n- [pending] t1 乙\n", "待办 id 重复"),
    ],
)
async def test_bad_document_is_rejected_without_touching_state(
    tmp_path: Path, body: str, expected: str
) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(realm, doc("- [pending] 甲"))
    before = state_file(tmp_path).read_text(encoding="utf-8")

    with pytest.raises(ValueError, match=expected):
        await write_doc(realm, body)

    assert state_file(tmp_path).read_text(encoding="utf-8") == before
    assert await read_doc(realm) == doc("- [pending] t1 甲")


async def test_restart_keeps_items_and_next_id(tmp_path: Path) -> None:
    realm, ctx = await started(tmp_path)
    await write_doc(realm, doc("- [pending] 甲", "- [pending] 乙"))
    await realm.stop(ctx)

    again, _ctx = await started(tmp_path)
    assert [item.text for item in again.todos()] == ["甲", "乙"]
    await write_doc(again, doc("- [pending] t1 甲", "- [pending] t2 乙", "- [pending] 丙"))
    assert [item.id for item in again.todos()] == ["t1", "t2", "t3"]


async def test_corrupted_state_fails_start(tmp_path: Path) -> None:
    path = state_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": [{"id": "t1", "text": "x", "state": "zzz"}]}), "utf-8")

    realm = TodoRealm()
    ctx = RealmContext(
        realm_id="todo",
        vfs=None,  # type: ignore[arg-type]
        state=JsonStateStore(path, realm_id="todo"),
    )
    ctx.state.load()
    with pytest.raises(ValueError, match="未知状态"):
        await realm.start(ctx)


# ---------------------------------------------------------------------------
# 第五拍
# ---------------------------------------------------------------------------


async def test_context_is_silent_when_nothing_actionable(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    turn = TurnInfo(index=50, id="agent#50")
    assert realm.context_items(turn) is None  # 空清单

    await write_doc(realm, doc("- [finished] 做完了"))
    assert realm.context_items(turn) is None  # 全完成

    await write_doc(realm, doc("- [blocked] 卡住"))
    assert realm.context_items(turn) is None  # 只剩 blocked


async def test_context_injects_open_items_with_reminder(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(
        realm,
        doc(
            "- [pending] 写周报",
            "- [processing] 回邮件",
            "- [blocked] 等审批",
            "- [finished] 已完成",
        ),
    )

    item = realm.context_items(TurnInfo(index=50, id="agent#50"))
    assert item is not None
    assert item.source == "realm:todo"
    assert item.meta == {"open": 3, "ids": ["t2", "t1", "t3"]}
    assert "待办提醒：3 条未完成" in item.text
    assert "- [processing] t2 回邮件" in item.text
    assert "- [pending] t1 写周报" in item.text
    assert "- [blocked] t3 等审批" in item.text
    assert "t4" not in item.text
    assert "做完立即 → finished" in item.text  # 提醒 AI 按状态更新


async def test_context_rendering_is_stable(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(realm, doc("- [pending] 甲"))
    item = realm.context_items(TurnInfo(index=1, id="agent#1"))
    assert item is not None
    assert item.text == render_context(realm.todos(include_finished=True))


# ---------------------------------------------------------------------------
# 宿主消息（2026-11-14）：on_message
# ---------------------------------------------------------------------------


async def test_on_message_routes_add_update_remove(tmp_path: Path) -> None:
    host = _RecordingHost()
    realm, _ctx = await started(tmp_path, host=host)

    assert (
        await realm.on_message(RealmMessage(realm_id="todo", name="todo.add", data={"text": "写 demo"}))
        == "已添加 t1 [pending] 写 demo"
    )
    assert (
        await realm.on_message(
            RealmMessage(realm_id="todo", name="todo.update", data={"id": "t1", "status": "processing"})
        )
        == "已更新 t1 [processing] 写 demo"
    )
    assert (
        await realm.on_message(RealmMessage(realm_id="todo", name="todo.remove", data={"id": "t1"}))
        == "已删除 t1：写 demo"
    )

    # 每次改动都推 todo.changed；落盘同步
    assert [name for name, _ in host.events] == ["todo.changed"] * 3
    saved = json.loads(state_file(tmp_path).read_text(encoding="utf-8"))
    assert saved["items"] == []


async def test_on_message_list_and_unknown_name(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await realm.on_message(RealmMessage(realm_id="todo", name="todo.add", data={"text": "甲"}))

    assert "甲" in await realm.on_message(RealmMessage(realm_id="todo", name="todo.list"))
    with pytest.raises(RealmError, match="不认识消息"):
        await realm.on_message(RealmMessage(realm_id="todo", name="todo.explode"))


async def test_on_message_reports_errors_as_text(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    # 业务错误沿既有约定返回 "错误：…"，不抛（与 VFS 写入的错误文本同一取向）
    assert (
        await realm.on_message(RealmMessage(realm_id="todo", name="todo.add", data={"text": ""}))
        == "错误：add 需要非空 text"
    )


# ---------------------------------------------------------------------------
# 合同属性
# ---------------------------------------------------------------------------


async def test_prompt_fragment_mentions_document_and_states(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    fragment = realm.prompt_fragment()
    assert "`todo://todo.md`" in fragment
    assert "3 步以上" in fragment
    assert "每项单独一行" in fragment
    assert "不要为刷新清单单独开一轮" in fragment
    assert "条目格式沿用文件里的现有写法" in fragment
    assert "整份拒绝" in fragment
    assert "同时最多一条 `processing`" in fragment
    assert "`<context source=\"realm:todo\">`" in fragment
    assert "已完成不要重开" in fragment
    assert "格式错、未知 id、重复 id" in fragment
    for state in STATES:
        assert state in fragment
    assert "realm:todo" in fragment


def test_class_contract() -> None:
    realm = TodoRealm()
    assert realm.id == "todo"
    assert realm.instance_scope == "agent"  # 每 Agent 一份，VFS 已经隔离
    assert realm.state_scope == "agent"
    assert realm.context_every == 50
    assert realm.context_first is True
    assert set(realm.mounts()) == {MOUNT_PREFIX}
    assert realm.requires == []


async def test_counts_and_summary_line(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    await write_doc(realm, doc("- [pending] 甲", "- [processing] 乙"))

    assert realm.counts() == {
        "pending": 1,
        "processing": 1,
        "blocked": 0,
        "finished": 0,
    }
    line = realm.summary_line()
    assert "未完成 2 条" in line and "processing 1" in line
    assert len(render_document(realm.todos(include_finished=True)).splitlines()) == 4


async def test_todo_document_is_not_removable(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    ok, message = await todo_vfs(realm).remove(f"/{DOC_NAME}")
    assert ok is False
    assert "不可删除" in message
    assert await todo_vfs(realm).read_text(f"/{DOC_NAME}") is not None
