"""liorium-agile 测试共用道具（仓库约定：包里不放 conftest.py）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Sequence

from liorium.agent import AgentSpec, LioriumAgent, RealmSpec
from liorium.agile import AgileRealm
from liorium.core_tool_realm import CoreToolRealm
from liorium_testkit import make_scripted_factory


def build_agent(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
    responses: Sequence[str] | None = None,
    agent_id: str = "t",
    extra_realms: Sequence[RealmSpec] = (),
    realm_factories: dict[str, Any] | None = None,
    inbox_dir: Path | None = None,
) -> LioriumAgent:
    inbox = Path(inbox_dir) if inbox_dir is not None else Path(tmp_path) / f"agent-{agent_id}"
    inbox.mkdir(parents=True, exist_ok=True)
    spec = AgentSpec(
        id=agent_id,
        inbox_dir=inbox,
        model="fake",
        realms=(
            RealmSpec(id="core"),
            *extra_realms,
            RealmSpec(id="agile", requires=("core",), config=dict(config or {})),
        ),
        prompt_sources=(),
    )
    factories = {"core": CoreToolRealm, "agile": AgileRealm}
    factories.update(realm_factories or {})
    return LioriumAgent(
        spec=spec,
        model_factory=make_scripted_factory(list(responses or ["好的"])),
        realm_factories=factories,
    )


def agile_realm(agent: LioriumAgent) -> AgileRealm:
    return agent.realms.record("agile").instance  # type: ignore[return-value]


def admin(agent: LioriumAgent):
    return agile_realm(agent).admin


async def install(agent: LioriumAgent, name: str, source: str) -> dict[str, Any]:
    return await admin(agent).install(name, source)


async def wait_until(predicate, *, timeout: float = 8.0, interval: float = 0.05) -> Any:
    """轮询直到 predicate 返回真值；超时抛 AssertionError（带最后值）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last = None
    while asyncio.get_running_loop().time() < deadline:
        last = predicate()
        if inspect_awaitable(last):
            last = await last
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"条件在 {timeout}s 内没有满足（最后值: {last!r}）")


def inspect_awaitable(value: Any) -> bool:
    import inspect

    return inspect.isawaitable(value)


MODULE_BODY = '''
from agile_base import AgileModule, AgileContext

module = AgileModule("{name}", "{description}")

@module.vfsContentFunc("{path}", cacheStrategy="{cache}", description="{description}")
def content(_path):
    return {value!r}

def get_agile_module():
    return module
'''


def simple_module(
    name: str = "m",
    path: str = "/m/state",
    value: str = "hello",
    cache: str = "cache@10",
    description: str = "测试节点",
) -> str:
    return MODULE_BODY.format(
        name=name, path=path, value=value, cache=cache, description=description
    )
