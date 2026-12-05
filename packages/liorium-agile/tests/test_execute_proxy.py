"""execute 里的 ``agile`` / ``equeue`` 代理：白名单、热注册、停用失败、内核不重置。"""

from __future__ import annotations

from agile_helpers import build_agent, simple_module


def execute_tool(agent):
    return {tool.name: tool for tool in agent.tools}["execute"]


async def run_py(agent, code: str) -> str:
    return await execute_tool(agent).ainvoke({"command": code, "language": "python"})


async def test_kernel_has_agile_and_equeue_proxies_and_stays_resident(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        first = await run_py(agent, "marker = 41\nprint(await agile.list())")
        assert "Session: new" in first
        second = await run_py(agent, "print(marker + 1)\nprint(await equeue.list())")
        assert "42" in second
        assert "Session" not in second  # 常驻：没有重建
    finally:
        await agent.close()


async def test_install_from_kernel_registers_module(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        source = simple_module("hot", "/hot/state", "hot-value")
        code = (
            "import json\n"
            f"source = {source!r}\n"
            "print(await agile.install('hot', source))\n"
            "print([m['name'] for m in await agile.list()])\n"
        )
        out = await run_py(agent, code)
        assert "'ok': True" in out
        assert "hot" in out.splitlines()[-1]
        assert await agent.vfs.read_text("/hot/state") == "hot-value"
    finally:
        await agent.close()


async def test_method_allowlist_and_realm_deactivation(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        out = await run_py(
            agent,
            "try:\n"
            "    await agile.secret()\n"
            "except Exception as exc:\n"
            "    print(type(exc).__name__, 'secret')\n"
            "marker = 7",
        )
        assert "BridgeError" in out and "secret" in out

        # 返回的是「调用后是否在运行」：关掉 ⇒ False
        assert await agent.set_realm_enabled("agile", False) is False
        out = await run_py(
            agent,
            "print(marker)\n"
            "try:\n"
            "    await agile.list()\n"
            "except Exception as exc:\n"
            "    print(type(exc).__name__, 'disabled')",
        )
        assert "7" in out and "disabled" in out

        # 热注册：execute 内核已经在跑，重新启用后同名代理重新可用（不重置内核）
        assert await agent.set_realm_enabled("agile", True) is True
        out = await run_py(
            agent,
            "print(marker)\nprint(await agile.list())",
        )
        assert "7" in out
        assert "BridgeError" not in out
    finally:
        await agent.close()


async def test_agile_operate_tool_uses_same_admin(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        from agile_helpers import install

        assert (await install(agent, "op", simple_module("op", "/op/x", "v")))["ok"]
        tool = {t.name: t for t in agent.tools}["agileOperate"]
        overview = await tool.ainvoke({"action": "list"})
        assert "- op [loaded]" in overview
        status = await tool.ainvoke({"action": "status", "name": "op"})
        assert "状态: loaded" in status
        limit = await tool.ainvoke({"action": "limit", "name": "op", "value": "3"})
        assert "3" in limit
        unknown = await tool.ainvoke({"action": "nope", "name": "op"})
        assert "未知操作" in unknown
    finally:
        await agent.close()
