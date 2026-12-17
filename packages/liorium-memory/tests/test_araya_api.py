"""Araya execute 模块 ``araya``：白名单、状态、变更、日志与配置。"""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from liorium.core_tool.runner.modules import ModuleMethodNotFound, ModuleNotRegistered
from liorium_testkit import ScriptedChatModel

from araya_helpers import (
    new_registry,
    start_araya_realm,
    stop_araya_realm,
    wait_for_realm_idle,
)


def _tool_call(name: str, args: dict, call_id: str = "c1") -> dict:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


async def test_disabled_module_still_registered_and_rejects_trigger(tmp_path: Path) -> None:
    registry = new_registry()
    chat = ScriptedChatModel(responses=["should not run"])
    realm, ctx, store = await start_araya_realm(
        tmp_path, enabled=False, chat_model=chat, registry=registry
    )
    try:
        status = await registry.call("araya", "status")
        assert status["enabled"] is False
        assert status["running"] is False
        assert status["run_id"] is None
        assert status["last_error"] == ""
        assert chat.calls == []

        with pytest.raises(RuntimeError, match="maintenance disabled in profile"):
            await registry.call("araya", "trigger")

        configured = await registry.call(
            "araya", "configure", kwargs={"idle_minutes": 5}
        )
        assert configured == {"status": "ok", "idle_minutes": 5.0}
        assert chat.calls == []  # configure 不触发运行

        with pytest.raises(ModuleMethodNotFound):
            await registry.call("araya", "no_such_method")
    finally:
        await stop_araya_realm(realm, ctx, store)

    with pytest.raises(ModuleNotRegistered):
        await registry.call("araya", "status")


async def test_execute_api_status_changes_runs_log_and_trigger(tmp_path: Path) -> None:
    registry = new_registry()
    chat = ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    _tool_call(
                        "araya_write_file",
                        {
                            "path": "/notes/from_araya.md",
                            "content": "由维护写入的内容",
                            "description": "araya write",
                        },
                        "call-write",
                    )
                ],
            ),
            "维护完成",
        ]
    )
    realm, ctx, store = await start_araya_realm(
        tmp_path, enabled=True, chat_model=chat, registry=registry
    )
    try:
        store.write("/notes/a.md", "第一条")
        store.write("/notes/b.md", "第二条")
        store.write("/araya/log/20200101_000000.md", "旧日志", index=False)

        # changes 默认排除 /araya 产物，支持 limit/offset 与 truncated
        all_changes = await registry.call(
            "araya", "changes", kwargs={"since_ts": 0, "limit": 10, "offset": 0}
        )
        assert all_changes["since_ts"] == 0.0
        paths = {item.get("path") for item in all_changes["items"]}
        assert "/notes/a.md" in paths and "/notes/b.md" in paths
        assert all(not str(p).startswith("/araya/") for p in paths)
        assert all_changes["truncated"] is False

        first_page = await registry.call(
            "araya", "changes", kwargs={"since_ts": 0, "limit": 1, "offset": 0}
        )
        assert first_page["count"] == 1
        assert first_page["truncated"] is True
        second_page = await registry.call(
            "araya", "changes", kwargs={"since_ts": 0, "limit": 1, "offset": 1}
        )
        assert second_page["count"] == 1
        assert {first_page["items"][0]["path"], second_page["items"][0]["path"]} <= paths

        assert await registry.call("araya", "trigger", kwargs={"reason": "manual"}) == {
            "status": "scheduled"
        }
        done = await wait_for_realm_idle(realm)
        assert done["last_run_status"] == "done"
        assert len(chat.calls) == 2

        status = await registry.call("araya", "status")
        assert status["enabled"] is True
        assert status["running"] is False
        assert status["run_id"] is None
        assert status["last_run"]["status"] == "done"
        assert status["last_run"]["reason"] == "manual"
        assert status["watermark_ts"] == pytest.approx(status["last_run"]["scan_ts"])
        assert status["last_error"] == ""
        assert store.node("/notes/from_araya.md") is not None

        runs = await registry.call("araya", "runs", kwargs={"limit": 10})
        assert runs and all("run_id" in item for item in runs)
        run_id = status["last_run"]["run_id"]
        assert runs[0]["run_id"] == run_id
        log = await registry.call("araya", "log", kwargs={"run_id": run_id})
        assert log["run_id"] == run_id
        assert run_id in log["content"]
        assert "write_file" in log["content"]
        assert "/notes/from_araya.md" in log["content"]

        latest = await registry.call("araya", "log")
        assert latest["run_id"] == run_id
        with pytest.raises(ValueError):
            await registry.call("araya", "log", kwargs={"run_id": "../escape"})

        configured = await registry.call(
            "araya", "configure", kwargs={"idle_minutes": 7.5}
        )
        assert configured["idle_minutes"] == 7.5
        assert (await registry.call("araya", "status"))["idle_minutes"] == 7.5
        with pytest.raises(ValueError, match="enabled"):
            await registry.call("araya", "configure", kwargs={"enabled": False})
        with pytest.raises(ValueError):
            await registry.call("araya", "configure", kwargs={"idle_minutes": 0})
    finally:
        await stop_araya_realm(realm, ctx, store)
