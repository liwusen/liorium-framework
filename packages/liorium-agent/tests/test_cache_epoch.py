"""``CacheEpoch``：工具/schema 变化走 ``bumped``，外部删图走 ``invalidated``。"""

from __future__ import annotations

from liorium.agent.status import CacheEpoch


def test_invalidated_always_increments_and_keeps_fingerprints() -> None:
    epoch = CacheEpoch(value=3, tool_schema_fp="tools", prompt_fp="prompt")
    bumped = epoch.invalidated(reason="image_dropped:stream://a.png")

    assert bumped.value == 4
    assert bumped.tool_schema_fp == "tools"
    assert bumped.prompt_fp == "prompt"
    assert bumped.reason == "image_dropped:stream://a.png"
