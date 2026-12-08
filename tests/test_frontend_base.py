"""Frontend 契约：信封过滤 / realm 直通 / 回合累积 / 入站上传（docs/design/frontend.md）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from liorium.core.types import Event, ev_delta, ev_done, ev_error, ev_interrupted
from liorium.core.types import ev_realm, ev_start, ev_tool_result
from liorium.frontend import (
    Attachment,
    ConversationHandle,
    FrontendBase,
    FrontendEntry,
    FrontendEntryError,
    FrontendSpec,
    Inbound,
    get_frontend,
    list_frontends,
    list_index_links,
    register_index_link,
    reset_index_links,
    resolve_entries,
)
from liorium.frontend.handle import _vfs_path


class _Vfs:
    def __init__(self) -> None:
        self.writes: list[tuple[str, Any]] = []

    async def write(self, path: str, content: Any) -> None:
        self.writes.append((path, content))


class _FakeAgent:
    def __init__(self, events: list[Event], *, inbox_dir: Path | None = None) -> None:
        self.events = events
        self.pushed: list[dict[str, Any]] = []
        self.vfs = _Vfs()
        self.realm_calls: list[tuple[str, str, Any]] = []
        self.interrupted: list[str] = []
        self.spec = SimpleNamespace(inbox_dir=inbox_dir or Path("."))

    def stream(self, *, ids: Any = None):
        async def _iter():
            for event in self.events:
                yield event

        return _iter()

    def push(self, text: str, *, id: str, origin: str = "user", **_: Any) -> None:
        self.pushed.append({"text": text, "id": id, "origin": origin})

    async def send_to_realm(self, realm_id: str, name: str, data: Any, *, origin: str):
        self.realm_calls.append((realm_id, name, data))
        return "ack"

    async def interrupt(self, *, reason: str = "user") -> bool:
        self.interrupted.append(reason)
        return True

    def status(self) -> Any:
        return SimpleNamespace(agent_id="fake")


def _handle(
    events: list[Event], *, conversation: str = "c1", inbox_dir: Path | None = None
) -> tuple[ConversationHandle, _FakeAgent]:
    agent = _FakeAgent(events, inbox_dir=inbox_dir)
    return ConversationHandle(agent, conversation, frontend_id="echo"), agent


async def _collect(iterator) -> list[Any]:
    return [item async for item in iterator]


class _CatalogFrontend(FrontendBase):
    id = "catalog"

    async def on_start(self, handle: ConversationHandle) -> None:
        self.ready = True
        self.add_index_link(
            "Catalog",
            "/f/catalog/c1/?token=tok",
            description="测试链接",
        )


async def test_frontend_catalog_lifecycle_and_redaction() -> None:
    reset_index_links()
    frontend = _CatalogFrontend(
        FrontendSpec(id="catalog", conversation="c1", config={"token": "secret", "n": 1})
    )
    handle, _ = _handle([])
    await frontend.start(handle)
    try:
        item = get_frontend("c1", "catalog")
        assert item is not None
        assert item["state"] == "running"
        assert item["config"] == {"token": "***", "n": 1}
        assert [entry["id"] for entry in list_frontends("c1")] == ["catalog"]
        links = list_index_links()
        assert [(link.conversation, link.frontend_id, link.title) for link in links] == [
            ("c1", "catalog", "Catalog")
        ]
    finally:
        await frontend.stop()
    assert get_frontend("c1", "catalog") is None
    assert list_index_links() == []


async def test_index_links_removed_when_start_fails() -> None:
    class _Failing(FrontendBase):
        id = "failing"

        async def on_start(self, handle: ConversationHandle) -> None:
            self.add_index_link("Bad", "/f/bad/")
            raise RuntimeError("boom")

    reset_index_links()
    frontend = _Failing(FrontendSpec(id="failing", conversation="c1"))
    handle, _ = _handle([])
    with pytest.raises(RuntimeError, match="boom"):
        await frontend.start(handle)
    assert list_index_links() == []


def test_index_link_url_is_restricted() -> None:
    reset_index_links()
    for url in ("javascript:alert(1)", "//evil.example/x", "ftp://example/x"):
        with pytest.raises(ValueError):
            register_index_link(
                conversation="c1", frontend_id="f", title="bad", url=url
            )
    register_index_link(
        conversation="c1", frontend_id="f", title="ok", url="https://example/x"
    )
    register_index_link(conversation="c1", frontend_id="f", title="path", url="/f/x/")
    assert len(list_index_links()) == 2
    reset_index_links()


async def test_events_is_a_verbatim_passthrough() -> None:
    events = [ev_start("t1"), ev_delta("hi"), ev_done("t1")]
    handle, agent = _handle(events)

    assert await _collect(handle.events()) == events
    assert agent.events is events


async def test_outbound_default_skips_realm_and_accumulates_turn() -> None:
    events = [
        ev_start("t1"),
        ev_delta("你"),
        ev_delta("好"),
        ev_realm("todo", "todo.changed", {"text": "不该出现"}),
        ev_done("t1"),
    ]
    handle, _ = _handle(events)

    out = await _collect(handle.outbound())

    assert [(item.kind, item.text) for item in out] == [("reply", "你好")]
    assert out[0].source == "turn"
    assert out[0].id == "t1"


async def test_outbound_realms_filter_passes_frames_verbatim() -> None:
    events = [
        ev_realm("create_game", "game.created", {"scene": "<canvas/>", "text": "开局"}),
        ev_realm("todo", "todo.changed", {"text": "x"}),
    ]
    handle, _ = _handle(events)

    out = await _collect(handle.outbound(realms=("create_game",)))

    assert len(out) == 1
    message = out[0]
    assert message.source == "realm"
    assert message.kind == "realm"
    assert message.realm == "create_game"
    assert message.name == "game.created"
    assert message.data == {"scene": "<canvas/>", "text": "开局"}
    assert message.text == "开局"
    assert message.id.startswith("realm:create_game:")


async def test_outbound_kinds_filter_drops_replies() -> None:
    handle, _ = _handle([ev_start("t1"), ev_delta("hi"), ev_done("t1")])
    assert await _collect(handle.outbound(kinds=("error",))) == []


async def test_streaming_emits_deltas_and_no_final_reply() -> None:
    handle, _ = _handle([ev_start("t1"), ev_delta("a"), ev_delta("b"), ev_done("t1")])

    out = await _collect(handle.outbound(kinds=("delta", "reply"), streaming=True))

    assert [(item.kind, item.text) for item in out] == [("delta", "a"), ("delta", "b")]


async def test_max_chars_splits_final_reply() -> None:
    handle, _ = _handle([ev_start("t1"), ev_delta("abcdefghij"), ev_done("t1")])

    out = await _collect(handle.outbound(max_chars=4))

    assert [item.text for item in out] == ["abcd", "efgh", "ij"]
    assert {item.kind for item in out} == {"reply"}


async def test_two_frontends_on_one_conversation_each_see_everything() -> None:
    events = [ev_start("t1"), ev_delta("hi"), ev_done("t1")]
    agent = _FakeAgent(events)
    first = ConversationHandle(agent, "c1", frontend_id="a")
    second = ConversationHandle(agent, "c1", frontend_id="b")

    assert [item.text for item in await _collect(first.outbound())] == ["hi"]
    assert [item.text for item in await _collect(second.outbound())] == ["hi"]
    assert await _collect(first.events()) == events
    assert await _collect(second.events()) == events


async def test_error_and_interrupted_are_terminal_products() -> None:
    handle, _ = _handle([ev_start("t1"), ev_error("t1", "Boom: x")])
    assert [(item.kind, item.text) for item in await _collect(handle.outbound())] == [
        ("error", "Boom: x")
    ]

    handle, _ = _handle([ev_start("t2"), ev_interrupted("t2", "user")])
    assert [(item.kind, item.text) for item in await _collect(handle.outbound())] == [
        ("notice", "本轮被打断（user）")
    ]


async def test_steps_opt_in_progress() -> None:
    handle, _ = _handle(
        [ev_start("t1"), ev_tool_result("read", "hello", "call_1"), ev_done("t1")]
    )

    out = await _collect(handle.outbound(kinds=("progress", "reply"), steps=True))

    assert [(item.kind, item.text) for item in out] == [("progress", "read → hello")]


async def test_deliver_uploads_image_and_pushes_message_id() -> None:
    handle, agent = _handle([])
    inbound = Inbound(
        conversation="c1",
        message_id="m1",
        sender="wxid_a",
        text="看图",
        attachments=(Attachment(kind="image", name="a.jpg", mime="image/jpeg", data=b"jpeg"),),
    )

    entry_id = await handle.deliver(inbound)

    assert entry_id == "m1"
    assert agent.vfs.writes and agent.vfs.writes[0][0] == "/uploads/m1/a.jpg"
    assert agent.pushed[0]["id"] == "m1"
    assert agent.pushed[0]["origin"] == "frontend:echo"
    assert "看图" in agent.pushed[0]["text"]
    assert "[附件] /uploads/m1/a.jpg" in agent.pushed[0]["text"]


async def test_deliver_keeps_non_image_attachments_on_disk(tmp_path: Path) -> None:
    handle, agent = _handle([], inbox_dir=tmp_path)
    inbound = Inbound(
        conversation="c1",
        message_id="m1",
        sender="wxid_a",
        text="看文件",
        attachments=(
            Attachment(
                kind="file", name="报告.pdf", mime="application/pdf", data=b"%PDF-1"
            ),
            Attachment(kind="audio", name="voice.silk", data=b"audio"),
            Attachment(kind="image", name="a.jpg", mime="image/jpeg", data=b"jpeg"),
        ),
    )

    await handle.deliver(inbound)

    # 只有图片进 VFS；文件与音频直接落盘
    assert [path for path, _ in agent.vfs.writes] == ["/uploads/m1/a.jpg"]
    file_path = tmp_path / "uploads" / "m1" / "报告.pdf"
    audio_path = tmp_path / "uploads" / "m1" / "voice.silk"
    assert file_path.read_bytes() == b"%PDF-1"
    assert audio_path.read_bytes() == b"audio"
    text = agent.pushed[0]["text"]
    assert f"[附件] {file_path}" in text
    assert "[附件] /uploads/m1/a.jpg" in text


async def test_deliver_origin_override_and_realm_direct() -> None:
    handle, agent = _handle([])

    await handle.deliver(Inbound("c1", "m2", "u", text="x"), origin="wechat:bot1")
    assert agent.pushed[-1]["origin"] == "wechat:bot1"

    assert await handle.send_to_realm("create_game", "game.click", {"x": 1}) == "ack"
    assert agent.realm_calls == [("create_game", "game.click", {"x": 1})]
    assert await handle.interrupt() is True
    assert agent.interrupted == ["user"]


# -- 条目解析 ----------------------------------------------------------------


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    peer: str
    limit: int = 3


class _Base:
    id = "base"
    Config = _Config
    requires: tuple[str, ...] = ()

    def __init__(self, spec: FrontendSpec) -> None:
        self.spec = spec


class _Demo(_Base):
    id = "demo"
    requires = ("base",)


def _make(spec: FrontendSpec) -> _Demo:
    _make.last_spec = spec  # type: ignore[attr-defined]
    return _Demo(spec)


_make.last_spec = None  # type: ignore[attr-defined]


_make.id = "demo"  # type: ignore[attr-defined]
_make.Config = _Config  # type: ignore[attr-defined]
_make.requires = ("base",)  # type: ignore[attr-defined]


def _resolve():
    mapping: dict[str, Any] = {"base": _Base, "demo": _Demo, "factory": _make}

    def resolve_source(source: str, location: str) -> Any:
        return mapping[source]

    def validate_config(target: Any, raw: dict[str, Any], location: str) -> dict[str, Any]:
        if target.Config is None:
            return dict(raw)
        return target.Config.model_validate(raw).model_dump()

    return resolve_source, validate_config


def test_resolve_entries_class_and_factory_fill_config_defaults() -> None:
    entries = [
        FrontendEntry(id="base", source="base", config={"peer": "p", "limit": 1}),
        FrontendEntry(id="demo", source="factory", config={"peer": "p"}),
    ]
    resolve_source, validate = _resolve()
    resolved, bindings = resolve_entries(
        entries, source="<test>", resolve_source=resolve_source, validate_config=validate
    )

    assert resolved[1].config == {"peer": "p", "limit": 3}
    assert bindings["demo"].config["limit"] == 3
    instance = bindings["demo"].make("c9")
    assert isinstance(instance, _Demo)
    spec = _make.last_spec
    assert (spec.id, spec.conversation, spec.config["peer"]) == ("demo", "c9", "p")


def test_resolve_entries_rejects_id_mismatch_and_missing_requires() -> None:
    resolve_source, validate = _resolve()

    with pytest.raises(FrontendEntryError, match="不一致"):
        resolve_entries(
            [FrontendEntry(id="other", source="demo", config={"peer": "p"})],
            source="<test>",
            resolve_source=resolve_source,
            validate_config=validate,
        )

    with pytest.raises(FrontendEntryError, match="requires"):
        resolve_entries(
            [FrontendEntry(id="demo", source="factory", config={"peer": "p"})],
            source="<test>",
            resolve_source=resolve_source,
            validate_config=validate,
        )


def test_resolve_entries_rejects_duplicate_ids_and_bad_config() -> None:
    resolve_source, validate = _resolve()

    with pytest.raises(FrontendEntryError, match="重复"):
        resolve_entries(
            [
                FrontendEntry(id="base", source="base", config={"peer": "p"}),
                FrontendEntry(id="base", source="base", config={"peer": "p"}),
            ],
            source="<test>",
            resolve_source=resolve_source,
            validate_config=validate,
        )

    with pytest.raises(Exception):
        resolve_entries(
            [FrontendEntry(id="base", source="base", config={})],
            source="<test>",
            resolve_source=resolve_source,
            validate_config=validate,
        )


def test_vfs_scheme_paths_map_to_mounts() -> None:
    assert _vfs_path("todo://todo.md") == "/todo/todo.md"
    assert _vfs_path("subagents://research/overview.md") == (
        "/subagents/research/overview.md"
    )
    assert _vfs_path("agent://notes/a.md") == "/notes/a.md"
    assert _vfs_path("/skills") == "/skills"
