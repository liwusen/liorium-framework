"""池 + 真 Agent + 真事件流：入站 → 回合 → Outbound 回复（假模型，永不联网）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import liorium.pool.pool as pool_module
from liorium.pool import AgentPool
from liorium.profile import build_profile as real_build_profile
from liorium_testkit import ScriptedChatModel

_FRONTEND = '''
import asyncio
from pathlib import Path

from liorium.frontend import Inbound


class Fe:
    id = "fe"
    Config = None

    def __init__(self, spec):
        self.spec = spec
        self.state = "new"

    async def start(self, handle):
        self.state = "running"
        self._task = asyncio.create_task(self._run(handle))

    async def _run(self, handle):
        target = Path(self.spec.config["out"])

        async def consume():
            async for message in handle.outbound():
                target.write_text(message.text, encoding="utf-8")
                return

        consumer = asyncio.create_task(consume())
        for _ in range(5):
            await asyncio.sleep(0)
        await handle.deliver(
            Inbound(
                conversation=self.spec.conversation,
                message_id="m1",
                sender="u1",
                text="hi",
            )
        )
        await consumer

    async def stop(self):
        self.state = "stopped"
        task = getattr(self, "_task", None)
        if task is not None:
            task.cancel()
'''


class _FakeModelPool:
    def __init__(self, model: Any) -> None:
        self._model = model

    def chat(self, _label: str) -> Any:
        return self._model

    def compact(self, _label: str) -> Any:
        return self._model

    async def aclose(self) -> None:
        return None


async def test_real_agent_roundtrip_through_pool(tmp_path: Path, monkeypatch: Any) -> None:
    out = tmp_path / "reply.txt"
    (tmp_path / "fe.py").write_text(_FRONTEND, encoding="utf-8")
    (tmp_path / "providers.json").write_text(
        json.dumps(
            {
                "main_model": "Fake::m",
                "providers": [
                    {
                        "name": "Fake",
                        "base_url": "https://example.invalid/v1",
                        "key": "test-key",
                        "models": ["m"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "alice.json").write_text(
        json.dumps(
            {
                "version": 1,
                "id": "alice",
                "provider_file": "providers.json",
                "inbox": "${inbox}",
                "frontends": [
                    {
                        "id": "fe",
                        "source": "./fe.py:Fe",
                        "config": {"out": str(out)},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pool_path = tmp_path / "pool.json"
    pool_path.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": [
                    {
                        "conversation": "c1",
                        "profile": "alice.json",
                        "vars": {"inbox": "agents/alice"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    model = ScriptedChatModel(responses=["你好呀"])

    def patched_build(profile: Any, *, registry: Any = None) -> Any:
        build = real_build_profile(profile, registry=registry)
        object.__setattr__(build, "pool", _FakeModelPool(model))
        return build

    monkeypatch.setattr(pool_module, "build_profile", patched_build)

    pool = AgentPool.load(pool_path)
    report = await pool.start()
    try:
        assert report.started == ("c1",)
        for _ in range(250):
            if out.is_file():
                break
            await asyncio.sleep(0.02)
        assert out.read_text(encoding="utf-8") == "你好呀"
        status = pool.status()
        assert status.conversations[0].frontends[0].state == "running"
    finally:
        await pool.stop()

    assert pool.status().conversations == ()
    assert model.calls, "模型没有被调用"
