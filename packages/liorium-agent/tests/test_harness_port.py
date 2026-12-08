"""``AgentHarnessPort``：工具过滤 / 递归拒绝 / 事件 / 用量 / tree 禁用。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from liorium.agent.realm.harness_port import AgentHarnessPort
from liorium.core.errors import HarnessError, RealmError
from liorium.realm_base import JsonStateStore, RealmContext, TreeRealmContext
from liorium.vfs import VirtualFileSystem


class _Tool:
    def __init__(self, name: str) -> None:
        self.name = name
        self.description = f"{name} tool"

    async def ainvoke(self, args: Any) -> Any:
        return {"name": self.name, "args": dict(args)}


class _Worker:
    current_turn_id = "turn-1"


class _Realm:
    id = "core"


class _Realms:
    def status(self) -> list[_Realm]:
        return [_Realm()]


class _Hub:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def publish(self, event: Any) -> None:
        self.events.append(event)


class _Agent:
    def __init__(self) -> None:
        self.spec = SimpleNamespace(
            id="agent-1",
            model="fake::model",
            effective_workspace_root=Path("/tmp/ws"),
        )
        self.thread_id = "main"
        self.api_format = "openai"
        self._worker = _Worker()
        self.realms = _Realms()
        self._hub = _Hub()
        self._raw_tools = {"echo": _Tool("echo")}

    async def usage(self) -> Any:
        return {"totals": {"input_tokens": 3}}

    def status(self) -> Any:
        return {"running": True, "agent_id": "agent-1"}


async def test_info_and_tools() -> None:
    agent = _Agent()
    port = AgentHarnessPort(agent, "core")
    info = port.info()
    assert info["agent_id"] == "agent-1"
    assert info["thread_id"] == "main"
    assert info["turn_id"] == "turn-1"
    assert info["workspace_root"] == str(Path("/tmp/ws"))
    tools = port.list_tools()
    assert [item.name for item in tools] == ["echo"]
    assert tools[0].schema == {"type": "object", "properties": {}}


async def test_invoke_tool_and_recursion() -> None:
    agent = _Agent()
    port = AgentHarnessPort(agent, "core")
    assert await port.invoke_tool("echo", {"x": 1}) == {
        "name": "echo",
        "args": {"x": 1},
    }
    agent._raw_tools["execute"] = _Tool("execute")
    with pytest.raises(HarnessError, match="递归"):
        await port.invoke_tool("execute", {"command": "x"})
    assert await port.invoke_tool(
        "execute", {"command": "x"}, allow_execute=True
    ) == {"name": "execute", "args": {"command": "x"}}
    with pytest.raises(HarnessError, match="不存在"):
        await port.invoke_tool("nope", {})


async def test_filtered_tool_table_is_respected() -> None:
    agent = _Agent()
    agent._raw_tools = {"echo": _Tool("echo")}  # 子代理 toolsets 过滤后的表
    port = AgentHarnessPort(agent, "core")
    assert [item.name for item in port.list_tools()] == ["echo"]
    with pytest.raises(HarnessError):
        await port.invoke_tool("write", {})


async def test_emit_log_usage_status() -> None:
    agent = _Agent()
    port = AgentHarnessPort(agent, "core")
    port.emit("test.event", {"v": 1})
    assert agent._hub.events[0].payload == {
        "realm": "core",
        "name": "test.event",
        "data": {"v": 1},
        "turn_id": "turn-1",
    }
    port.log("info", "hello", step=1)
    assert (await port.usage())["totals"]["input_tokens"] == 3
    assert port.status()["running"] is True


def test_tree_context_forbids_harness(tmp_path: Path) -> None:
    ctx = RealmContext(
        realm_id="tree",
        vfs=VirtualFileSystem(owner_id="t"),
        state=JsonStateStore(tmp_path / "state.json", realm_id="tree"),
        harness=object(),
    )
    with pytest.raises(RealmError, match="harness"):
        _ = TreeRealmContext(ctx).harness
