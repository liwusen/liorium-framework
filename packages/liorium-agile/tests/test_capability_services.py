"""realm capability 权限边界 + Processor / 日志 / 内容编解码服务。"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from liorium.agile.services import AgileLogStore, AgileServices, normalize_path
from liorium.agile.models import decode_content, encode_content
from liorium.core.errors import RealmError
from liorium.core.types import Binary, Image, Text
from liorium.realm_base import JsonStateStore, RealmContext
from liorium.vfs import VirtualFileSystem

from agile_helpers import agile_realm, build_agent


def make_ctx(tmp_path: Path, *, requires: tuple[str, ...], resolver):
    return RealmContext(
        realm_id="agile",
        vfs=VirtualFileSystem(),
        state=JsonStateStore(tmp_path / "state.json", realm_id="agile"),
        requires=requires,
        capability_resolver=resolver,
    )


def test_capability_requires_declared_dependency(tmp_path):
    seen: list[str] = []

    def resolver(name: str):
        seen.append(name)
        return {"core.execute": "registry"}[name]

    ctx = make_ctx(tmp_path, requires=("core",), resolver=resolver)
    assert ctx.capability("core.execute") == "registry"
    assert seen == ["core.execute"]

    with pytest.raises(RealmError, match="没有声明依赖"):
        ctx.capability("memory.store")
    bad = make_ctx(tmp_path, requires=("core",), resolver=None)
    with pytest.raises(RealmError, match="capability 端口"):
        bad.capability("core.execute")
    with pytest.raises(RealmError, match="realm_id"):
        ctx.capability("core")


async def test_capability_provider_stops_running_after_realm_disabled(tmp_path):
    agent = build_agent(tmp_path)
    await agent.start()
    try:
        agile = agile_realm(agent)
        registry = agile.ctx.capability("core.execute")
        assert registry is agile._registry
        with pytest.raises(RealmError, match="没有声明依赖"):
            agent.realms.record("core").context.capability("agile.anything")

        await agent.set_realm_enabled("core", False)
        with pytest.raises(RealmError, match="不可用"):
            agile.ctx.capability("core.execute")
    finally:
        await agent.close()


class FakeLease:
    def __init__(self, manager):
        self.manager = manager
        self._acquired = False
        self._released = False
        self.config = {}
        self.requirer = ""

    async def acquire(self):
        self._acquired = True
        self.manager.calls.append(("acquire", self.config, self.requirer))
        return self

    async def wait_until_ready(self, timeout=None):
        self.manager.calls.append(("ready", timeout))

    async def invoke(self, data, *, timeout=None):
        self.manager.calls.append(("invoke", data, timeout))
        if self.manager.raise_on_invoke:
            raise RuntimeError("boom")
        return {"echo": data}

    def release(self):
        self._released = True
        self.manager.calls.append(("release",))


class FakeManager:
    def __init__(self):
        self.calls: list[tuple] = []
        self.raise_on_invoke = False
        self.requirer = ""

    def bind_loop(self):
        pass

    def require(self, name, requirer, *, config=None):
        self.calls.append(("require", name, requirer, config))
        lease = FakeLease(self)
        lease.requirer = requirer
        lease.config = dict(config or {})
        return lease

    def status(self):
        return [{"name": "ECHO", "state": "active"}]


def fake_runtime():
    return types.SimpleNamespace(name="agile")


async def test_processor_service_forwards_parameters_and_releases(monkeypatch):
    import liorium.processor as processor_pkg

    manager = FakeManager()
    monkeypatch.setattr(processor_pkg, "get_processor_manager", lambda: manager)
    services = AgileServices(fake_runtime())

    result = await services.dispatch(
        "processor",
        {
            "name": "ECHO",
            "data": {"list": [1, 2, 3]},
            "config": {"size": "4B"},
            "timeout": 3,
            "wait_timeout": 9,
        },
    )
    assert result == {"echo": {"list": [1, 2, 3]}}
    assert ("require", "ECHO", "agile:agile", {"size": "4B"}) in manager.calls
    assert ("invoke", {"list": [1, 2, 3]}, 3) in manager.calls
    assert ("release",) in manager.calls

    manager.calls.clear()
    manager.raise_on_invoke = True
    with pytest.raises(RuntimeError, match="boom"):
        await services.dispatch("processor", {"name": "ECHO", "data": 1})
    assert ("release",) in manager.calls

    status = await services.dispatch("processor_status", {"name": "ECHO"})
    assert status["state"] == "active"
    assert (await services.dispatch("processor_status", {"name": "NOPE"}))["state"] == "unknown"


def test_log_store_levels_and_format():
    store = AgileLogStore()
    store.add("INFO", "one")
    store.add("ERROR", "two")
    assert [item["message"] for item in store.lines()] == ["one", "two"]
    assert [item["message"] for item in store.lines("ERROR")] == ["two"]
    assert "two" in store.format("WARNING")
    assert "one" not in store.format("WARNING")


def test_normalize_path_uri_compat():
    assert normalize_path("faustbot://weather/state") == "/weather/state"
    assert normalize_path("agile://status") == "/agile/status"
    assert normalize_path("weather/state") == "/weather/state"
    assert normalize_path("/x") == "/x"
    assert normalize_path(None) == "/"


def test_content_codec_roundtrip():
    text = decode_content(encode_content(Text("hi")))
    assert isinstance(text, Text) and text.text == "hi"
    image = decode_content(encode_content(Image(data=b"\x89PNG", mime="image/png")))
    assert isinstance(image, Image) and image.data == b"\x89PNG"
    binary = decode_content(encode_content(Binary(data=b"\x00\x01", mime="application/octet-stream")))
    assert isinstance(binary, Binary) and binary.data == b"\x00\x01"
