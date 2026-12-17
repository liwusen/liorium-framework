"""onPush：Continue / Mute / Escalate / 单模块限制 / 并行 / 失败开放 / 超时。"""

from __future__ import annotations

import asyncio
import base64
import json
import time

from liorium.agent import Bucket
from liorium.core.types import ContextItem

from agile_helpers import agile_realm, build_agent, install, wait_until


POLICY = '''
import asyncio
from agile_base import AgileModule, AgileContext, Continue, Mute, Escalate

module = AgileModule("policy", "入站策略")

@module.onPush()
async def policy(entry, agile: AgileContext):
    agile.storage.set("last", {
        "id": entry.id, "text": entry.text, "bucket": entry.bucket,
        "flags": entry.flags, "origin": entry.origin,
        "timeout": entry.timeout, "context": list(entry.context),
    })
    kind = entry.origin
    if kind == "mute":
        return Mute(reason="不需要", group="g1")
    if kind == "escalate":
        return Escalate(bucket="major", reason="升级")
    if kind == "deny":
        return Escalate(bucket="immediate", reason="越权")
    if kind == "boom":
        raise RuntimeError("boom")
    if kind == "blocked-push":
        try:
            await agile.push("nested", bucket="major")
        except Exception as exc:
            agile.storage.set("blocked", type(exc).__name__)
        return Continue()
    if kind == "slow-mute":
        seconds = float(entry.context[0]["text"]) if entry.context else 0.2
        events = agile.storage.get("events", [])
        events.append(["start", entry.id, time.time()])
        agile.storage.set("events", events)
        await asyncio.sleep(seconds)
        events = agile.storage.get("events", [])
        events.append(["end", entry.id, time.time()])
        agile.storage.set("events", events)
        return Mute(reason="慢", group="slow")
    if kind == "sleep":
        await asyncio.sleep(float(entry.context[0]["text"]))
        return Continue()
    return Continue()

def get_agile_module():
    return module
'''.replace('import asyncio\n', 'import asyncio\nimport time\n', 1)


def storage_of(agent, name: str = "policy") -> dict:
    path = agile_realm(agent).runtime.storage_dir / f"{name}.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


