"""``liorium.realm_base``：契约 + 写作 API（``@realm_tool`` / ``save()`` / ``on_start``）。"""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from liorium.core.errors import RealmError
from liorium.realm_base import (
    BaseRealm,
    JsonStateStore,
    RealmContext,
    RealmHost,
    RealmMessage,
    TurnInfo,
    build_realm_tools,
    realm_tool,
)
from liorium.vfs.fs import VirtualFileSystem


def make_ctx(tmp_path, realm_id: str = "counter") -> RealmContext:
    return RealmContext(
        realm_id=realm_id,
        vfs=VirtualFileSystem(owner_id=realm_id),
        state=JsonStateStore(tmp_path / "realm_state" / f"{realm_id}.json", realm_id=realm_id),
    )


class CounterRealm(BaseRealm):
    """最小写作样板：不写 ``__init__`` / ``start`` / ``stop`` / ``tools``。"""

    id = "counter"

    async def on_start(self) -> None:
        self.items: list[str] = list(await self.state.get("items", []))

    async def on_stop(self) -> None:
        await self.save(items=self.items)

    @realm_tool
    async def add(self, text: str) -> str:
        """加一条。"""
        self.items.append(text)
        await self.save(items=self.items)
        return f"ok:{text}"

    @realm_tool(name="count_all", description="显式描述优先于 docstring")
    def count(self) -> int:
        return len(self.items)


# ---------------------------------------------------------------------------
# 契约默认值
# ---------------------------------------------------------------------------


def test_base_realm_is_constructible_with_spec() -> None:
    class Spec:
        params = {"k": 1}

    realm = BaseRealm(Spec())
    assert realm.config == {"k": 1}
    assert realm.ctx is None
    assert BaseRealm().config == {}


def test_defaults_are_inert() -> None:
    realm = BaseRealm()
    assert realm.tools() == []
    assert realm.mounts() == {}
    assert realm.middleware() == []
    assert realm.skills() == []
    assert realm.dirty() is False
    assert realm.prompt_fragment() == ""
    # 第五拍：默认不参与（context_every=0 ⇒ 框架一次都不问）
    assert realm.context_every == 0
    assert realm.context_first is False
    assert realm.context_origins == ()
    assert realm.context_items(TurnInfo(index=1, id="a#1")) is None


def test_state_requires_start() -> None:
    with pytest.raises(RealmError, match="还没 start"):
        _ = BaseRealm().state


# ---------------------------------------------------------------------------
# 生命周期钩子
# ---------------------------------------------------------------------------


async def test_on_start_and_on_stop_are_called(tmp_path) -> None:
    realm = CounterRealm()
    ctx = make_ctx(tmp_path)
    await realm.start(ctx)
    assert realm.ctx is ctx
    assert realm.items == []
    realm.items.append("x")
    await realm.stop(ctx)
    assert realm.ctx is None
    # on_stop 里的 save() 已经落盘
    reloaded = JsonStateStore(ctx.state.path, realm_id="counter")
    reloaded.load()
    assert await reloaded.get("items") == ["x"]


async def test_override_start_without_super_still_works(tmp_path) -> None:
    """老写法（自己实现 start/stop、不调 super）必须照旧可用。"""

    class LegacyRealm(BaseRealm):
        id = "legacy"

        async def start(self, ctx) -> None:
            self.ctx = ctx

        async def stop(self, ctx) -> None:
            self.ctx = None

    realm = LegacyRealm()
    ctx = make_ctx(tmp_path, "legacy")
    await realm.start(ctx)
    assert realm.state is ctx.state
    await realm.stop(ctx)
    assert realm.ctx is None


# ---------------------------------------------------------------------------
# @realm_tool
# ---------------------------------------------------------------------------


def test_tools_are_collected_in_definition_order() -> None:
    tools = CounterRealm().tools()
    assert [tool.name for tool in tools] == ["add", "count_all"]


def test_tool_description_defaults_to_docstring() -> None:
    tools = {tool.name: tool for tool in CounterRealm().tools()}
    assert tools["add"].description == "加一条。"
    assert tools["count_all"].description == "显式描述优先于 docstring"


