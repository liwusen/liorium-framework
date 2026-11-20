from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

from liorium.core.types import Event
from liorium.frontend import FrontendBinding, FrontendSpec
from liorium.cli.session import CliSession
from liorium.cli.ui import Ui


class FakeAgent:
    def __init__(self) -> None:
        self.pushes: list[tuple[str, str]] = []
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue()

    def push(self, text: str, *, id: str, **_kwargs) -> None:
        self.pushes.append((text, id))

    async def _events(self):
        while True:
            event = await self.queue.get()
            if event is None:
                return
            yield event


def _session() -> tuple[CliSession, FakeAgent, list[Event]]:
    session = object.__new__(CliSession)
    agent = FakeAgent()
    rendered: list[Event] = []
    session.agent = agent  # type: ignore[assignment]
    session._events_iter = agent._events().__aiter__()
    session._waiters = {}
    session._turn_inputs = {}
    session._seq = itertools.count(1)
    session.busy = False
    session.options = SimpleNamespace(json_mode=False, show_reasoning=False)
    session.ui = Ui(color=False)
    session._render_event = rendered.append  # type: ignore[method-assign]
    session._pump_task = asyncio.create_task(session._pump_events())
    return session, agent, rendered


async def test_pump_does_not_steal_foreign_turn():
    session, agent, rendered = _session()
    await agent.queue.put(Event("start", {"turn_id": "page", "inputs": ["page:1"]}))
    await agent.queue.put(Event("done", {"turn_id": "page"}))

    task = asyncio.create_task(session.run_turn("hi"))
    await asyncio.sleep(0)
    await agent.queue.put(Event("start", {"turn_id": "cli", "inputs": ["cli:1"]}))
    await agent.queue.put(Event("delta", {"content": "hello"}))
    await agent.queue.put(Event("done", {"turn_id": "cli"}))
    ok = await asyncio.wait_for(task, timeout=2)
    assert ok is True
    assert agent.pushes == [("hi", "cli:1")]
    assert [event.get("turn_id") for event in rendered if event.type == "start"] == ["page", "cli"]
    assert session.busy is False
    await agent.queue.put(None)
    await session._pump_task


async def test_pump_resolves_error_as_false():
    session, agent, _rendered = _session()
    task = asyncio.create_task(session.run_turn("hi"))
    await asyncio.sleep(0)
    await agent.queue.put(Event("start", {"turn_id": "t", "inputs": ["cli:1"]}))
    await agent.queue.put(Event("error", {"turn_id": "t", "error": "boom"}))
    ok = await asyncio.wait_for(task, timeout=2)
    assert ok is False
    await agent.queue.put(None)
    await session._pump_task


async def test_pump_fails_pending_waiters_on_stream_end():
    session, agent, _rendered = _session()
    task = asyncio.create_task(session.run_turn("hi"))
    await asyncio.sleep(0)
    await agent.queue.put(None)
    ok = await asyncio.wait_for(task, timeout=2)
    assert ok is False
    await session._pump_task


class _Frontend:
    def __init__(self, label: str) -> None:
        self.label = label
        self.started = 0
        self.stopped = 0
        self.handle = None

    async def start(self, handle) -> None:
        self.started += 1
        self.handle = handle

    async def stop(self) -> None:
        self.stopped += 1


async def test_start_and_reconcile_frontends():
    session = object.__new__(CliSession)
    session.agent = object()
    session.ui = Ui(color=False)
    session.frontends = []
    made: list[_Frontend] = []

    def factory(spec: FrontendSpec):
        item = _Frontend(spec.id)
        made.append(item)
        return item

    binding = FrontendBinding(id="nimble", factory=factory, config={"tunnel": False})
    build = SimpleNamespace(frontends=(binding,))
    await session._start_frontends(build)
    assert len(session.frontends) == 1
    assert made[0].started == 1
    assert made[0].handle.conversation == "local"

    await session._reconcile_frontends(build)
    assert made[0].stopped == 0  # 配置没变，不重启

    changed = FrontendBinding(id="nimble", factory=factory, config={"tunnel": True})
    await session._reconcile_frontends(SimpleNamespace(frontends=(changed,)))
    assert made[0].stopped == 1
    assert made[1].started == 1

    await session._stop_frontends()
    assert made[1].stopped == 1