async def next_frame(iterator, predicate, timeout=6.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("没有等到期望的事件帧")
        frame = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
        if predicate(frame):
            return frame


async def test_continue_keeps_entry_unchanged_and_runs_turn(tmp_path):
    agent = build_agent(tmp_path, responses=["收到"])
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream(ids=["u1"])
        iterator = subscription.__aiter__()
        try:
            agent.push(
                "hello",
                id="u1",
                bucket=Bucket.MAJOR,
                origin="user",
                timeout=30,
                context=[ContextItem(source="x", text="ctx", meta={"k": 1})],
            )
            await next_frame(iterator, lambda f: f.type in ("done", "error"))
        finally:
            await subscription.aclose()
        seen = storage_of(agent)["last"]
        assert seen["id"] == "u1" and seen["text"] == "hello"
        assert seen["bucket"] == "major" and seen["origin"] == "user"
        assert seen["timeout"] == 30
        assert seen["context"] == [{"source": "x", "text": "ctx", "meta": {"k": 1}}]
        assert len(agent.model_factory.model.calls) == calls_before + 1
    finally:
        await agent.close()


async def test_mute_writes_vfs_and_does_not_open_turn(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream(ids=["m1"])
        iterator = subscription.__aiter__()
        try:
            agent.push("skip", id="m1", bucket=Bucket.ENVIRONMENT, origin="mute")
            frame = await next_frame(iterator, lambda f: f.type == "input")
            assert frame.payload["state"] == "muted"
        finally:
            await subscription.aclose()
        assert len(agent.model_factory.model.calls) == calls_before
        record = json.loads(await agent.vfs.read_text("/agile/muted/agile/m1.json"))
        assert record["reason"] == "不需要" and record["group"] == "g1"
        assert await agent.vfs.stat("/m1") is None
    finally:
        await agent.close()


async def test_escalate_to_major_opens_turn(tmp_path):
    agent = build_agent(tmp_path, responses=["升级了"])
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream(ids=["e1"])
        iterator = subscription.__aiter__()
        try:
            agent.push("env", id="e1", bucket=Bucket.ENVIRONMENT, origin="escalate")
            await next_frame(iterator, lambda f: f.type in ("done", "error"))
        finally:
            await subscription.aclose()
        assert len(agent.model_factory.model.calls) == calls_before + 1
    finally:
        await agent.close()


async def test_escalate_immediate_is_denied_by_default(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream()
        iterator = subscription.__aiter__()
        try:
            agent.push("env", id="d1", bucket=Bucket.ENVIRONMENT, origin="deny")
            frame = await next_frame(iterator, lambda f: f.type == "realm")
            assert frame.payload["name"] == "agile.push.policy_denied"
            assert frame.payload["data"]["requested"] == "immediate"
        finally:
            await subscription.aclose()
        await asyncio.sleep(0.2)
        assert len(agent.model_factory.model.calls) == calls_before
        pending = agent._inbox.get("d1")
        assert pending is not None and pending.bucket is Bucket.ENVIRONMENT
    finally:
        await agent.close()


async def test_escalate_immediate_allowed_by_host_config(tmp_path):
    agent = build_agent(tmp_path, config={"max_escalate_bucket": "immediate"})
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream(ids=["i1"])
        iterator = subscription.__aiter__()
        try:
            agent.push("env", id="i1", bucket=Bucket.ENVIRONMENT, origin="deny")
            await next_frame(iterator, lambda f: f.type in ("done", "error"))
        finally:
            await subscription.aclose()
        assert len(agent.model_factory.model.calls) == calls_before + 1
    finally:
        await agent.close()


async def test_only_one_onpush_module_per_agent(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        second = POLICY.replace('AgileModule("policy"', 'AgileModule("other"')
        result = await install(agent, "other", second)
        assert result["ok"] is False
        assert "policy" in result["message"]
        assert agile_realm(agent).runtime.push_owner == "policy"
    finally:
        await agent.close()


async def test_push_inside_onpush_is_rejected(tmp_path):
    agent = build_agent(tmp_path, responses=["ok"])
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        agent.push("x", id="bp", bucket=Bucket.MAJOR, origin="blocked-push")
        await wait_until(lambda: "blocked" in storage_of(agent))
        assert storage_of(agent)["blocked"] == "RuntimeError"
    finally:
        await agent.close()


async def test_handler_exception_fails_open(tmp_path):
    agent = build_agent(tmp_path, responses=["still here"])
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream()
        iterator = subscription.__aiter__()
        try:
            agent.push("x", id="boom1", bucket=Bucket.MAJOR, origin="boom")
            frame = await next_frame(
                iterator,
                lambda f: f.type == "realm" and f.payload["name"] == "agile.push.failed",
            )
            assert frame.payload["data"]["id"] == "boom1"
            await next_frame(iterator, lambda f: f.type in ("done", "error"))
        finally:
            await subscription.aclose()
        assert len(agent.model_factory.model.calls) == calls_before + 1
    finally:
        await agent.close()


async def test_two_ids_run_in_parallel_and_are_both_muted(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        agent.push(
            "a", id="pa", bucket=Bucket.ENVIRONMENT, origin="slow-mute",
            context=[ContextItem(source="x", text="0.4")],
        )
        agent.push(
            "b", id="pb", bucket=Bucket.ENVIRONMENT, origin="slow-mute",
            context=[ContextItem(source="x", text="0.4")],
        )
        await wait_until(lambda: len(storage_of(agent).get("events", [])) >= 4)
        # 模块事件落盘 ≠ mute 记录写完（记录由宿主侧另写）：等两份记录都出现再断言，
        # 否则这条用例会随调度快慢随机失败。
        await wait_until(lambda: agent.vfs.exists("/agile/muted/agile/pa.json"))
        await wait_until(lambda: agent.vfs.exists("/agile/muted/agile/pb.json"))
        events = storage_of(agent)["events"]
        starts = [e for e in events if e[0] == "start"]
        ends = [e for e in events if e[0] == "end"]
        assert {e[1] for e in starts} == {"pa", "pb"}
        first_end = min(e[2] for e in ends)
        second_start = max(e[2] for e in starts)
        assert second_start < first_end  # 真实并行
        assert await agent.vfs.stat("/agile/muted/agile/pa.json")
        assert await agent.vfs.stat("/agile/muted/agile/pb.json")
    finally:
        await agent.close()


async def test_same_id_supersedes_old_decision(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        agent.push(
            "first", id="s1", bucket=Bucket.ENVIRONMENT, origin="slow-mute",
            context=[ContextItem(source="x", text="0.4")],
        )
        await asyncio.sleep(0.05)
        agent.push(
            "second", id="s1", bucket=Bucket.ENVIRONMENT, origin="slow-mute",
            context=[ContextItem(source="x", text="0.4")],
        )
        await wait_until(
            lambda: (agile_realm(agent).runtime.storage_dir / "policy.json").exists()
            and len(storage_of(agent).get("events", [])) >= 4
        )
        await wait_until(lambda: agent.vfs.exists("/agile/muted/agile/s1.json"))
        record = json.loads(await agent.vfs.read_text("/agile/muted/agile/s1.json"))
        assert record["text"] == "second"
    finally:
        await agent.close()


async def test_handler_timeout_does_not_swallow_entry(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        subscription = agent.stream(ids=["t1"])
        iterator = subscription.__aiter__()
        try:
            agent.push(
                "slow", id="t1", bucket=Bucket.MAJOR, origin="sleep",
                timeout=0.3, context=[ContextItem(source="x", text="1.5")],
            )
            frame = await next_frame(
                iterator,
                lambda f: f.type == "input" and f.payload.get("state") in ("expired", "delivered"),
                timeout=8,
            )
            assert frame.payload["state"] in ("expired", "delivered")
        finally:
            await subscription.aclose()
    finally:
        await agent.close()


AUTO_SOURCE = '''
from agile_base import AgileModule, AgileContext
module = AgileModule("autopush", "auto push")

@module.onloadHook()
async def boot(agile: AgileContext):
    entry_id = await agile.push(
        "auto-msg", id="auto1", bucket="major", auto=True,
        origin="module:auto", timeout=30,
        context=[{"source": "weather", "text": "24C", "meta": {"city": "SH"}}],
    )
    agile.storage.set("push_id", entry_id)
    try:
        await agile.push("bad", bucket="batched", auto=True)
    except Exception as exc:
        agile.storage.set("bad_auto", type(exc).__name__)

def get_agile_module():
    return module
'''


async def test_agile_push_full_parameters_and_auto(tmp_path):
    agent = build_agent(tmp_path, responses=["收到"])
    await agent.start()
    try:
        assert (await install(agent, "autopush", AUTO_SOURCE))["ok"]
        await wait_until(lambda: "push_id" in storage_of(agent, "autopush"))
        await wait_until(lambda: len(agent.model_factory.model.calls) >= 1)
        calls = agent.model_factory.model.calls
        blob = "\n".join(str(message.content) for message in calls[-1])
        assert "auto-msg" in blob and "24C" in blob
        data = storage_of(agent, "autopush")
        assert data["push_id"] == "auto1"
        assert data["bad_auto"] == "ValueError"
    finally:
        await agent.close()


CRASH_SOURCE = '''
import asyncio
from agile_base import AgileModule, AgileContext, Continue
module = AgileModule("crashpush", "crash push")

@module.onPush()
async def policy(entry, agile: AgileContext):
    await asyncio.sleep(1.0)
    return Continue()

def get_agile_module():
    return module
'''


async def test_worker_crash_during_push_fails_open(tmp_path):
    import os

    agent = build_agent(tmp_path, responses=["still delivered"])
    await agent.start()
    try:
        assert (await install(agent, "crashpush", CRASH_SOURCE))["ok"]
        calls = len(agent.model_factory.model.calls)
        agent.push("x", id="crash1", bucket=Bucket.MAJOR, origin="user")
        await asyncio.sleep(0.3)
        os.kill(agile_realm(agent).runtime.workers["crashpush"].pid, 9)
        await wait_until(lambda: len(agent.model_factory.model.calls) > calls)
    finally:
        await agent.close()


async def test_realm_disable_fails_open_for_inflight_push(tmp_path):
    agent = build_agent(tmp_path, responses=["delivered"])
    await agent.start()
    try:
        assert (await install(agent, "policy", POLICY))["ok"]
        calls = len(agent.model_factory.model.calls)
        agent.push(
            "x", id="inflight", bucket=Bucket.MAJOR, origin="sleep",
            context=[ContextItem(source="x", text="2.0")],
        )
        await asyncio.sleep(0.2)
        assert await agent.set_realm_enabled("agile", False) is False
        await wait_until(lambda: len(agent.model_factory.model.calls) > calls, timeout=10)
    finally:
        await agent.close()


# ---------------------------------------------------------------------------
# 图片引用（计划 §8.1）：普通 push 经 Agile 也不能丢图
# ---------------------------------------------------------------------------

IMAGE_POLICY = '''
from agile_base import AgileModule, AgileContext, Continue, Mute

module = AgileModule("images", "图片入站")

@module.onPush()
async def images(entry, agile: AgileContext):
    agile.storage.set("seen", {
        "id": entry.id,
        "images": list(entry.images),
        "videos": list(entry.videos),
        "audios": list(entry.audios),
        "context": [dict(item) for item in entry.context],
    })
    if entry.origin == "mute-image":
        return Mute(reason="不需要", group="img")
    return Continue()

def get_agile_module():
    return module
'''

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
"""真实可解码的 1×1 PNG（mm_bridge 请求期会先校验再 base64）。"""


def _mount_stream_image(agent, uri: str) -> None:
    from liorium.core.types import Image as VfsImage
    from liorium.vfs.node import VfsNode

    scheme, _, rest = uri.partition("://")
    parts = [part for part in rest.split("/") if part]
    root = VfsNode(name=scheme, is_directory=True)
    cursor = root
    for name in parts[:-1]:
        child = VfsNode(name=name, is_directory=True)
        cursor.add_child(child)
        cursor = child
    cursor.add_child(VfsNode(name=parts[-1], content=VfsImage(data=PNG_BYTES, mime="image/png")))
    agent.vfs.mount_node(f"/{scheme}", root)


async def test_continue_keeps_image_refs_through_gateway_and_turn(tmp_path):
    """onPush 看到 images；Continue 投递后模型请求里也有图片块（引用不丢）。"""
    from langchain_core.messages import HumanMessage

    agent = build_agent(tmp_path, responses=["看到了"])
    await agent.start()
    uri = "stream://watches/w1/frame.png"
    try:
        assert (await install(agent, "images", IMAGE_POLICY))["ok"]
        _mount_stream_image(agent, uri)
        subscription = agent.stream(ids=["i1"])
        iterator = subscription.__aiter__()
        try:
            agent.push(
                "看这一段",
                id="i1",
                bucket=Bucket.MAJOR,
                images=[uri],
                videos=["stream://watches/w1/clip.mp4"],
                audios=["stream://watches/w1/audio.wav"],
            )
            await next_frame(iterator, lambda f: f.type in ("done", "error"))
        finally:
            await subscription.aclose()

        seen = storage_of(agent, "images")["seen"]
        assert seen["id"] == "i1" and seen["images"] == [uri]
        assert seen["videos"] == ["stream://watches/w1/clip.mp4"]
        assert seen["audios"] == ["stream://watches/w1/audio.wav"]

        user = next(
            message
            for message in reversed(agent.model_factory.model.calls[0])
            if isinstance(message, HumanMessage)
        )
        assert any(
            isinstance(block, dict) and block.get("type") == "image_url"
            for block in user.content
        )
        assert agent.artifacts.list_ids() == []
    finally:
        await agent.close()


async def test_mute_record_preserves_image_refs(tmp_path):
    """Mute 写进 VFS 的记录带图片引用（不是字节）。"""
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "images", IMAGE_POLICY))["ok"]
        subscription = agent.stream(ids=["m1"])
        iterator = subscription.__aiter__()
        try:
            agent.push(
                "skip",
                id="m1",
                bucket=Bucket.MAJOR,
                origin="mute-image",
                images=["stream://watches/w1/frame.png"],
                videos=["stream://watches/w1/clip.mp4"],
                audios=["stream://watches/w1/audio.wav"],
            )
            await next_frame(iterator, lambda f: f.payload.get("state") == "muted")
        finally:
            await subscription.aclose()
        record = json.loads(await agent.vfs.read_text("/agile/muted/agile/m1.json"))
        assert record["extra"]["images"] == ["stream://watches/w1/frame.png"]
        assert record["extra"]["videos"] == ["stream://watches/w1/clip.mp4"]
        assert record["extra"]["audios"] == ["stream://watches/w1/audio.wav"]
        assert "data:image" not in json.dumps(record)
    finally:
        await agent.close()
