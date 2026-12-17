"""Araya 与主 Agent 并发读写时的可读结果与 SQLite 完整性。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from araya_helpers import start_araya_realm, stop_araya_realm
from liorium.memory.araya import ArayaToolContext, build_araya_tools


async def _invoke(tool: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw = await tool.ainvoke(args)
    return json.loads(raw)


async def test_concurrent_maintenance_and_store_writes_keep_integrity(tmp_path: Path) -> None:
    realm, ctx, store = await start_araya_realm(tmp_path, chat_model=None)
    try:
        store.write("/notes/race.md", "初始内容", tags=["旧标签"])
        graph = realm.graph
        keep = await asyncio.to_thread(graph.add, "Alice", "person", description="人物")
        absorb = await asyncio.to_thread(graph.add, "Alicia", "person", description="同名")
        other = await asyncio.to_thread(graph.add, "Bob", "person")

        tools = {
            str(tool.name): tool
            for tool in build_araya_tools(
                ArayaToolContext(
                    realm=realm,
                    run_id="20261216_130000",
                    window_start=0.0,
                    scan_ts=1.0,
                )
            )
        }

        results = await asyncio.gather(
            _invoke(
                tools["araya_write_file"],
                {
                    "path": "/araya/private_data/race.md",
                    "content": "维护笔记",
                    "description": "private",
                },
            ),
            _invoke(tools["araya_set_tags"], {"path": "/notes/race.md", "tags": "新标签,人物"}),
            _invoke(tools["araya_graph_merge"], {"keep_id": keep.id, "absorb_id": absorb.id}),
            _invoke(
                tools["araya_relation_add"],
                {"source_id": keep.id, "target_id": other.id, "rel_type": "relates_to"},
            ),
            asyncio.to_thread(store.write, "/notes/main.md", "主 Agent 同时写入"),
            asyncio.to_thread(store.set_score_patch, "/notes/race.md", 0.05),
            asyncio.to_thread(store.set_tags, "/notes/race.md", ["主线程标签"], managed_by="agent"),
        )
        statuses = [results[index].get("status") for index in range(4)]
        assert all(status in ("ok", "error") for status in statuses)
        assert statuses[0] == "ok"
        assert statuses[1] in ("ok", "error")
        assert statuses[2] == "ok"
        assert results[4] is not None  # 主 Agent 写成功（MemoryNode）
        assert results[5] is not None and results[6] is not None

        # 合并后 absorb 消失，keep 保留，关系指向新目标且没有自环
        assert store.node("/notes/main.md") is not None
        assert store.node("/araya/private_data/race.md") is not None
        detail = await asyncio.to_thread(graph.detail, keep.id)
        assert detail is not None
        assert await asyncio.to_thread(graph.get, absorb.id) is None
        relation_types = {
            item.type for item in await asyncio.to_thread(graph.relations_of, keep.id)
        }
        assert "relates_to" in relation_types

        # SQLite 完整性 + 外键一致性（没有半事务 / 悬空边）
        integrity = store._one("PRAGMA integrity_check")  # noqa: SLF001
        assert integrity is not None and str(integrity[0]).lower() == "ok"
        assert store._all("PRAGMA foreign_key_check") == []  # noqa: SLF001
    finally:
        await stop_araya_realm(realm, ctx, store)


def test_changed_nodes_supports_offset(tmp_path: Path) -> None:
    from liorium.memory import SqliteMemoryStore

    store = SqliteMemoryStore(tmp_path / "memory" / "memory.sqlite")
    try:
        for index in range(4):
            store.write(f"/notes/{index}.md", f"内容 {index}")
        all_items = store.changed_nodes(0)
        assert len(all_items) >= 4
        assert store.changed_nodes(0, offset=1, limit=2) == all_items[1:3]
        assert store.changed_nodes(0, offset=len(all_items)) == []
    finally:
        store.close()
