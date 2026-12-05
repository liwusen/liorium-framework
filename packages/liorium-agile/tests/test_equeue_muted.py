"""equeue：三处 pending 的查询 / 撤回；muted 记录与确定性摘要。"""

from __future__ import annotations

import asyncio
import json

from liorium.agent import Bucket
from liorium.core.types import ContextItem

from agile_helpers import agile_realm, build_agent, install, wait_until
from liorium.agile import format_digest


SOURCE = '''
import asyncio
from agile_base import AgileModule, AgileContext, Continue, Mute

module = AgileModule("q", "队列")

@module.onPush()
async def policy(entry, agile: AgileContext):
    if entry.origin == "slow":
        await asyncio.sleep(float(entry.context[0]["text"]) if entry.context else 0.4)
        return Mute(reason="慢速", group="slow")
    if entry.origin == "mute-now":
        return Mute(reason="立即", group="g")
    return Continue()

def get_agile_module():
    return module
'''


async def next_input(iterator, entry_id: str, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("没有等到 input 帧")
        frame = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
        if frame.type == "input" and frame.payload.get("id") == entry_id:
            return frame


async def test_list_covers_agile_processing_and_inbox(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)
        agent.push(
            "slow", id="p1", bucket=Bucket.ENVIRONMENT, origin="slow",
            context=[ContextItem(source="x", text="0.5")],
        )
        agent.push("keep", id="i1", bucket=Bucket.ENVIRONMENT, origin="plain")
        await wait_until(lambda: agent._inbox.get("i1") is not None)
        pending = await realm.equeue_list()
        by_id = {item["id"]: item for item in pending}
        assert by_id["p1"]["source"] == "agile"
        assert by_id["p1"]["state"] == "processing"
        assert by_id["i1"]["source"] == "inbox"
        assert by_id["i1"]["bucket"] == "environment"
    finally:
        await agent.close()


async def test_manual_mute_wins_over_slow_handler(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)
        subscription = agent.stream(ids=["p2"])
        iterator = subscription.__aiter__()
        try:
            agent.push(
                "slow", id="p2", bucket=Bucket.ENVIRONMENT, origin="slow",
                context=[ContextItem(source="x", text="0.5")],
            )
            await asyncio.sleep(0.1)
            result = await realm.equeue_mute("p2", reason="手动静音", group="manual")
            assert result["ok"] and result["status"] == "muted"
            frame = await next_input(iterator, "p2")
            assert frame.payload["state"] == "muted"
        finally:
            await subscription.aclose()
        await asyncio.sleep(0.7)  # handler 此时才返回 Mute：不得覆盖手工结果
        record = json.loads(await agent.vfs.read_text("/agile/muted/agile/p2.json"))
        assert record["group"] == "manual" and record["reason"] == "手动静音"
        assert await realm.equeue_list() == []
    finally:
        await agent.close()


async def test_manual_mute_inbox_pending(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)
        agent.push("keep", id="i2", bucket=Bucket.ENVIRONMENT, origin="plain")
        await wait_until(lambda: agent._inbox.get("i2") is not None)
        result = await realm.equeue_mute("i2", reason="不用了", group="manual")
        assert result["ok"]
        assert agent._inbox.get("i2") is None
        assert json.loads(await agent.vfs.read_text("/agile/muted/inbox/i2.json"))["id"] == "i2"
    finally:
        await agent.close()


async def test_manual_mute_context_channel_pending(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        agent.context_channel.queue(
            [ContextItem(source="x", text="hi", meta={"input_id": "ctx1"})]
        )
        realm = agile_realm(agent)
        result = await realm.equeue_mute("ctx1", reason="上下文", group="manual")
        assert result["ok"]
        assert agent.context_channel.pending_count() == 0
        assert await agent.vfs.stat("/agile/muted/context/ctx1.json")
    finally:
        await agent.close()


async def test_delivered_entry_cannot_be_muted(tmp_path):
    agent = build_agent(tmp_path, responses=["done"])
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)
        subscription = agent.stream(ids=["d1"])
        iterator = subscription.__aiter__()
        try:
            agent.push("run", id="d1", bucket=Bucket.MAJOR, origin="plain")
            await next_input(iterator, "d1")
            while True:
                frame = await asyncio.wait_for(iterator.__anext__(), timeout=5)
                if frame.type in ("done", "error"):
                    break
        finally:
            await subscription.aclose()
        result = await realm.equeue_mute("d1")
        assert result["ok"] is False
        assert result["status"] == "already_delivered"
    finally:
        await agent.close()


async def test_muted_record_and_digest_do_not_wake_llm(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)
        calls_before = len(agent.model_factory.model.calls)
        agent.push("noisy", id="m1", bucket=Bucket.ENVIRONMENT, origin="mute-now")
        await wait_until(lambda: agent.vfs.exists("/agile/muted/agile/m1.json"))
        assert await realm.flush_digests() == 1
        assert len(agent.model_factory.model.calls) == calls_before
        digest = await agent.vfs.read_text("/agile/digests/g.md")
        assert "count: 1" in digest and "noisy" not in digest
        pending = await realm.equeue_list()
        digest_items = [item for item in pending if item["id"].startswith("agile:digest:")]
        assert digest_items and digest_items[0]["bucket"] == "environment"
        muted = await realm.equeue_mute(digest_items[0]["id"], reason="也不用", group="manual")
        assert muted["ok"]
    finally:
        await agent.close()


async def test_digest_format_is_deterministic():
    from liorium.agent.queue import MutedRecord

    records = [
        MutedRecord(
            id="a", text="1", origin="trigger:x", bucket="environment",
            source="agile", reason="r", group="g", at=1000.0,
            extra={"module": "m"},
        ),
        MutedRecord(
            id="b", text="2", origin="trigger:x", bucket="environment",
            source="agile", reason="r", group="g", at=1060.0,
            extra={"module": "m"},
        ),
    ]
    first = format_digest("g", records)
    second = format_digest("g", list(reversed(records)))
    assert first == second
    assert "count: 2" in first
    assert "trigger:x×2" in first
    assert "agent://agile/muted/m/a.json" in first


async def test_mute_record_failure_falls_back_to_continue(tmp_path):
    agent = build_agent(tmp_path, responses=["delivered anyway"])
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)

        async def broken(record):
            return False

        realm.record_muted = broken  # type: ignore[method-assign]
        calls_before = len(agent.model_factory.model.calls)
        subscription = agent.stream(ids=["mf1"])
        iterator = subscription.__aiter__()
        try:
            agent.push("x", id="mf1", bucket=Bucket.MAJOR, origin="mute-now")
            while True:
                frame = await asyncio.wait_for(iterator.__anext__(), timeout=6)
                if frame.type in ("done", "error"):
                    break
        finally:
            await subscription.aclose()
        assert len(agent.model_factory.model.calls) == calls_before + 1
        assert await agent.vfs.stat("/agile/muted/agile/mf1.json") is None
    finally:
        await agent.close()


async def test_digest_reaches_next_natural_turn_as_environment(tmp_path):
    agent = build_agent(tmp_path, responses=["ok"])
    await agent.start()
    try:
        assert (await install(agent, "q", SOURCE))["ok"]
        realm = agile_realm(agent)
        agent.push("noisy", id="d1", bucket=Bucket.ENVIRONMENT, origin="mute-now")
        await wait_until(lambda: agent.vfs.exists("/agile/muted/agile/d1.json"))
        assert await realm.flush_digests() == 1

        subscription = agent.stream(ids=["turn1"])
        iterator = subscription.__aiter__()
        try:
            agent.push("hi", id="turn1", bucket=Bucket.MAJOR, origin="plain")
            while True:
                frame = await asyncio.wait_for(iterator.__anext__(), timeout=6)
                if frame.type in ("done", "error"):
                    break
        finally:
            await subscription.aclose()

        blob = "\n".join(
            str(message.content) for message in agent.model_factory.model.calls[-1]
        )
        assert "[agile muted 摘要]" in blob
        assert "noisy" not in blob  # 摘要只带统计与引用，不带原文
    finally:
        await agent.close()
