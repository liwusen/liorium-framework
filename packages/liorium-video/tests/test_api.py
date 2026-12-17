"""``stream`` execute 模块：白名单、参数校验与 ExecuteModuleRegistry 接线。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from liorium.core_tool.runner.modules import (
    ExecuteModuleRegistry,
    ModuleMethodNotFound,
    ModuleNotRegistered,
)
from liorium.video.api import StreamAPI
from liorium.video.realm import StreamUsageError


class StubRealm:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def watch(self, uri: str, profile: str = "generic", options: Mapping[str, Any] | None = None):
        self.calls.append(("watch", (uri,), {"profile": profile, "options": options}))
        return {"watch_id": "w-1", "state": "running"}

    async def process(self, uri: str, profile: str = "generic", options: Mapping[str, Any] | None = None):
        self.calls.append(("process", (uri,), {"profile": profile, "options": options}))
        return {"process_id": "p-1", "manifest_uri": "stream://results/p-1/manifest.json"}

    async def unwatch(self, watch_id: str):
        self.calls.append(("unwatch", (watch_id,), {}))
        return {"watch_id": watch_id, "state": "stopped"}

    async def status(self, watch_id: str):
        self.calls.append(("status", (watch_id,), {}))
        return {"watch_id": watch_id, "state": "running"}

    async def list(self):
        self.calls.append(("list", (), {}))
        return []

    async def profiles(self):
        self.calls.append(("profiles", (), {}))
        return {"profiles": {}}


def test_stream_api_whitelist_and_validation() -> None:
    realm = StubRealm()
    api = StreamAPI(realm)  # type: ignore[arg-type]
    methods = api.methods()
    assert set(methods) == {"watch", "process", "unwatch", "status", "list", "profiles"}
    assert "configure" not in methods
    assert "read" not in methods


async def test_stream_api_delegates_and_normalizes() -> None:
    realm = StubRealm()
    api = StreamAPI(realm)  # type: ignore[arg-type]
    methods = api.methods()

    result = await methods["watch"]("  screen://0  ", profile="screen", options={"ocr": {"enabled": True}})
    assert result["watch_id"] == "w-1"
    assert realm.calls[-1] == ("watch", ("screen://0",), {"profile": "screen", "options": {"ocr": {"enabled": True}}})

    await methods["process"]("file:///tmp/a.mp4")
    assert realm.calls[-1][0] == "process"

    await methods["unwatch"]("w-1")
    await methods["status"]("w-1")
    assert await methods["list"]() == []
    assert "profiles" in await methods["profiles"]()


async def test_stream_api_rejects_bad_shapes() -> None:
    api = StreamAPI(StubRealm())  # type: ignore[arg-type]
    methods = api.methods()
    with pytest.raises(StreamUsageError):
        await methods["watch"]("")
    with pytest.raises(StreamUsageError):
        await methods["watch"]("screen://0", profile="")
    with pytest.raises(StreamUsageError):
        await methods["watch"]("screen://0", options=[1, 2])
    with pytest.raises(StreamUsageError):
        await methods["unwatch"]("")
    with pytest.raises(StreamUsageError):
        await methods["status"]("")


async def test_execute_module_registry_roundtrip() -> None:
    registry = ExecuteModuleRegistry()
    realm = StubRealm()
    api = StreamAPI(realm)  # type: ignore[arg-type]
    token = registry.register(owner="stream", name="stream", methods=api.methods())
    assert token
    assert registry.names() == ["stream"]
    assert registry.has("stream")

    result = await registry.call("stream", "watch", kwargs={"uri": "camera://0"})
    assert result["watch_id"] == "w-1"

    with pytest.raises(ModuleMethodNotFound):
        await registry.call("stream", "configure", kwargs={})

    assert registry.unregister("stream", "stream") == ["stream"]
    with pytest.raises(ModuleNotRegistered):
        await registry.call("stream", "list")


async def test_realm_registers_execute_module_and_mounts(tmp_path) -> None:
    from liorium.realm_base import JsonStateStore, RealmContext
    from liorium.vfs import VirtualFileSystem
    from liorium.video.realm import StreamRealm

    registry = ExecuteModuleRegistry()
    inbox = tmp_path / "agent"
    inbox.mkdir()
    state = JsonStateStore(inbox / "realm_state" / "stream.json", realm_id="stream")
    state.load()

    def resolver(name: str) -> Any:
        if name == "core.execute":
            return registry
        raise AssertionError(f"unexpected capability {name}")

    ctx = RealmContext(
        realm_id="stream",
        vfs=VirtualFileSystem(owner_id="test"),
        state=state,
        inbox_dir=inbox,
        requires=("core",),
        capability_resolver=resolver,
    )
    realm = StreamRealm()
    await realm.start(ctx)
    try:
        assert registry.has("stream")
        description = registry.describe()["stream"]
        assert description["owner"] == "stream"
        assert set(description["methods"]) == {
            "watch",
            "process",
            "unwatch",
            "status",
            "list",
            "profiles",
        }
        mounts = realm.mounts()
        assert "/stream" in mounts and mounts["/stream"].readonly is True
        assert "/docs/stream" in mounts
        fragment = realm.prompt_fragment()
        assert "stream.watch" in fragment and "stream.process" in fragment
        assert "unwatch" in fragment and "stream://" in fragment
        assert "screen://process" in fragment and "全局系统混音" in fragment
    finally:
        await realm.stop(ctx)
    assert not registry.has("stream")
