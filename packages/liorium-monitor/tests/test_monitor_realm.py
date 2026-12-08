from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from liorium.agent import RealmSpec
from liorium.core.errors import RealmError, VfsError
from liorium.core.ports import ToolDescriptor
from liorium.core.types import Binary, Image, Text
from liorium.monitor import MonitorRealm
from liorium.realm_base import JsonStateStore, RealmContext, RealmMessage, RealmTaskScope
from liorium.vfs import VirtualFileSystem


class FakeHarness:
    def __init__(self, *, slow: bool = False) -> None:
        self.slow = slow
        self.invocations: list[tuple[str, dict[str, Any]]] = []

    def info(self) -> dict[str, Any]:
        return {"agent_id": "alice", "thread_id": "t1", "realms": ["monitor"]}

    def list_tools(self) -> list[ToolDescriptor]:
        return [
            ToolDescriptor(name="echo", description="echo", schema={"type": "object"}),
            ToolDescriptor(name="execute", description="shell", schema={}),
            ToolDescriptor(name="slow", description="slow", schema={}),
            ToolDescriptor(name="big", description="big", schema={}),
        ]

    def status(self) -> dict[str, Any]:
        return {
            "agent_id": "alice",
            "realms": [{"id": "monitor", "state": "running"}],
            "usage": {"input_tokens": 1},
        }

    async def usage(self) -> dict[str, Any]:
        return {"model": "fake::m", "totals": {"input_tokens": 1}}

    def queues(self) -> dict[str, Any]:
        return {"queue_depth": 1, "buckets": [{"id": "major", "count": 1}], "items": []}

    def system_prompts(self) -> dict[str, Any]:
        return {
            "text": "rules",
            "fingerprint": "fp",
            "parts": [{"source": "builtin:rules", "label": "规则", "kind": "builtin", "text": "rules"}],
        }

    def realm_detail(self, realm_id: str) -> dict[str, Any]:
        return {"id": realm_id, "state": "running", "config": {"token": "***"}}

    async def invoke_tool(
        self, name: str, args: dict[str, Any], *, allow_execute: bool = False
    ) -> Any:
        self.invocations.append((name, dict(args)))
        if name == "execute":
            return {"executed": args, "allow_execute": allow_execute}
        if name == "slow":
            self.slow = True
            await asyncio.Event().wait()
        if name == "big":
            return "x" * 100
        if name == "echo":
            return {"echo": args}
        raise RuntimeError(f"unknown tool {name}")


async def build_vfs() -> VirtualFileSystem:
    vfs = VirtualFileSystem(root_name="root")
    await vfs.write("/docs/a.txt", Text("hello world"))
    await vfs.write("/img.png", Image(b"\x89PNG\r\n", "image/png"))
    await vfs.write("/bin.dat", Binary(b"\x00\x01\x02", "application/octet-stream"))
    await vfs.write("/dir/x.txt", Text("x"))
    todo = VirtualFileSystem(root_name="todo")
    await todo.write("/todo.md", Text("todo"))
    vfs.mount_vfs("/todo", todo, readonly=False)
    return vfs


async def build_realm(
    tmp_path: Path, *, config: dict[str, Any] | None = None
) -> tuple[MonitorRealm, RealmContext, FakeHarness]:
    realm = MonitorRealm(RealmSpec(id="monitor", config=config or {}))
    harness = FakeHarness()
    ctx = RealmContext(
        realm_id="monitor",
        vfs=await build_vfs(),
        state=JsonStateStore(tmp_path / "state.json", realm_id="monitor"),
        config=config or {},
        agent_id="alice",
        inbox_dir=tmp_path / "inbox",
        conversation_id="alice",
        tasks=RealmTaskScope(log_name="test.monitor"),
        harness=harness,
    )
    return realm, ctx, harness


async def call(realm: MonitorRealm, name: str, data: dict[str, Any] | None = None) -> Any:
    return await realm.on_message(RealmMessage("monitor", name, data or {}))


