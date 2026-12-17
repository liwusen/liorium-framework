from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from liorium.agent import RealmSpec
from liorium.core.errors import RealmError, VfsError
from liorium.core.ports import ToolDescriptor
from liorium.core.types import Binary, Image, Text
from liorium.monitor import MonitorRealm
from liorium.realm_base import JsonStateStore, RealmContext, RealmMessage, RealmTaskScope
from liorium.vfs import VfsNode, VirtualFileSystem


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


def _stream_dir(name: str, *children: VfsNode) -> VfsNode:
    return VfsNode(name=name, is_directory=True, children={child.name: child for child in children})


def _stream_file(name: str, payload: dict[str, Any] | str) -> VfsNode:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return VfsNode(name=name, content=Text(text), readonly=True)


def _stream_fixture() -> VirtualFileSystem:
    status = {
        "watch_id": "w-1",
        "state": "running",
        "source": "screen://0",
        "profile": "screen",
        "config_fingerprint": "fp",
        "created_at": "2026-12-11T10:00:00",
        "updated_at": "2026-12-11T10:01:00",
        "segment_count": 1,
        "last_segment_id": "s-1",
        "queue_depth": 2,
        "asr_status": "partial",
        "degraded_reasons": ["audio_gap"],
        "missing": ["frame"],
        "vfs": "stream://watches/w-1/",
        "delivery": {"pushed": 1, "pending": 0},
        "source_info": {"uri": "screen://0", "fps": 10},
        "events": [{"name": "source.ready", "data": {"fps": 10}, "at": "10:00:01"}],
    }
    metadata = {
        "segment_id": "s-1",
        "operation_id": "w-1",
        "owner_kind": "watch",
        "source": "screen://0",
        "profile": "screen",
        "timeline": {"start_ms": 1000, "end_ms": 4000},
        "config": {"segment": {"max_ms": 3000}},
        "processing": {"mode": "realtime", "analysis_fps": 2},
        "frames": [
            {
                "timestamp_ms": 1500,
                "file": "frames/0001.webp",
                "width": 320,
                "height": 180,
                "score": 0.8,
                "reasons": ["scene"],
                "full_resolution": "full_resolution/0001.png",
                "full_resolution_bytes": 2048,
            }
        ],
        "contact_sheet": {
            "file": "contact_sheet.webp",
            "width": 640,
            "height": 360,
            "format": "webp",
            "size_bytes": 1024,
        },
        "summary": "summary.md",
        "asr": [
            {
                "index": 0,
                "start_ms": 1000,
                "end_ms": 2500,
                "status": "done",
                "text": "你好",
                "segments": [{"start_ms": 1000, "end_ms": 2500, "text": "你好"}],
            }
        ],
        "acoustics": {"speech_ratio": 0.7, "events": []},
        "degraded": [],
        "missing": ["frame"],
        "drops": {"dropped_frames": 2},
    }
    manifest = {
        "process_id": "p-1",
        "source": "clip.mp4",
        "profile": "generic",
        "created_at": "2026-12-11T09:00:00",
        "expires_at": "2026-12-11T11:00:00",
        "segments": [
            {
                "segment_id": "s-2",
                "start_ms": 0,
                "end_ms": 2000,
                "metadata_uri": "stream://results/p-1/segments/s-2/metadata.json",
            }
        ],
        "summary_uri": "stream://results/p-1/summary.md",
        "degraded": ["analysis_skipped"],
        "missing": [],
    }
    result_metadata = {
        "segment_id": "s-2",
        "operation_id": "p-1",
        "owner_kind": "result",
        "source": "clip.mp4",
        "profile": "generic",
        "timeline": {"start_ms": 0, "end_ms": 2000},
        "config": {"analysis_fps": 2},
        "processing": {"mode": "offline"},
        "frames": [],
        "contact_sheet": None,
        "summary": None,
        "asr": [],
        "acoustics": {},
        "degraded": [],
        "missing": [],
        "drops": {},
    }
    stream = VirtualFileSystem(root_name="stream", owner_id="video")
    stream.root.children["profiles"] = _stream_dir(
        "profiles",
        _stream_file("screen.json", {"mode": "screen"}),
        _stream_file("generic.json", {"mode": "generic"}),
    )
    stream.root.children["watches"] = _stream_dir(
        "watches",
        _stream_dir(
            "w-1",
            _stream_file("status.json", status),
            _stream_dir(
                "segments",
                _stream_dir(
                    "s-1",
                    _stream_file("metadata.json", metadata),
                    _stream_file("contact_sheet.webp", "image"),
                    _stream_dir("full_resolution", _stream_file("0001.png", "image")),
                ),
            ),
        ),
    )
    stream.root.children["results"] = _stream_dir(
        "results",
        _stream_dir(
            "p-1",
            _stream_file("manifest.json", manifest),
            _stream_file("summary.md", "# 摘要\n\n处理完成。"),
            _stream_dir(
                "segments",
                _stream_dir("s-2", _stream_file("metadata.json", result_metadata)),
            ),
        ),
    )
    return stream


