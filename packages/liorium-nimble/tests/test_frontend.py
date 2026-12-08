from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from liorium.frontend import (
    FrontendSpec,
    Outbound,
    list_index_links,
    reset_index_links,
)
from liorium.nimble import NimbleFrontend, NimbleFrontendConfig
from liorium.nimble.hub import get_hub, reset_hub


class FakeHandle:
    def __init__(self, inbox: Path) -> None:
        self.conversation = "local"
        self.inbox_dir = inbox.resolve()
        self.sent: list[tuple[str, str, dict]] = []
        self.queue: asyncio.Queue[Outbound | None] = asyncio.Queue()
        self.filters: dict = {}

    def status(self):
        return SimpleNamespace(agent_id="agent")

    async def send_to_realm(self, realm_id: str, name: str, data=None):
        self.sent.append((realm_id, name, dict(data or {})))
        return "ok"

    def outbound(self, **kwargs):
        self.filters = kwargs

        async def gen():
            while True:
                item = await self.queue.get()
                if item is None:
                    return
                yield item

        return gen()


@pytest.fixture(autouse=True)
async def clean_hub():
    await reset_hub()
    yield
    await reset_hub()


async def test_frontend_routes_page_messages_and_realm_frames(tmp_path: Path):
    reset_index_links()
    handle = FakeHandle(tmp_path / "inbox")
    frontend = NimbleFrontend(
        FrontendSpec(id="nimble", conversation="local", config={"tunnel": False})
    )
    await frontend.start(handle)
    await asyncio.sleep(0.05)
    hub = get_hub()
    assert hub.configured
    assert handle.filters["realms"] == ("nimble",)
    assert handle.filters["kinds"] == ("realm",)

    window = await hub.create_window(
        title="t",
        html="<div>x</div>",
        owner=("agent", str((tmp_path / "inbox").resolve())),
        recall_text="r",
        lifespan=60,
    )
    await handle.queue.put(
        Outbound(
            conversation="local",
            id="created",
            source="realm",
            kind="realm",
            realm="nimble",
            name="nimble.created",
            data={
                "window_id": window.window_id,
                "title": "t",
                "owner": {
                    "agent_id": "agent",
                    "inbox_dir": str((tmp_path / "inbox").resolve()),
                },
            },
        )
    )
    for _ in range(50):
        links = list_index_links()
        if links:
            break
        await asyncio.sleep(0.01)
    assert len(links) == 1
    assert links[0].conversation == "local"
    assert links[0].frontend_id == "nimble"
    assert links[0].title == "t"
    assert links[0].url == hub.window_link(window)
    assert "/n/" in links[0].url

    delivered = await hub.dispatch_message(window, {"x": 1}, True)
    assert handle.sent[-1] == (
        "nimble",
        "nimble.message",
        {"window_id": window.window_id, "payload": {"x": 1}, "wake": True},
    )

    published: list[tuple[str, object]] = []
    original_publish = hub.publish

    async def fake_publish(window_id: str, payload):
        published.append((window_id, payload))

    hub.publish = fake_publish  # type: ignore[method-assign]
    try:
        await handle.queue.put(
            Outbound(
                conversation="local",
                id="1",
                source="realm",
                kind="realm",
                realm="nimble",
                name="nimble.message",
                data={"window_id": window.window_id, "payload": {"type": "move"}},
            )
        )
        for _ in range(50):
            if published:
                break
            await asyncio.sleep(0.01)
        assert published == [(window.window_id, {"type": "move"})]
    finally:
        hub.publish = original_publish  # type: ignore[method-assign]
        await handle.queue.put(None)
        await frontend.stop()
    assert list_index_links() == []


async def test_frontend_start_requires_config_object(tmp_path: Path):
    frontend = NimbleFrontend(
        FrontendSpec(id="nimble", conversation="local", config={"tunnel": False})
    )
    assert isinstance(frontend._config, NimbleFrontendConfig)
    assert frontend.id == "nimble"
