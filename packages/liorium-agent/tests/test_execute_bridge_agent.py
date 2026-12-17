"""端到端：真实 Agent 的 execute → 桥 → 原始工具（含 toolsets 过滤）。"""

from __future__ import annotations

from pathlib import Path

from liorium.agent import AgentSpec, Limits, LioriumAgent, RealmSpec
from liorium.core.types import Text
from liorium.core_tool_realm import CoreToolRealm
from liorium_testkit import make_scripted_factory


def _spec(workspace: Path) -> AgentSpec:
    return AgentSpec(
        id="bridge-agent",
        inbox_dir=workspace,
        model="fake::chat",
        realms=(RealmSpec(id="core"),),
        limits=Limits(context_window=8000, max_turns=5),
        workspace_root=workspace,
    )


async def test_bridge_calls_raw_agent_tools(agent_workspace: Path) -> None:
    agent = LioriumAgent(
        spec=_spec(agent_workspace),
        model_factory=make_scripted_factory(["ok"]),
        realm_factories={"core": lambda spec: CoreToolRealm(spec)},
        tool_names=("read", "execute"),
    )
    await agent.start()
    try:
        docs = await agent.vfs.read_text("/docs/core/EXECUTE.md")
        assert "execute" in docs
        await agent.vfs.write("/notes/a.md", Text("hello"))
        execute = next(tool for tool in agent.tools if tool.name == "execute")
        output = await execute.ainvoke(
            {
                "command": (
                    "tools = await tool.list()\n"
                    "print([item['name'] for item in tools])\n"
                    "print('hello' in str(await tool.read({'uri': 'agent://notes/a.md'})))\n"
                ),
                "language": "python",
                "persistent": False,
            }
        )
        assert "['read', 'execute']" in output
        assert "True" in output
    finally:
        await agent.close()


async def test_bridge_cannot_see_filtered_out_tool(agent_workspace: Path) -> None:
    agent = LioriumAgent(
        spec=_spec(agent_workspace),
        model_factory=make_scripted_factory(["ok"]),
        realm_factories={"core": lambda spec: CoreToolRealm(spec)},
        tool_names=("read", "execute"),
    )
    await agent.start()
    try:
        execute = next(tool for tool in agent.tools if tool.name == "execute")
        output = await execute.ainvoke(
            {
                "command": "await tool.call('write', {'path': 'agent://x', 'content': 'x'})",
                "language": "python",
                "persistent": False,
            }
        )
        assert "工具不存在: write" in output
    finally:
        await agent.close()


TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)


async def test_execute_tool_mm_output_reaches_model_images(agent_workspace: Path) -> None:
    import json

    from langchain.agents.middleware import ModelRequest
    from langchain_core.messages import ToolMessage

    from liorium.agent.runtime.middleware.mm_bridge import MultimodalBridgeMiddleware

    agent = LioriumAgent(
        spec=_spec(agent_workspace),
        model_factory=make_scripted_factory(["ok"]),
        realm_factories={"core": lambda spec: CoreToolRealm(spec)},
        tool_names=("read", "execute"),
    )
    await agent.start()
    try:
        execute = next(tool for tool in agent.tools if tool.name == "execute")
        output = await execute.ainvoke(
            {
                "command": (
                    "print('captured')\n"
                    f"await toolMMOutput.put('{TINY_PNG_B64}')"
                ),
                "language": "python",
                "persistent": False,
            }
        )
        payload = json.loads(output)
        assert payload["kind"] == "multimodal_tool_result"
        assert "captured" in payload["text"]
        assert payload["image_refs"]

        middleware = MultimodalBridgeMiddleware(agent.artifacts, vfs=agent.vfs)
        seen: list[list] = []

        async def handler(request):
            seen.append(list(request.messages))
            return "ok"

        request = ModelRequest(
            model=object(),
            messages=[
                ToolMessage(
                    content=output,
                    tool_call_id="call-mm",
                    id="tool-mm",
                )
            ],
        )
        assert await middleware.awrap_model_call(request, handler) == "ok"
        blocks = seen[0][-1].content
        urls = [
            block["image_url"]["url"]
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "image_url"
        ]
        assert urls == [f"data:image/png;base64,{TINY_PNG_B64}"]
    finally:
        await agent.close()