@pytest.mark.asyncio
async def test_harness_actions(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    await realm.start(ctx)
    info = await call(realm, "harness.info")
    status = await call(realm, "harness.status")
    usage = await call(realm, "harness.usage")
    realms = await call(realm, "harness.realms")
    realm_detail = await call(realm, "harness.realm", {"id": "monitor"})
    queues = await call(realm, "harness.queues")
    prompts = await call(realm, "harness.prompts")
    assert info["agent_id"] == "alice"
    assert info["conversation"] == "alice"
    assert info["inbox_dir"] == str(tmp_path / "inbox")
    assert status["agent_id"] == "alice"
    assert usage["model"] == "fake::m"
    assert realms["realms"][0]["state"] == "running"
    assert realm_detail["realm"]["state"] == "running"
    assert queues["buckets"][0]["id"] == "major"
    assert prompts["parts"][0]["source"] == "builtin:rules"


@pytest.mark.asyncio
async def test_tools_list_and_job_roundtrip(tmp_path: Path) -> None:
    realm, ctx, harness = await build_realm(tmp_path)
    await realm.start(ctx)
    listing = await call(realm, "tools.list")
    by_name = {item["name"]: item for item in listing["tools"]}
    assert by_name["execute"]["invokable"] is True
    assert by_name["echo"]["invokable"] is True

    started = await call(realm, "tools.invoke", {"name": "echo", "args": {"a": 1}})
    job_id = started["job_id"]
    job = await _wait_job(realm, job_id)
    assert job["state"] == "done"
    assert job["result"] == {"echo": {"a": 1}}
    assert harness.invocations == [("echo", {"a": 1})]

    execute = await call(
        realm, "tools.invoke", {"name": "execute", "args": {"command": "echo hi"}}
    )
    execute_job = await _wait_job(realm, execute["job_id"])
    assert execute_job["state"] == "done"
    assert execute_job["result"]["allow_execute"] is True


@pytest.mark.asyncio
async def test_tools_invoke_rejections(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    await realm.start(ctx)
    with pytest.raises(RealmError, match="工具不存在"):
        await call(realm, "tools.invoke", {"name": "nope", "args": {}})
    with pytest.raises(RealmError, match="args"):
        await call(realm, "tools.invoke", {"name": "echo", "args": []})


@pytest.mark.asyncio
async def test_job_concurrency_and_truncation(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(
        tmp_path, config={"max_concurrent_jobs": 1, "job_result_max_chars": 10}
    )
    await realm.start(ctx)
    first = await call(realm, "tools.invoke", {"name": "slow", "args": {}})
    with pytest.raises(RealmError, match="并发"):
        await call(realm, "tools.invoke", {"name": "echo", "args": {}})
    await asyncio.sleep(0.01)
    await ctx.tasks.cancel_all()
    job = await call(realm, "tools.job", {"id": first["job_id"]})
    assert job["job"]["state"] == "cancelled"

    realm2, ctx2, _harness2 = await build_realm(tmp_path, config={"job_result_max_chars": 10})
    await realm2.start(ctx2)
    started = await call(realm2, "tools.invoke", {"name": "big", "args": {}})
    job = await _wait_job(realm2, started["job_id"])
    assert job["state"] == "done"
    assert job["result_truncated"] is True
    assert job["result_size"] == 100
    assert job["result"] == "x" * 10


@pytest.mark.asyncio
async def test_vfs_actions(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path, config={"max_read_bytes": 4})
    await realm.start(ctx)

    listing = await call(realm, "vfs.list", {"path": "/"})
    names = {node["name"]: node for node in listing["nodes"]}
    assert names["docs"]["is_directory"] is True
    assert names["todo"]["is_mount_point"] is True
    assert names["img.png"]["content_kind"] == "image"

    stat = await call(realm, "vfs.stat", {"path": "todo://todo.md"})
    assert stat["node"]["path"] == "/todo/todo.md"
    assert stat["node"]["content_kind"] == "text"

    text = await call(realm, "vfs.read", {"path": "/docs/a.txt"})
    assert text == {"kind": "text", "text": "hell", "size": 11, "truncated": True}

    image = await call(realm, "vfs.read", {"path": "/img.png"})
    assert image["too_large"] is True
    assert "base64" not in image

    binary = await call(realm, "vfs.read", {"path": "/bin.dat"})
    assert binary["kind"] == "binary"
    assert binary["base64"] == "AAEC"

    await call(realm, "vfs.write", {"path": "/new.txt", "text": "hi"})
    assert (await call(realm, "vfs.read", {"path": "/new.txt"}))["text"] == "hi"
    await call(realm, "vfs.mkdir", {"path": "/newdir"})
    assert (await call(realm, "vfs.stat", {"path": "/newdir"}))["node"]["is_directory"] is True

    denied = await call(realm, "vfs.remove", {"path": "/dir"})
    assert denied == {"ok": False, "message": "/dir 不是空目录；需要 recursive=True"}
    removed = await call(realm, "vfs.remove", {"path": "/dir", "recursive": True})
    assert removed["ok"] is True

    found = await call(realm, "vfs.find", {"pattern": "*.md", "root": "todo://"})
    assert found["paths"] == ["/todo/todo.md"]

    mounts = await call(realm, "vfs.mounts")
    assert mounts["mounts"][0]["prefix"] == "/todo"


@pytest.mark.asyncio
async def test_unknown_action_and_bad_params(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    await realm.start(ctx)
    with pytest.raises(RealmError, match="unknown action"):
        await call(realm, "nope")
    with pytest.raises(RealmError, match="path"):
        await call(realm, "vfs.stat", {})
    with pytest.raises(VfsError):
        await call(realm, "vfs.stat", {"path": "/missing"})


async def _wait_job(realm: MonitorRealm, job_id: str) -> dict[str, Any]:
    for _ in range(100):
        job = (await call(realm, "tools.job", {"id": job_id}))["job"]
        if job["state"] != "running":
            return job
        await asyncio.sleep(0.01)
    raise AssertionError("job did not finish")
