from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from liorium.core.types import Text
from liorium.nimble import NimbleFrontendConfig, NimbleRealm
from liorium.nimble.hub import get_hub, reset_hub
from liorium.nimble.realm import DOCS_PREFIX, MOUNT_PREFIX
from liorium.realm_base import RealmContext, RealmMessage
from liorium.realm_base.base import JsonStateStore
from liorium.vfs.fs import VirtualFileSystem


class FakeHost:
    def __init__(self) -> None:
        self.pushes: list[tuple[str, str, str]] = []
        self.emits: list[tuple[str, dict]] = []

    def emit(self, name: str, data) -> None:
        self.emits.append((name, dict(data)))

    def push(self, text: str, *, bucket: str = "environment", origin: str = "", timeout=None) -> str:
        self.pushes.append((text, bucket, origin))
        return "entry"

    def interrupt(self, reason: str = "realm") -> bool:
        return False

    def turn_info(self):
        return None


async def _setup(tmp: Path, **config):
    await reset_hub()
    hub = get_hub()
    hub.configure(NimbleFrontendConfig(tunnel=False))

    async def handler(window_id, payload, wake):
        return True

    owner = ("agent", str((tmp / "inbox").resolve()))
    hub.register_frontend(owner, handler)
    realm = NimbleRealm(SimpleNamespace(config=config) if config else None)
    host = FakeHost()
    ctx = RealmContext(
        realm_id="nimble",
        vfs=VirtualFileSystem(owner_id="agent"),
        state=JsonStateStore(tmp / "state.json"),
        agent_id="agent",
        inbox_dir=tmp / "inbox",
        workspace_root=tmp,
        host=host,
    )
    for mount in realm.mounts().values():
        ctx.vfs.mount(mount)
    await realm.start(ctx)
    return hub, realm, host, ctx, owner


async def test_docs_and_templates_are_mounted():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, _host, _ctx, _owner = await _setup(tmp)
        mounts = realm.mounts()
        assert set(mounts) == {MOUNT_PREFIX, DOCS_PREFIX}
        docs = mounts[DOCS_PREFIX]
        assert docs.readonly is True
        assert docs.vfs is not None
        doc = await docs.vfs.read_text("/README.md")
        assert "灵动窗口" in doc
        gomoku = await docs.vfs.read_text("/templates/gomoku.html")
        assert "nimble.sendMessage" in gomoku
        await realm.stop(_ctx)
        await reset_hub()


async def test_show_window_registers_vfs_and_returns_link():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, host, ctx, owner = await _setup(tmp)
        result = await realm.show_nimble_window("<div>hi</div>", title="标题")
        assert "http://127.0.0.1" in result
        assert "window_id:" in result
        window = hub.list_windows(owner)[0]
        summary = await realm._vfs.read_text(f"/{window.window_id}/summary")
        assert "链接:" in summary
        assert "标题: 标题" in summary
        code = await realm._vfs.read_text(f"/{window.window_id}/code-readonly")
        assert code == "<div>hi</div>"
        assert host.emits[-1][0] == "nimble.created"
        await realm.stop(ctx)
        await reset_hub()


async def test_console_write_and_wake_message():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, host, ctx, owner = await _setup(tmp)
        await realm.show_nimble_window("<div>hi</div>")
        window = hub.list_windows(owner)[0]
        await realm._vfs.write_async(
            f"/{window.window_id}/console", Text(json.dumps({"type": "move", "pos": [1, 1]}))
        )
        assert hub.read_console(window.window_id) == 'You>{"type":"move","pos":[1,1]}'
        name, emitted = host.emits[-1]
        assert name == "nimble.message"
        assert emitted["window_id"] == window.window_id
        assert emitted["payload"] == {"type": "move", "pos": [1, 1]}
        reply = await realm.on_message(
            RealmMessage(
                realm_id="nimble",
                name="nimble.message",
                data={"window_id": window.window_id, "payload": {"a": 1}, "wake": True},
            )
        )
        assert reply == "woken"
        assert host.pushes and host.pushes[-1][1] == "major"
        assert hub.read_console(window.window_id).endswith('Frontend>{"a":1}')
        await realm.stop(ctx)
        await reset_hub()


async def test_no_wake_records_only():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, host, ctx, owner = await _setup(tmp)
        await realm.show_nimble_window("<div>hi</div>")
        window = hub.list_windows(owner)[0]
        reply = await realm.on_message(
            RealmMessage(
                realm_id="nimble",
                name="nimble.message",
                data={"window_id": window.window_id, "payload": {"a": 1}, "wake": False},
            )
        )
        assert reply == "recorded"
        assert host.pushes == []
        await realm.stop(ctx)
        await reset_hub()


async def test_user_close_wakes_agent_close_does_not():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, host, ctx, owner = await _setup(tmp)
        await realm.show_nimble_window("<div>hi</div>", title="一")
        first = hub.list_windows(owner)[0]
        await realm.on_message(
            RealmMessage(
                realm_id="nimble",
                name="nimble.close",
                data={"window_id": first.window_id, "by_agent": False, "reason": "closed_by_user"},
            )
        )
        assert host.pushes and "已被用户关闭" in host.pushes[-1][0]
        assert hub.get(first.window_id) is None

        await realm.show_nimble_window("<div>hi</div>", title="二")
        second = hub.list_windows(owner)[0]
        before = len(host.pushes)
        await realm.close_nimble_window(second.window_id)
        assert len(host.pushes) == before
        assert hub.get(second.window_id) is None
        await realm.stop(ctx)
        await reset_hub()


async def test_rejects_full_document_and_respects_max_windows():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, host, ctx, owner = await _setup(tmp, max_windows=1)
        bad = await realm.show_nimble_window("<!doctype html><html></html>")
        assert "只接受 body 片段" in bad
        assert await realm.show_nimble_window("<div>1</div>") 
        second = await realm.show_nimble_window("<div>2</div>")
        assert "上限 max_windows=1" in second
        await realm.stop(ctx)
        await reset_hub()


async def test_expiry_closes_and_pushes():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, host, ctx, owner = await _setup(tmp)
        await realm.show_nimble_window("<div>hi</div>", lifespan=1)
        window = hub.list_windows(owner)[0]
        import asyncio

        await asyncio.sleep(1.3)
        assert hub.get(window.window_id) is None
        assert any("已到期关闭" in text for text, _bucket, _origin in host.pushes)
        await realm.stop(ctx)
        await reset_hub()


async def test_show_window_can_load_builtin_template():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        hub, realm, _host, ctx, owner = await _setup(tmp)
        result = await realm.show_nimble_window(
            "path:agent://docs/nimble/templates/tictactoe.html",
            title="棋",
        )
        assert "http://127.0.0.1" in result
        window = hub.list_windows(owner)[0]
        code = await realm._vfs.read_text(f"/{window.window_id}/code-readonly")
        assert "nimble.sendMessage" in code
        await realm.stop(ctx)
        await reset_hub()
