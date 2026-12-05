"""Agile 使用文档随包发布，并挂载到 ``agent://docs/agile``。"""

from __future__ import annotations

from pathlib import Path

from liorium.agile import DOCS_PREFIX, DOC_URI

from agile_helpers import agile_realm, build_agent


async def test_docs_are_mounted_readonly(tmp_path: Path) -> None:
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert DOCS_PREFIX in agent.vfs.mounts
        mount = agent.vfs.mounts[DOCS_PREFIX]
        assert mount.readonly is True

        text = await agent.vfs.read_text(f"{DOCS_PREFIX}/AGILE.md")
        assert text.startswith("# Agile 模块")
        assert "AgileModule" in text
        assert DOC_URI in agile_realm(agent).prompt_fragment()
    finally:
        await agent.close()
