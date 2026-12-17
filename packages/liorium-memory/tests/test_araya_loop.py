"""Araya 内部工具集与有界模型循环。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from liorium_testkit import ScriptedChatModel

from araya_helpers import start_araya_realm, stop_araya_realm
from liorium.memory.araya import (
    ArayaStepLimitError,
    ArayaTimeoutError,
    ArayaToolContext,
    build_araya_tools,
    run_tool_loop,
)


def _tool_call(name: str, args: dict[str, Any] | None = None, call_id: str = "c1") -> dict[str, Any]:
    return {
        "name": name,
        "args": dict(args or {}),
        "id": call_id,
        "type": "tool_call",
    }


async def test_internal_tools_do_not_enter_realm_tools(tmp_path: Path) -> None:
    realm, ctx, store = await start_araya_realm(tmp_path)
    try:
        realm_tool_names = {str(getattr(tool, "name", "")) for tool in realm.tools()}
        internal = build_araya_tools(
            ArayaToolContext(
                realm=realm,
                run_id="20261216_120000",
                window_start=0.0,
                scan_ts=1.0,
            )
        )
        internal_names = {str(tool.name) for tool in internal}
        assert not (internal_names & realm_tool_names)
        assert "araya_time" in internal_names
        assert "araya_changed_nodes" in internal_names
        assert "araya_graph_merge" in internal_names
        assert "memory_search" in realm_tool_names
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_tool_loop_dispatches_and_backfills_tool_messages(tmp_path: Path) -> None:
    realm, ctx, store = await start_araya_realm(tmp_path)
    try:
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_120001",
            window_start=0.0,
            scan_ts=1.0,
            last_successful_ts=0.5,
        )
        tools = build_araya_tools(tool_ctx)
        chat = ScriptedChatModel(
            responses=[
                AIMessage(content="", tool_calls=[_tool_call("araya_time", {}, "call-1")]),
                "完成",
            ]
        )
        final = await run_tool_loop(
            chat,
            tools,
            system_prompt="system",
            instruction="instruction",
            max_steps=4,
            timeout=5.0,
        )
        assert final == "完成"
        assert len(chat.calls) == 2
        assert chat.bound_tools  # bind_tools 传递了内部工具
        second_call = chat.calls[1]
        tool_messages = [message for message in second_call if isinstance(message, ToolMessage)]
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "call-1"
        assert "window_start" in str(tool_messages[0].content)
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_tool_errors_are_returned_to_model_and_loop_continues(tmp_path: Path) -> None:
    realm, ctx, store = await start_araya_realm(tmp_path)
    try:
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_120002",
            window_start=0.0,
            scan_ts=1.0,
        )
        tools = build_araya_tools(tool_ctx)
        chat = ScriptedChatModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[_tool_call("araya_read_file", {"path": "/missing.md"}, "call-err")],
                ),
                "重读后结束",
            ]
        )
        final = await run_tool_loop(
            chat,
            tools,
            system_prompt="system",
            instruction="instruction",
            max_steps=3,
            timeout=5.0,
        )
        assert final == "重读后结束"
        tool_messages = [m for m in chat.calls[1] if isinstance(m, ToolMessage)]
        assert tool_messages and "error" in str(tool_messages[-1].content)
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_tool_loop_step_limit_and_timeout(tmp_path: Path) -> None:
    realm, ctx, store = await start_araya_realm(tmp_path)
    try:
        tool_ctx = ArayaToolContext(
            realm=realm,
            run_id="20261216_120003",
            window_start=0.0,
            scan_ts=1.0,
        )
        tools = build_araya_tools(tool_ctx)
        looping = ScriptedChatModel(
            responses=[
                AIMessage(content="", tool_calls=[_tool_call("araya_time", {}, "call-loop")])
            ]
        )
        with pytest.raises(ArayaStepLimitError):
            await run_tool_loop(
                looping,
                tools,
                system_prompt="system",
                instruction="instruction",
                max_steps=1,
                timeout=5.0,
            )

        class SlowChat(ScriptedChatModel):
            async def _agenerate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any):
                await asyncio.sleep(1.0)
                return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)

        with pytest.raises(ArayaTimeoutError):
            await run_tool_loop(
                SlowChat(responses=["late"]),
                tools,
                system_prompt="system",
                instruction="instruction",
                max_steps=3,
                timeout=0.01,
            )
    finally:
        await stop_araya_realm(realm, ctx, store)


async def test_araya_paths_are_unindexed_and_auto_index_is_indexed(tmp_path: Path) -> None:
    realm, ctx, store = await start_araya_realm(tmp_path)
    try:
        tools = {
            str(tool.name): tool
            for tool in build_araya_tools(
                ArayaToolContext(
                    realm=realm,
                    run_id="20261216_120004",
                    window_start=0.0,
                    scan_ts=1.0,
                )
            )
        }

        async def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
            raw = await tools[name].ainvoke(args)
            import json

            return json.loads(raw)

        auto = await call(
            "araya_write_file",
            {"path": "/auto_index.md", "content": "# Memory Index\n\n## 整体概览\n测试\n"},
        )
        assert auto["status"] == "ok" and auto["indexed"] is True
        auto_row = store._one(  # noqa: SLF001
            "SELECT indexed, chunk_count FROM nodes WHERE path=?", ("/auto_index.md",)
        )
        assert auto_row is not None and int(auto_row["indexed"]) == 1
        assert int(auto_row["chunk_count"]) > 0

        for path in ("/araya/log/20261216_120004.md", "/araya/private_data/notes.md"):
            result = await call(
                "araya_write_file",
                {"path": path, "content": "维护产物", "description": "note"},
            )
            assert result["status"] == "ok" and result["indexed"] is False
            row = store._one(  # noqa: SLF001
                "SELECT indexed, chunk_count FROM nodes WHERE path=?", (path,)
            )
            assert row is not None
            assert int(row["indexed"]) == 0 and int(row["chunk_count"]) == 0
            assert (store.content_dir / path.lstrip("/")).is_file()
    finally:
        await stop_araya_realm(realm, ctx, store)