async def test_tools_are_bound_to_the_instance(tmp_path) -> None:
    realm = CounterRealm()
    await realm.start(make_ctx(tmp_path))
    tools = {tool.name: tool for tool in realm.tools()}
    assert await tools["add"].ainvoke({"text": "写周报"}) == "ok:写周报"
    assert await tools["count_all"].ainvoke({}) == 1
    assert await realm.state.get("items") == ["写周报"]


def test_subclass_override_replaces_parent_tool() -> None:
    class Child(CounterRealm):
        @realm_tool
        def add(self, text: str) -> str:
            """子类版本。"""
            return f"child:{text}"

    tools = {tool.name: tool for tool in Child().tools()}
    assert set(tools) == {"add", "count_all"}
    assert tools["add"].description == "子类版本。"


def test_custom_tools_override_is_respected() -> None:
    class Manual(CounterRealm):
        def tools(self) -> list[Any]:
            return ["hand-made"]

    assert Manual().tools() == ["hand-made"]


def test_build_realm_tools_empty_without_marks() -> None:
    assert build_realm_tools(BaseRealm()) == []


def test_realm_tool_accepts_kwargs() -> None:
    @realm_tool(return_direct=True)
    def ping() -> str:
        return "pong"

    from liorium.realm_base import marked_methods

    assert [name for name, _ in marked_methods(type("X", (), {"ping": ping}))] == ["ping"]


# ---------------------------------------------------------------------------
# save() / state
# ---------------------------------------------------------------------------


async def test_save_flushes_immediately(tmp_path) -> None:
    realm = CounterRealm()
    ctx = make_ctx(tmp_path)
    await realm.start(ctx)
    await realm.save(items=["a"], note="b")
    # 不调 stop / flush，直接读文件：save 已经落盘
    reloaded = JsonStateStore(ctx.state.path, realm_id="counter")
    reloaded.load()
    assert await reloaded.get("items") == ["a"]
    assert await reloaded.get("note") == "b"


async def test_save_without_values_just_flushes(tmp_path) -> None:
    realm = CounterRealm()
    ctx = make_ctx(tmp_path)
    await realm.start(ctx)
    await realm.state.set("k", 1)
    await realm.save()  # 只 flush，不写新键
    reloaded = JsonStateStore(ctx.state.path, realm_id="counter")
    reloaded.load()
    assert await reloaded.get("k") == 1


# ---------------------------------------------------------------------------
# 第五拍：推送侧 ctx.inject()
# ---------------------------------------------------------------------------


class _Sink:
    def __init__(self) -> None:
        self.batches: list[list[Any]] = []

    def queue(self, items) -> None:
        self.batches.append(list(items))


async def test_inject_without_channel_raises(tmp_path) -> None:
    realm = CounterRealm()
    await realm.start(make_ctx(tmp_path))
    with pytest.raises(RealmError, match="没有 Context 通道"):
        realm.ctx.inject("后台发现了一条新事实")


async def test_inject_queues_item_with_default_source(tmp_path) -> None:
    realm = CounterRealm()
    ctx = make_ctx(tmp_path)
    sink = _Sink()
    ctx.context = sink
    await realm.start(ctx)

    realm.ctx.inject("新事实", meta={"k": "v"})
    assert len(sink.batches) == 1
    item = sink.batches[0][0]
    assert item.source == "realm:counter"
    assert item.text == "新事实"
    assert item.meta == {"k": "v"}

    # 空文本 / 空序列：不排队，也不静默吞掉错误用法
    realm.ctx.inject_items([])
    assert len(sink.batches) == 1
    with pytest.raises(RealmError, match="非空文本"):
        realm.ctx.inject("   ")


# ---------------------------------------------------------------------------
# 宿主消息（2026-11-14）：RealmMessage / on_message
# ---------------------------------------------------------------------------


