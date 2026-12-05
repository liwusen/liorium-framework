"""两 Agent 隔离；migration 工具；空载不启动 worker / 不改变 push。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from liorium.agent import Bucket
from liorium.agile import migrate as migrate_mod
from liorium.agile.migrate import migrate

from agile_helpers import agile_realm, build_agent, install, simple_module, wait_until


async def test_two_agents_are_fully_isolated(tmp_path):
    a = build_agent(tmp_path / "a", agent_id="a", responses=["a"])
    b = build_agent(tmp_path / "b", agent_id="b", responses=["b"])
    await a.start()
    await b.start()
    try:
        assert (await install(a, "m", simple_module("m", "/m/x", "from-a")))["ok"]
        assert (await install(b, "m", simple_module("m", "/m/x", "from-b")))["ok"]
        assert await a.vfs.read_text("/m/x") == "from-a"
        assert await b.vfs.read_text("/m/x") == "from-b"

        worker_a = agile_realm(a).runtime.workers["m"]
        os.kill(worker_a.pid, 9)
        await asyncio.sleep(0.3)
        assert await b.vfs.read_text("/m/x") == "from-b"

        calls_b = len(b.model_factory.model.calls)
        a.push("hello", id="a-only", bucket=Bucket.MAJOR)
        await asyncio.sleep(0.5)
        assert len(b.model_factory.model.calls) == calls_b
        assert (agile_realm(a).runtime.storage_dir / "m.json").exists() is False
    finally:
        await a.close()
        await b.close()


async def test_empty_load_starts_no_worker_and_keeps_push_behavior(tmp_path):
    agent = build_agent(tmp_path, responses=["回复"])
    await agent.start()
    try:
        realm = agile_realm(agent)
        assert realm.runtime.workers == {}
        calls = len(agent.model_factory.model.calls)
        agent.push("env", id="e", bucket=Bucket.ENVIRONMENT)
        await asyncio.sleep(0.2)
        assert len(agent.model_factory.model.calls) == calls
        assert agent._inbox.get("e") is not None

        agent.push("major", id="m", bucket=Bucket.MAJOR)
        await asyncio.sleep(0.5)
        assert len(agent.model_factory.model.calls) == calls + 1
    finally:
        await agent.close()


def _faust_tree(root: Path) -> Path:
    modules = root / "agile-modules"
    storage = root / "plugin_data" / "agile-engine"
    modules.mkdir(parents=True)
    storage.mkdir(parents=True)
    (modules / "a.py").write_text(
        "from agile_base import AgileModule\n"
        "module = AgileModule('a', 'migrated')\n"
        "@module.vfsContentFunc('/a/state')\n"
        "def state(_path):\n"
        "    return 'migrated'\n"
        "def get_agile_module():\n"
        "    return module\n",
        encoding="utf-8",
    )
    (modules / "b.py.disabled").write_text("print('b')\n", encoding="utf-8")
    (modules / "a.limit").write_text("7", encoding="utf-8")
    (storage / "a.json").write_text('{"n": 3}', encoding="utf-8")
    return root


def test_migrate_copies_modules_disabled_storage_and_limit(tmp_path):
    source = _faust_tree(tmp_path / "faust")
    inbox = tmp_path / "agent"
    report = migrate(source, inbox)
    assert report.ok
    target = inbox / "agile"
    assert (target / "modules" / "a.py").is_file()
    assert (target / "modules" / "b.py.disabled").is_file()
    assert (target / "storage" / "a.json").read_text() == '{"n": 3}'
    assert (target / "limits" / "a.limit").read_text() == "7"

    again = migrate(source, inbox)
    assert not again.copied and again.skipped
    forced = migrate(source, inbox, force=True)
    assert forced.copied


def test_migrate_cli_exit_codes(tmp_path):
    source = _faust_tree(tmp_path / "faust")
    inbox = tmp_path / "agent"
    assert migrate_mod.main(["--source", str(source), "--agent-inbox", str(inbox)]) == 0
    assert migrate_mod.main(["--source", str(tmp_path / "missing"), "--agent-inbox", str(inbox)]) == 1


async def test_bad_module_does_not_block_other_modules(tmp_path):
    inbox = tmp_path / "agent-t"
    source = _faust_tree(tmp_path / "faust2")
    (source / "agile-modules" / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    assert migrate(source, inbox).ok
    agent = build_agent(tmp_path, responses=["ok"])
    await agent.start()
    try:
        realm = agile_realm(agent)
        await wait_until(lambda: realm.runtime.workers)
        assert realm.runtime.workers["bad"].status == "error"  # 加载失败不阻塞其它模块
        bad = realm.runtime.format_status("bad")
        assert "error" in bad
        assert realm.runtime.workers["a"].status == "loaded"
        assert (await install(agent, "good", simple_module("good", "/g/x", "ok")))["ok"]
        assert await agent.vfs.read_text("/g/x") == "ok"
        assert realm.runtime._read_limit("a") == 7
    finally:
        await agent.close()


async def test_disabling_agile_stops_workers_and_restores_push(tmp_path):
    import psutil

    from liorium.agent import Bucket

    agent = build_agent(tmp_path, responses=["ok"])
    await agent.start()
    try:
        assert (await install(agent, "m", simple_module("m", "/m/x", "v")))["ok"]
        worker = agile_realm(agent).runtime.workers["m"]
        pid = worker.pid
        calls = len(agent.model_factory.model.calls)

        assert await agent.set_realm_enabled("agile", False) is False
        assert not psutil.pid_exists(pid)
        assert await agent.vfs.stat("/m/x") is None

        agent.push("plain", id="after-disable", bucket=Bucket.MAJOR)
        await wait_until(lambda: len(agent.model_factory.model.calls) == calls + 1)
    finally:
        await agent.close()
