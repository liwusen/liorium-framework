"""``SubagentRealm``：子代理是同类的 Agent，自带私有 VFS，事件不打断父回合。

父侧操作走 ``subagents://``：写 ``TASK.md`` 建/改任务、写 ``input.md`` 启动、
写 ``toolsets.md`` 改工具集；工具只剩等待 / 叫停 / 删除。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from liorium.agent import AgentSpec, Limits, RealmSpec, LioriumAgent
from liorium.core.types import Text
from liorium.core_tool_realm import CoreToolRealm
from liorium_testkit import collect_turn, make_scripted_factory


def make_parent(workspace: Path, responses: list) -> tuple[LioriumAgent, object]:
    factory = make_scripted_factory(responses)
    spec = AgentSpec(
        id="parent",
        inbox_dir=workspace,
        model="fake::chat",
        prompt_sources=("AGENT.md",),
        realms=(RealmSpec(id="subagents"),),
        limits=Limits(context_window=8000, max_turns=6),
        workspace_root=workspace,
    )
    agent = LioriumAgent(spec=spec, model_factory=factory)
    return agent, factory.model


def tools_by_name(agent: LioriumAgent) -> dict[str, object]:
    realm = agent._subagent_realm
    assert realm is not None
    return {t.name: t for t in realm.tools()}


async def create_child(
    agent: LioriumAgent, name: str, prompt: str, *, toolsets: str = ""
) -> str:
    ack = await agent.vfs.write_async(f"/subagents/{name}/TASK.md", Text(prompt))
    if toolsets:
        await agent.vfs.write_async(f"/subagents/{name}/toolsets.md", Text(toolsets))
    return ack


async def invoke_child(agent: LioriumAgent, name: str, message: str = "m") -> str:
    return await agent.vfs.write_async(f"/subagents/{name}/input.md", Text(message))


async def wait_child(agent: LioriumAgent, name: str, timeout: float = 30) -> dict:
    return json.loads(
        await tools_by_name(agent)["wait_for_subagent"].ainvoke({"name": name, "timeout": timeout})
    )


@pytest.mark.asyncio
async def test_create_invoke_wait_and_read_result(agent_workspace: Path) -> None:
    agent, _model = make_parent(agent_workspace, ["子代理的结论：42"])
    await agent.start()
    try:
        ack = await create_child(
            agent, "research-1", "你负责调研，把结论写清楚。", toolsets="read,find"
        )
        assert "已创建子代理 research-1" in ack
        assert await agent.vfs.read_text("/subagents/research-1/toolsets.md") == "read, find"

        started = await invoke_child(agent, "research-1", "查一下 6x7")
        assert "已启动子代理 research-1" in started
        assert await agent.vfs.read_text("/subagents/research-1/input.md") == "查一下 6x7"

        waited = await wait_child(agent, "research-1")
        assert waited["ok"] is True
        assert waited["status"] == "done"
        assert "42" in waited["final_result"]

        # VFS 投影：父 Agent 能通过 subagents:// 读到结果
        assert "42" in await agent.vfs.read_text("/subagents/research-1/finalResult.md")
        assert "research-1" in await agent.vfs.read_text("/subagents/research-1/overview.md")
        assert "调研" in await agent.vfs.read_text("/subagents/research-1/TASK.md")
        # 根目录列举 = 子代理列表
        assert "research-1" in [node.name for node in await agent.vfs.list("/subagents")]
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_prompt_documents_complete_vfs_usage(agent_workspace: Path) -> None:
    agent, _model = make_parent(agent_workspace, ["x"])
    await agent.start()
    try:
        realm = agent._subagent_realm
        assert realm is not None
        fragment = realm.prompt_fragment()
        for needle in (
            "subagents://<name>/TASK.md",
            "subagents://<name>/input.md",
            "subagents://<name>/toolsets.md",
            "看不到你的对话历史",
        ):
            assert needle in fragment
        assert "看不到你的 `agent://` 节点" in fragment
        assert "运行中写这两个、或再写 `input.md`，都会被拒绝" in fragment
        assert "字母数字开头，≤32 字符" in fragment
        assert "进程重启后仍在" in fragment
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_write_tool_creates_and_drives_child(agent_workspace: Path) -> None:
    """核心 ``write`` 工具走完整链路：协议解析 → 挂载 → 异步 create_handler。"""
    factory = make_scripted_factory(["write 工具创建的结论"])
    spec = AgentSpec(
        id="parent",
        inbox_dir=agent_workspace,
        model="fake::chat",
        prompt_sources=("AGENT.md",),
        realms=(RealmSpec(id="core"), RealmSpec(id="subagents")),
        limits=Limits(context_window=8000, max_turns=6),
        workspace_root=agent_workspace,
    )
    agent = LioriumAgent(
        spec=spec, model_factory=factory, realm_factories={"core": CoreToolRealm}
    )
    await agent.start()
    try:
        write = next(tool for tool in agent.tools if tool.name == "write")
        created = await write.ainvoke({"path": "subagents://w/TASK.md", "content": "统计文件数"})
        assert "已创建子代理 w" in created and "↳" in created
        started = await write.ainvoke({"path": "subagents://w/input.md", "content": "开始"})
        assert "已启动子代理 w" in started

        waited = await wait_child(agent, "w")
        assert waited["status"] == "done"
        assert "write 工具创建的结论" in waited["final_result"]
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_duplicate_write_updates_task_instead_of_creating(agent_workspace: Path) -> None:
    agent, _model = make_parent(agent_workspace, ["x"])
    await agent.start()
    try:
        await create_child(agent, "a", "第一版任务")
        ack = await create_child(agent, "a", "第二版任务")
        assert "已更新 a 的任务说明" in ack
        realm = agent._subagent_realm
        assert list(realm.children) == ["a"]
        assert await agent.vfs.read_text("/subagents/a/TASK.md") == "第二版任务"

        with pytest.raises(ValueError, match="非法子代理名"):
            await create_child(agent, "bad name!", "p")
        with pytest.raises(ValueError, match="只能写 subagents://<name>/TASK.md"):
            await invoke_child(agent, "nope")
        with pytest.raises(ValueError, match="只接受 TASK.md"):
            await agent.vfs.write_async("/subagents/a/other.md", Text("x"))
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_write_task_is_rejected_while_running(agent_workspace: Path) -> None:
    agent, _model = make_parent(agent_workspace, ["x"])
    await agent.start()
    try:
        await create_child(agent, "w", "p")
        record = agent._subagent_realm.children["w"]
        record.status = "running"
        with pytest.raises(ValueError, match="正在运行"):
            await agent.vfs.write_async("/subagents/w/TASK.md", Text("新任务"))
        with pytest.raises(ValueError, match="正在运行"):
            await agent.vfs.write_async("/subagents/w/toolsets.md", Text("read"))
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_stop_and_remove(agent_workspace: Path) -> None:
    agent, _model = make_parent(agent_workspace, ["x"])
    await agent.start()
    try:
        tools = tools_by_name(agent)
        await create_child(agent, "worker", "p")
        await invoke_child(agent, "worker")
        stopped = json.loads(await tools["stopSubagent"].ainvoke({"name": "worker"}))
        assert stopped["ok"] is True
        removed = json.loads(await tools["removeSubagent"].ainvoke({"name": "worker"}))
        assert removed["ok"] is True
        assert agent._subagent_realm.children == {}
        again = json.loads(await tools["removeSubagent"].ainvoke({"name": "worker"}))
        assert again["ok"] is False
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_events_stream(agent_workspace: Path) -> None:
    agent, _model = make_parent(agent_workspace, ["事件结论"])
    await agent.start()
    try:
        realm = agent._subagent_realm
        queue = realm.subscribe()
        await create_child(agent, "e1", "p")
        await invoke_child(agent, "e1")
        await wait_child(agent, "e1")

        seen: list[dict] = []
        while not queue.empty():
            seen.append(queue.get_nowait())
        realm.unsubscribe(queue)
        types = [e["type"] for e in seen]
        assert "queued" in types
        assert any(e.get("agent_id") == "subagent-e1" for e in seen)
        assert "finalResult" in types
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_subagent_cannot_exceed_parent_depth(agent_workspace: Path) -> None:
    """子代理默认工具集不含 realm 工具，因此不会再 spawn（v1 保守）。"""
    agent, _model = make_parent(agent_workspace, ["x"])
    await agent.start()
    try:
        realm = agent._subagent_realm
        assert realm._max_depth >= 1
        await create_child(agent, "c1", "p")
        record = realm.children["c1"]
        assert "read" in record.toolsets
        assert "wait_for_subagent" not in record.toolsets
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_parent_unaffected_by_child_error(agent_workspace: Path) -> None:
    """子代理失败不拖垮父：父回合仍能正常完成。"""

    class BoomModel:
        pass

    agent, model = make_parent(agent_workspace, [AIMessage(content="父回答")])
    await agent.start()
    try:
        await create_child(agent, "bad", "p")
        # 让子代理指向一个会抛错的模型：直接摘掉 model_factory 的实例
        record = agent._subagent_realm.children["bad"]
        record.model = "boom::x"

        def factory(_label: str):
            raise RuntimeError("模型不可用")

        agent.model_factory = factory
        await invoke_child(agent, "bad")
        waited = await wait_child(agent, "bad", timeout=10)
        assert waited["ok"] is False
        assert record.status == "error"

        agent.model_factory = lambda _label: model
        events = await collect_turn(agent, "还在吗")
        assert events[-1].type == "done"
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_subagent_count_has_no_hard_cap(agent_workspace: Path) -> None:
    """不再把 8 写死：N 由调用方决定（默认不限制）。"""
    parent, _model = make_parent(agent_workspace, ["x"])
    await parent.start()
    try:
        for index in range(12):
            ack = await create_child(parent, f"c{index}", "p")
            assert "已创建子代理" in ack
        assert len(parent._subagent_realm.children) == 12
    finally:
        await parent.close()


@pytest.mark.asyncio
async def test_wait_for_subagents_all(agent_workspace: Path) -> None:
    parent, _model = make_parent(agent_workspace, ["并行结论"])
    await parent.start()
    try:
        for name in ("a", "b"):
            await create_child(parent, name, "p")
            await invoke_child(parent, name)

        waited = json.loads(
            await tools_by_name(parent)["wait_for_subagents"].ainvoke(
                {"names": "a,b", "timeout": 30}
            )
        )
        assert waited["ok"] is True
        assert {item["name"] for item in waited["subagents"]} == {"a", "b"}
        assert waited["missing"] == []
    finally:
        await parent.close()


@pytest.mark.asyncio
async def test_update_toolsets_without_deleting_the_child(agent_workspace: Path) -> None:
    """改工具集不该付"删库重建"的代价：写 toolsets.md 即可。"""
    agent, _model = make_parent(agent_workspace, ["ok"])
    await agent.start()
    try:
        await create_child(agent, "w", "p", toolsets="read")
        ack = await agent.vfs.write_async("/subagents/w/toolsets.md", Text("read,write"))
        assert "已更新子代理 w 的工具集: read, write" in ack

        realm = agent._subagent_realm
        assert realm.children["w"].toolsets == ("read", "write")
        assert await agent.vfs.read_text("/subagents/w/toolsets.md") == "read, write"
        # 目录还在：没有删库重建
        assert realm.children["w"].inbox.exists()

        again = await agent.vfs.write_async("/subagents/w/toolsets.md", Text("read,write"))
        assert "未变化" in again

        with pytest.raises(ValueError, match="只能写 subagents://<name>/TASK.md"):
            await agent.vfs.write_async("/subagents/nope/toolsets.md", Text("read"))
        with pytest.raises(ValueError, match="需要非空文本内容"):
            await agent.vfs.write_async("/subagents/w/toolsets.md", Text("  "))
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_unknown_toolset_name_is_reported_not_raised(agent_workspace: Path) -> None:
    """父 Agent 没有的工具只在 ACK 里提示，不拦创建（父可能没装 core 工具）。"""
    agent, _model = make_parent(agent_workspace, ["ok"])
    await agent.start()
    try:
        await create_child(agent, "w", "p")
        ack = await agent.vfs.write_async("/subagents/w/toolsets.md", Text("read,execute"))
        assert agent._subagent_realm.children["w"].toolsets == ("read", "execute")
        assert "父 Agent 没有这些工具" in ack
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_child_completion_is_pushed_as_context(agent_workspace: Path) -> None:
    """子代理跑完不靠模型轮询：终态排一条 context，下一回合自动送达。"""
    from liorium.realm_base import TurnInfo

    agent, _model = make_parent(agent_workspace, ["子代理结论"])
    await agent.start()
    try:
        await create_child(agent, "r1", "p")
        await invoke_child(agent, "r1")
        await wait_child(agent, "r1")

        realm = agent._subagent_realm
        assert realm is not None
        items = realm.context_items(TurnInfo(index=2, id="parent#2"))
        assert [item.source for item in items] == ["subagent:r1"]
        assert "已完成" in items[0].text
        assert "subagents://r1/finalResult.md" in items[0].text
        # 取走即清空：不会每回合重复提醒
        assert realm.context_items(TurnInfo(index=3, id="parent#3")) == []
    finally:
        await agent.close()


def _final_result_call(text: str) -> AIMessage:
    """子代理模型的一帧：调用 ``finalResultTool`` 交结论。"""
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "finalResultTool",
                "args": {"result": text},
                "id": "call-final",
                "type": "tool_call",
            }
        ],
    )


@pytest.mark.asyncio
async def test_child_reports_final_result_through_realm_tool(agent_workspace: Path) -> None:
    """子代理用 ``finalResultTool`` 交结论：写进 finalResult.md，不被全文输出覆盖。"""
    agent, _model = make_parent(agent_workspace, [_final_result_call("结论：42"), "补充说明"])
    await agent.start()
    try:
        realm = agent._subagent_realm
        assert realm is not None
        queue = realm.subscribe()
        await create_child(agent, "r1", "p")
        await invoke_child(agent, "r1")
        waited = await wait_child(agent, "r1")
        assert waited["ok"] is True, waited
        assert waited["final_result"] == "结论：42"

        # 工具确实装配在子代理上（toolsets 过滤必须放行它）
        child = realm.children["r1"].agent
        assert child is not None
        assert "finalResultTool" in {t.name for t in child.tools}

        # 结论与转录分家：finalResult.md 是工具写的，output.md 仍是逐字转录
        assert await agent.vfs.read_text("/subagents/r1/finalResult.md") == "结论：42"
        assert "补充说明" in await agent.vfs.read_text("/subagents/r1/output.md")

        seen: list[dict] = []
        while not queue.empty():
            seen.append(queue.get_nowait())
        realm.unsubscribe(queue)
        finals = [e for e in seen if e["type"] == "finalResult"]
        assert [e["content"] for e in finals] == ["结论：42"]
    finally:
        await agent.close()