def test_realm_message_freezes_and_copies_data() -> None:
    payload = {"text": "写 demo"}
    message = RealmMessage(realm_id="todo", name="  todo.add  ", data=payload, origin="webui")

    assert message.realm_id == "todo"
    assert message.name == "todo.add"  # 去首尾空白
    assert message.origin == "webui"
    # data 是副本：改原 dict 不影响消息
    payload["text"] = "被改了"
    assert message.data == {"text": "写 demo"}
    # 字段冻结
    with pytest.raises(FrozenInstanceError):
        message.name = "other"  # type: ignore[misc]
    # 默认值
    spare = RealmMessage(realm_id="todo", name="todo.list")
    assert spare.data == {} and spare.origin == "host"


def test_realm_message_rejects_empty_name() -> None:
    with pytest.raises(RealmError, match="非空 name"):
        RealmMessage(realm_id="todo", name="   ")


async def test_base_realm_on_message_rejects_by_default(tmp_path) -> None:
    realm = CounterRealm()
    await realm.start(make_ctx(tmp_path))
    with pytest.raises(RealmError, match="不接受消息"):
        await realm.on_message(RealmMessage(realm_id="counter", name="counter.add"))


async def test_realm_can_implement_on_message(tmp_path) -> None:
    class EchoRealm(BaseRealm):
        id = "echo"

        async def on_message(self, message: RealmMessage) -> str:
            return f"{message.name}:{message.data.get('x')}"

    realm = EchoRealm()
    await realm.start(make_ctx(tmp_path, "echo"))
    reply = await realm.on_message(
        RealmMessage(realm_id="echo", name="echo.ping", data={"x": 1})
    )
    assert reply == "echo.ping:1"



# ---------------------------------------------------------------------------
# ctx.push：图片引用 / 稳定 key 透传（计划 §8.1）
# ---------------------------------------------------------------------------


class _FakeHost:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def push(self, text: str, **kwargs: Any) -> str:
        self.calls.append({"text": text, **kwargs})
        return "id"

    def emit(self, name: str, data: Any) -> None:  # pragma: no cover - 协议占位
        return None

    def interrupt(self, reason: str = "realm") -> bool:  # pragma: no cover
        return False

    def turn_info(self) -> None:  # pragma: no cover
        return None

    def push_internal(self, text: str, **kwargs: Any) -> None:  # pragma: no cover
        return None


def test_push_forwards_images_videos_and_audios(tmp_path) -> None:
    ctx = make_ctx(tmp_path, "stream")
    ctx.host = _FakeHost()
    ctx.push(
        "一帧",
        bucket="major",
        auto=True,
        images=["stream://w1/frame.png"],
        videos=["stream://w1/clip.mp4"],
        audios=["stream://w1/audio.wav"],
        key="w1:s1",
    )
    call = ctx.host.calls[0]
    assert call["images"] == ("stream://w1/frame.png",)
    assert call["videos"] == ("stream://w1/clip.mp4",)
    assert call["audios"] == ("stream://w1/audio.wav",)
    assert call["key"] == "w1:s1"
    assert call["auto"] is True


def test_push_filters_blank_media_refs(tmp_path) -> None:
    ctx = make_ctx(tmp_path, "stream")
    ctx.host = _FakeHost()
    ctx.push(
        "一帧",
        videos=["", "stream://w1/clip.mp4"],
        audios=["stream://w1/audio.wav", ""],
    )
    call = ctx.host.calls[0]
    assert call["videos"] == ("stream://w1/clip.mp4",)
    assert call["audios"] == ("stream://w1/audio.wav",)
    assert "images" not in call


def test_push_without_media_keeps_payload_shape(tmp_path) -> None:
    ctx = make_ctx(tmp_path, "stream")
    ctx.host = _FakeHost()
    ctx.push("环境")
    call = ctx.host.calls[0]
    assert "images" not in call
    assert "videos" not in call
    assert "audios" not in call
    assert "key" not in call


def test_realm_host_protocol_declares_media_refs() -> None:
    for method in (RealmHost.push, RealmHost.push_internal):
        params = inspect.signature(method).parameters
        for name in ("images", "videos", "audios"):
            assert name in params
            assert params[name].default == ()
