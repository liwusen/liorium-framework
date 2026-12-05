"""常驻 worker：加载 / VFS / 动态节点 / reload / 崩溃重启 / 强杀 / 路径冲突。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from liorium.core.types import Text

from agile_helpers import admin, agile_realm, build_agent, install, simple_module, wait_until


async def test_load_content_status_logs_and_unload(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        result = await install(agent, "m", simple_module(value="hello"))
        assert result["ok"], result
        worker = agile_realm(agent).runtime.workers["m"]
        assert worker.pid and worker.status == "loaded"
        assert await agent.vfs.read_text("/m/state") == "hello"

        status = await agent.vfs.read_text("/agile/m/status")
        assert "状态: loaded" in status and "content: /m/state" in status
        source = await agent.vfs.read_text("/agile/modules/m.py")
        assert "AgileModule" in source
        logs = await agent.vfs.read_text("/agile/m/log/all")
        assert "模块加载成功" in logs
        overview = await agent.vfs.read_text("/agile/status")
        assert "- m [loaded]" in overview

        assert (await admin(agent).unload("m"))["ok"]
        assert await agent.vfs.stat("/m/state") is None
        assert await agent.vfs.stat("/agile/m/status") is None
        assert "m" not in agile_realm(agent).runtime.workers
    finally:
        await agent.close()


async def test_write_and_edit_hooks_receive_node_view(tmp_path):
    source = '''
from agile_base import AgileModule, AgileContext
module = AgileModule("rw", "读写")

@module.vfsContentFunc("/rw/state", description="读写节点")
def content(_path):
    return "原始"

@module.vfsWriteHook("/rw/state")
def on_write(node, content, agile: AgileContext):
    agile.storage.set("write_path", node.path)
    agile.storage.set("write_name", node.name)
    agile.storage.set("write_text", getattr(content, "text", None))

@module.vfsEditHook("/rw/state")
def on_edit(node, old, kwargs, agile: AgileContext):
    agile.storage.set("edit", [old, kwargs.get("new")])

def get_agile_module():
    return module
'''
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "rw", source))["ok"]
        await agent.vfs.write_async("/rw/state", Text("新内容"))
        await agent.vfs.edit("/rw/state", "原", "改")
        storage = agile_realm(agent).runtime.storage_dir / "rw.json"
        data = json.loads(storage.read_text(encoding="utf-8"))
        assert data["write_path"] == "/rw/state"
        assert data["write_text"] == "新内容"
        assert data["edit"] == ["原", "改"]
    finally:
        await agent.close()


async def test_dynamic_nodes_from_onload(tmp_path):
    source = '''
from agile_base import AgileModule, AgileContext
module = AgileModule("dyn", "动态节点")
_calls = {"n": 0}

@module.onloadHook()
async def boot(agile: AgileContext):
    def content(_path):
        _calls["n"] += 1
        return f"dyn{_calls['n']}"

    async def on_write(node, content):
        agile.storage.set("written", [node.path, getattr(content, "text", None)])

    await agile.vfs_write_symbolic("/dyn/state", content, description="动态内容")
    await agile.vfs_set_write_handler("/dyn/state", on_write)
    await agile.vfs_write("/dyn/plain", "plain-text")

def get_agile_module():
    return module
'''
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "dyn", source))["ok"]
        assert await agent.vfs.read_text("/dyn/state") == "dyn1"
        await agent.vfs.write_async("/dyn/state", Text("written"))
        data = json.loads(
            (agile_realm(agent).runtime.storage_dir / "dyn.json").read_text(encoding="utf-8")
        )
        assert data["written"] == ["/dyn/state", "written"]
        assert await agent.vfs.read_text("/dyn/plain") == "plain-text"
        await agile_realm(agent).runtime.delete_node("/dyn/plain", module="dyn")
        assert await agent.vfs.stat("/dyn/plain") is None
    finally:
        await agent.close()


async def test_reload_keeps_storage_and_limit_and_uses_new_code(tmp_path):
    v1 = '''
from agile_base import AgileModule, AgileContext
module = AgileModule("v", "v1")

@module.vfsContentFunc("/v/state")
def state(_path, agile: AgileContext):
    return f"v1:{agile.storage.get('n', 0)}"

@module.registerInterval(1)
def tick(agile: AgileContext):
    agile.storage.set("n", agile.storage.get("n", 0) + 1)

def get_agile_module():
    return module
'''
    v2 = v1.replace("v1:", "v2:").replace('"v1"', '"v2"')
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "v", v1))["ok"]
        assert (await admin(agent).limit("v", 5))["ok"]
        await asyncio.sleep(2.3)
        before = await agent.vfs.read_text("/v/state")
        assert before.startswith("v1:") and int(before.split(":")[1]) >= 1

        assert (await install(agent, "v", v2))["ok"]
        after = await agent.vfs.read_text("/v/state")
        assert after.startswith("v2:")
        assert int(after.split(":")[1]) >= 1  # storage 跨 reload 保留
        assert agile_realm(agent).runtime.workers["v"].tpm_limit == 5
        assert (agile_realm(agent).runtime.limits_dir / "v.limit").read_text() == "5"
    finally:
        await agent.close()


async def test_path_conflict_does_not_break_existing_module(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "one", simple_module("one", "/shared/x", "one")))["ok"]
        result = await install(agent, "two", simple_module("two", "/shared/x", "two"))
        assert result["ok"] is False
        assert "路径冲突" in result["message"]
        assert await agent.vfs.read_text("/shared/x") == "one"
    finally:
        await agent.close()


async def test_crash_triggers_bounded_restart(tmp_path):
    agent = build_agent(tmp_path, config={"max_restarts": 2})
    await agent.start()
    try:
        assert (await install(agent, "c", simple_module("c", "/c/x", "v")))["ok"]
        worker = agile_realm(agent).runtime.workers["c"]
        first_pid = worker.pid
        os.kill(first_pid, 9)
        await wait_until(lambda: worker.pid not in (None, first_pid) and worker.restarts >= 1)
        await wait_until(lambda: worker.status == "loaded")
        assert await agent.vfs.read_text("/c/x") == "v"
    finally:
        await agent.close()


async def test_restart_exhaustion_enters_error(tmp_path):
    agent = build_agent(tmp_path, config={"max_restarts": 0})
    await agent.start()
    try:
        assert (await install(agent, "c", simple_module("c", "/c/x", "v")))["ok"]
        worker = agile_realm(agent).runtime.workers["c"]
        os.kill(worker.pid, 9)
        await wait_until(lambda: worker.status == "error")
        text = await agent.vfs.read_text("/c/x")
        assert "模块不可用" in text
    finally:
        await agent.close()


async def test_unload_is_bounded_when_onunload_hangs(tmp_path):
    source = '''
import asyncio
from agile_base import AgileModule
module = AgileModule("hang", "hang")

@module.onunloadHook()
async def bye():
    await asyncio.sleep(30)

def get_agile_module():
    return module
'''
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "hang", source))["ok"]
        started = time.monotonic()
        assert (await admin(agent).unload("hang"))["ok"]
        assert time.monotonic() - started < 8
    finally:
        await agent.close()



async def test_start_timeout_kills_a_blocked_worker(tmp_path):
    import psutil

    source = "while True:\n    pass\n"
    agent = build_agent(tmp_path, config={"start_timeout": 1.0})
    await agent.start()
    try:
        started = time.monotonic()
        result = await install(agent, "blocked", source)
        assert result["ok"] is False
        assert time.monotonic() - started < 8
        worker = agile_realm(agent).runtime.workers["blocked"]
        pid = worker.pid or (worker._proc.pid if worker._proc else None)  # noqa: SLF001
        if pid:
            assert not psutil.pid_exists(pid)
        assert worker.status == "error"
    finally:
        await agent.close()


async def test_processor_rpc_path_forwards_and_releases(tmp_path, monkeypatch):
    import liorium.processor as processor_pkg

    calls: list[tuple] = []

    class Lease:
        _acquired = False
        _released = False

        async def acquire(self):
            self._acquired = True
            calls.append(("acquire",))

        async def wait_until_ready(self, timeout=None):
            calls.append(("ready", timeout))

        async def invoke(self, data, *, timeout=None):
            calls.append(("invoke", data, timeout))
            return {"echo": data}

        def release(self):
            self._released = True
            calls.append(("release",))

    class Manager:
        def bind_loop(self):
            pass

        def require(self, name, requirer, *, config=None):
            calls.append(("require", name, requirer, config))
            return Lease()

    monkeypatch.setattr(processor_pkg, "get_processor_manager", lambda: Manager())
    source = '''
from agile_base import AgileModule, AgileContext
module = AgileModule("proc", "processor")

@module.onloadHook()
async def boot(agile: AgileContext):
    out = await agile.processor(
        "ECHO", {"a": [1, 2, 3]}, config={"size": "4B"}, timeout=2, wait_timeout=3
    )
    agile.storage.set("out", out)

def get_agile_module():
    return module
'''
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "proc", source))["ok"]
        await wait_until(
            lambda: "out" in json.loads(
                (agile_realm(agent).runtime.storage_dir / "proc.json").read_text(
                    encoding="utf-8"
                )
            )
        )
        data = json.loads(
            (agile_realm(agent).runtime.storage_dir / "proc.json").read_text(
                encoding="utf-8"
            )
        )
        assert data["out"] == {"echo": {"a": [1, 2, 3]}}
        assert ("require", "ECHO", "agile:agile", {"size": "4B"}) in calls
        assert ("invoke", {"a": [1, 2, 3]}, 2) in calls
        assert ("release",) in calls
    finally:
        await agent.close()


async def test_reset_dialog_keeps_modules_storage_limits_and_muted(tmp_path):
    from liorium.agent import Bucket

    source = '''
from agile_base import AgileModule, AgileContext, Mute
module = AgileModule("keep", "keep")

@module.vfsContentFunc("/keep/state")
def content(_path, agile: AgileContext):
    return str(agile.storage.get("n", 0))

@module.onPush()
async def policy(entry, agile: AgileContext):
    return Mute(reason="r", group="g")

def get_agile_module():
    return module
'''
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "keep", source))["ok"]
        assert (await admin(agent).limit("keep", 9))["ok"]
        storage = agile_realm(agent).runtime.storage_dir / "keep.json"
        storage.write_text('{"n": 5}', encoding="utf-8")

        agent.push("x", id="mute1", bucket=Bucket.ENVIRONMENT, origin="any")
        await wait_until(lambda: agent.vfs.exists("/agile/muted/agile/mute1.json"))

        await agent.reset_dialog()
        assert agile_realm(agent).runtime.workers["keep"].status == "loaded"
        assert await agent.vfs.read_text("/keep/state") == "5"
        assert storage.is_file()
        assert (agile_realm(agent).runtime.limits_dir / "keep.limit").read_text() == "9"
        assert agent.vfs.exists("/agile/muted/agile/mute1.json")
    finally:
        await agent.close()


async def test_one_module_crash_does_not_affect_another(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "one", simple_module("one", "/one/x", "one")))["ok"]
        assert (await install(agent, "two", simple_module("two", "/two/x", "two")))["ok"]
        pid = agile_realm(agent).runtime.workers["one"].pid
        os.kill(pid, 9)
        await asyncio.sleep(0.3)
        assert await agent.vfs.read_text("/two/x") == "two"  # 另一个模块不受影响
        await wait_until(
            lambda: agile_realm(agent).runtime.workers["one"].status == "loaded"
        )
        assert await agent.vfs.read_text("/one/x") == "one"
    finally:
        await agent.close()


async def test_rate_limit_sliding_window_and_persistence(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "rl", simple_module("rl", "/rl/x", "v")))["ok"]
        runtime = agile_realm(agent).runtime
        assert (await admin(agent).limit("rl", 2))["ok"]
        runtime.check_limit("rl")
        runtime.check_limit("rl")
        with pytest.raises(RuntimeError, match="超过每分钟上限"):
            runtime.check_limit("rl")
        assert (runtime.limits_dir / "rl.limit").read_text() == "2"

        assert (await admin(agent).reload("rl"))["ok"]
        assert runtime.workers["rl"].tpm_limit == 2
        # 新实例窗口清空：前两次仍允许
        runtime.check_limit("rl")
    finally:
        await agent.close()
