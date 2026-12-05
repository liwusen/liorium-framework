"""协程纪律与四种内容缓存策略。"""

from __future__ import annotations

import asyncio
import json
import time

from agile_helpers import agile_realm, build_agent, install


CACHE_SOURCE = '''
from agile_base import AgileModule
module = AgileModule("cache", "缓存")
_n = {"cache": 0, "nocache": 0, "wait": 0}

@module.vfsContentFunc("/c/cache", cacheStrategy="cache@10")
def cache(_path):
    _n["cache"] += 1
    return _n["cache"]

@module.vfsContentFunc("/c/nocache", cacheStrategy="nocache")
def nocache(_path):
    _n["nocache"] += 1
    return _n["nocache"]

@module.vfsContentFunc("/c/wait", cacheStrategy="wait@1")
def wait(_path):
    _n["wait"] += 1
    return _n["wait"]

@module.vfsContentFunc("/c/error", cacheStrategy="error@2")
def limited(_path):
    return "ok"

def get_agile_module():
    return module
'''


async def test_four_cache_strategies(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "cache", CACHE_SOURCE))["ok"]

        assert await agent.vfs.read_text("/c/cache") == "1"
        assert await agent.vfs.read_text("/c/cache") == "1"  # 命中缓存

        assert await agent.vfs.read_text("/c/nocache") == "1"
        assert await agent.vfs.read_text("/c/nocache") == "2"

        assert await agent.vfs.read_text("/c/wait") == "1"
        started = time.monotonic()
        assert await agent.vfs.read_text("/c/wait") == "2"
        assert time.monotonic() - started >= 0.8  # 节流等到满 1 秒

        assert await agent.vfs.read_text("/c/error") == "ok"
        error = await agent.vfs.read_text("/c/error")
        assert "读取过于频繁" in error
    finally:
        await agent.close()


PARALLEL_SOURCE = '''
import asyncio
from agile_base import AgileModule
module = AgileModule("par", "并行")

@module.vfsContentFunc("/p/a", cacheStrategy="nocache")
async def a(_path):
    await asyncio.sleep(0.4)
    return "a"

@module.vfsContentFunc("/p/b", cacheStrategy="nocache")
async def b(_path):
    await asyncio.sleep(0.4)
    return "b"

def get_agile_module():
    return module
'''


async def test_different_calls_run_in_parallel(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "par", PARALLEL_SOURCE))["ok"]
        started = time.monotonic()
        values = await asyncio.gather(
            agent.vfs.read_text("/p/a"), agent.vfs.read_text("/p/b")
        )
        elapsed = time.monotonic() - started
        assert values == ["a", "b"]
        assert elapsed < 0.75
    finally:
        await agent.close()


async def test_max_inflight_serializes(tmp_path):
    agent = build_agent(tmp_path, config={"max_inflight": 1})
    await agent.start()
    try:
        assert (await install(agent, "par", PARALLEL_SOURCE))["ok"]
        started = time.monotonic()
        await asyncio.gather(agent.vfs.read_text("/p/a"), agent.vfs.read_text("/p/b"))
        assert time.monotonic() - started >= 0.75
    finally:
        await agent.close()


async def test_sync_handler_does_not_block_module_loop(tmp_path):
    source = '''
import time
from agile_base import AgileModule
module = AgileModule("sync", "同步")

@module.vfsContentFunc("/s/slow", cacheStrategy="nocache")
def slow(_path):
    time.sleep(0.6)
    return "slow"

@module.vfsContentFunc("/s/fast", cacheStrategy="nocache")
async def fast(_path):
    return "fast"

def get_agile_module():
    return module
'''
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "sync", source))["ok"]
        slow_task = asyncio.create_task(agent.vfs.read_text("/s/slow"))
        await asyncio.sleep(0.1)
        started = time.monotonic()
        assert await agent.vfs.read_text("/s/fast") == "fast"
        assert time.monotonic() - started < 0.3
        assert await slow_task == "slow"
    finally:
        await agent.close()


INTERVAL_SOURCE = '''
import asyncio
from agile_base import AgileModule, AgileContext
module = AgileModule("iv", "定时")

@module.registerInterval(1)
async def tick(agile: AgileContext):
    with agile.storage:
        active = agile.storage.get("active", 0) + 1
        agile.storage.set("active", active)
        agile.storage.set("max", max(agile.storage.get("max", 0), active))
    await asyncio.sleep(1.5)
    with agile.storage:
        agile.storage.set("active", agile.storage.get("active", 1) - 1)

def get_agile_module():
    return module
'''


async def test_same_interval_does_not_overlap(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        assert (await install(agent, "iv", INTERVAL_SOURCE))["ok"]
        await asyncio.sleep(3.8)
        data = json.loads(
            (agile_realm(agent).runtime.storage_dir / "iv.json").read_text(encoding="utf-8")
        )
        assert data["max"] == 1  # 同一 interval 不自我重叠
    finally:
        await agent.close()
