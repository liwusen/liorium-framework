"""作者 API 兼容性：agile_base 导入 / 装饰器 / DI / 同步兼容 / storage。"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from liorium.agile import (
    AgileContext,
    AgileModule,
    AgileStorage,
    Continue,
    Escalate,
    Mute,
    build_invoker,
)
from liorium.agile.models import CachePolicy, stronger_bucket


def test_agile_base_import_is_the_same_api():
    import agile_base

    assert agile_base.AgileModule is AgileModule
    assert agile_base.AgileContext is AgileContext
    assert agile_base.Continue is Continue
    assert agile_base.Mute is Mute
    assert agile_base.Escalate is Escalate


def test_decorators_register_faust_compatible_hooks():
    module = AgileModule("m", "desc")

    @module.vfsContentFunc("/m/state", cacheStrategy="wait@3", description="状态")
    def content(_path):
        return "x"

    @module.vfsWriteHook("/m/state")
    def on_write(node, value):
        return None

    @module.vfsEditHook("/m/state")
    def on_edit(node, old, kwargs):
        return None

    @module.registerInterval(7)
    async def tick(agile: AgileContext):
        return None

    @module.onloadHook()
    def boot():
        return None

    @module.onunloadHook()
    def bye():
        return None

    @module.onPush()
    async def push(entry, agile: AgileContext):
        return Continue()

    hooks = module.getHooks()
    assert hooks["vfs_content::/m/state"].attr["cacheStrategy"] == "wait@3"
    assert hooks["vfs_content::/m/state"].func_signature is not None
    assert hooks["vfs_write::/m/state"].hookType.value == "vfs_write"
    assert hooks["vfs_edit::/m/state"].hookType.value == "vfs_edit"
    assert hooks["tick"].attr["intervalExpr"] == 7
    assert hooks["boot"].attr["onload"] is True
    assert hooks["bye"].attr["onunload"] is True
    assert hooks["push::push"].hookType.value == "push"


def test_cache_policy_parse_contract():
    assert CachePolicy.parse("cache@10") == (CachePolicy.CACHE, 10.0)
    assert CachePolicy.parse("wait@2.5") == (CachePolicy.WAIT, 2.5)
    assert CachePolicy.parse("error@1") == (CachePolicy.ERROR, 1.0)
    assert CachePolicy.parse("nocache") == (CachePolicy.NONE, 0.0)
    assert CachePolicy.parse("bogus") == (CachePolicy.CACHE, 10.0)


def test_escalate_validation_and_ceiling():
    assert Escalate(bucket="major").bucket == "major"
    with pytest.raises(ValueError):
        Escalate(bucket="urgent")
    assert stronger_bucket("environment", "major", ceiling="major") == "major"
    assert stronger_bucket("major", "environment", ceiling="major") == "major"
    assert stronger_bucket("environment", "immediate", ceiling="major") == "major"


async def test_build_invoker_injects_agile_and_runs_sync_in_thread():
    class FakeAgile:
        pass

    agile = FakeAgile()
    seen: dict[str, object] = {}

    def sync_handler(value, agile: AgileContext):
        seen["thread"] = threading.get_ident()
        seen["value"] = value
        return "sync"

    invoker = build_invoker(sync_handler, agile)  # type: ignore[arg-type]
    result = await invoker("v")
    assert result == "sync"
    assert seen["value"] == "v"
    assert seen["thread"] != threading.get_ident()

    async def async_handler(agile: AgileContext):
        return isinstance(agile, FakeAgile)

    assert await build_invoker(async_handler, agile)() is True  # type: ignore[arg-type]


def test_storage_persists_isolated_and_atomic(tmp_path):
    storage = AgileStorage("weather", tmp_path)
    assert storage.get("n", 0) == 0
    storage.set("n", 1)
    storage.set("nested", {"a": 1})

    reopened = AgileStorage("weather", tmp_path)
    assert reopened.get("n") == 1
    assert reopened.get("nested") == {"a": 1}

    with reopened:
        value = reopened.get("n")
        reopened.set("n", value + 1)
    assert json.loads((tmp_path / "weather.json").read_text(encoding="utf-8"))["n"] == 2

    other = AgileStorage("other", tmp_path)
    assert other.get("n") is None
    assert (tmp_path / "other.json").exists() is False


def test_storage_corrupt_file_raises(tmp_path):
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    storage = AgileStorage("bad", tmp_path)
    with pytest.raises(json.JSONDecodeError):
        storage.get("x")


async def test_storage_cross_get_set_is_serialized(tmp_path):
    storage = AgileStorage("m", tmp_path)
    storage.set("n", 0)

    def bump() -> None:
        with storage:
            storage.set("n", storage.get("n") + 1)

    await asyncio.gather(*(asyncio.to_thread(bump) for _ in range(50)))
    assert storage.get("n") == 50