@pytest.mark.asyncio
async def test_stream_overview_and_detail(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    ctx.vfs.mount_vfs("/stream", _stream_fixture(), readonly=True)
    await realm.start(ctx)

    overview = await call(realm, "stream.overview")
    assert overview["available"] is True
    assert overview["counts"] == {"watches": 1, "results": 1}
    assert overview["profiles"] == ["generic", "screen"]
    assert overview["watches"][0]["watch_id"] == "w-1"
    assert overview["watches"][0]["state"] == "running"
    assert overview["watches"][0]["delivery"]["pushed"] == 1
    assert overview["results"][0]["process_id"] == "p-1"
    assert overview["results"][0]["segment_count"] == 1

    watch = await call(realm, "stream.detail", {"kind": "watch", "id": "w-1"})
    assert watch["status"]["asr_status"] == "partial"
    assert watch["segment_total"] == 1
    assert watch["config"] == {"segment": {"max_ms": 3000}}
    index = watch["segments"][0]
    assert index["vfs"] == "stream://watches/w-1/segments/s-1"
    assert index["metadata_uri"].endswith("/metadata.json")
    assert index["start_ms"] == 1000
    assert index["duration_ms"] == 3000
    assert index["frame_count"] == 1
    assert index["full_resolution_count"] == 1
    assert "frames" not in index and "contact_sheet_uri" not in index

    segment = (await call(
        realm, "stream.segment", {"kind": "watch", "id": "w-1", "segment_id": "s-1"}
    ))["segment"]
    assert segment["contact_sheet_uri"].endswith("/contact_sheet.webp")
    assert segment["summary_uri"].endswith("/summary.md")
    assert segment["frames"][0]["uri"].endswith("/frames/0001.webp")
    assert segment["frames"][0]["full_resolution_uri"].endswith("/full_resolution/0001.png")
    assert segment["asr_text"] == "[1000-2500ms] 你好"

    result = await call(realm, "stream.detail", {"kind": "result", "id": "p-1"})
    assert result["manifest"]["process_id"] == "p-1"
    assert result["summary"] == "# 摘要\n\n处理完成。"
    assert result["segments"][0]["frame_count"] == 0
    result_segment = (await call(
        realm, "stream.segment", {"kind": "result", "id": "p-1", "segment_id": "s-2"}
    ))["segment"]
    assert result_segment["contact_sheet_uri"] is None
    assert result_segment["summary_uri"] is None


@pytest.mark.asyncio
async def test_result_timeline_uses_manifest_without_segment_files(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    stream = _stream_fixture()
    result_dir = stream.root.children["results"].children["p-1"]
    del result_dir.children["segments"]
    ctx.vfs.mount_vfs("/stream", stream, readonly=True)
    await realm.start(ctx)

    result = await call(realm, "stream.detail", {"kind": "result", "id": "p-1"})
    assert result["segment_total"] == 1
    assert result["segments"][0]["segment_id"] == "s-2"
    assert result["segments"][0]["start_ms"] == 0
    assert result["segments"][0]["end_ms"] == 2000


@pytest.mark.asyncio
async def test_stream_timeline_index_is_cached_between_polls(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    ctx.vfs.mount_vfs("/stream", _stream_fixture(), readonly=True)
    await realm.start(ctx)

    original = realm._stream_json
    reads: list[str] = []

    async def counting(path: str):
        if path.endswith("/metadata.json"):
            reads.append(path)
        return await original(path)

    realm._stream_json = counting  # type: ignore[method-assign]
    await call(realm, "stream.detail", {"kind": "watch", "id": "w-1"})
    first = len(reads)
    assert first == 2  # s-1 index + latest config
    await call(realm, "stream.detail", {"kind": "watch", "id": "w-1"})
    assert len(reads) == first  # index + latest config are both cached


@pytest.mark.asyncio
async def test_stream_actions_without_mount_and_bad_params(tmp_path: Path) -> None:
    realm, ctx, _harness = await build_realm(tmp_path)
    await realm.start(ctx)
    overview = await call(realm, "stream.overview")
    assert overview["available"] is False
    assert overview["watches"] == []

    with pytest.raises(RealmError, match="kind"):
        await call(realm, "stream.detail", {"kind": "other", "id": "w-1"})
    with pytest.raises(RealmError, match="合法"):
        await call(realm, "stream.detail", {"kind": "watch", "id": "../x"})
    with pytest.raises(RealmError, match="segment_id"):
        await call(
            realm, "stream.segment", {"kind": "watch", "id": "w-1", "segment_id": "../x"}
        )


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
