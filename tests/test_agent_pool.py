"""Agent 池（森林）：加载校验、启停隔离、add/remove/reload 差量。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import liorium.pool.pool as pool_module
from liorium.frontend import FrontendBinding
from liorium.pool import AgentPool, PoolConfigError, PoolError, PoolRoute
from liorium.profile import build_profile as real_build_profile

RECORD: list[tuple[str, str]] = []
CURRENT_BINDINGS: list[FrontendBinding] = []
FAIL_AGENTS: set[str] = set()
APPLY_FAILURES: set[str] = set()


class RecordingFrontend:
    def __init__(self, spec: Any) -> None:
        self.spec = spec
        self.state = "new"
        self.error: str | None = None

    async def start(self, handle: Any) -> None:
        RECORD.append(("fe.start", self.spec.conversation))
        self.state = "running"

    async def stop(self) -> None:
        RECORD.append(("fe.stop", self.spec.conversation))
        self.state = "stopped"


def _binding(config: dict[str, Any] | None = None, *, frontend_id: str = "rec") -> FrontendBinding:
    return FrontendBinding(
        id=frontend_id,
        factory=RecordingFrontend,
        config=config or {},
    )


class FakeAgent:
    def __init__(self, spec: Any) -> None:
        self.spec = spec
        self.model_factory: Any = None
        self.compact_model_factory: Any = None
        self.closed = False
        self.applied: list[Any] = []

    async def start(self) -> None:
        if self.spec.id in FAIL_AGENTS:
            raise RuntimeError("boom")
        RECORD.append(("agent.start", self.spec.id))

    async def close(self) -> None:
        self.closed = True
        RECORD.append(("agent.close", self.spec.id))

    async def apply(self, spec: Any, *, force: bool = False) -> Any:
        if spec.id != self.spec.id or spec.inbox_dir != self.spec.inbox_dir:
            raise RuntimeError("inbox_dir 是身份的一部分")
        if spec.id in APPLY_FAILURES:
            return SimpleNamespace(failed=(("realms", "boom"),), changed=(), skipped=())
        self.spec = spec
        self.applied.append((spec, force))
        return SimpleNamespace(failed=(), changed=("realms",), skipped=())

    def status(self) -> Any:
        return SimpleNamespace(agent_id=self.spec.id, running=False, realms=())


class FakeBuild:
    def __init__(self, spec: Any, frontends: list[FrontendBinding], inner: Any) -> None:
        self.spec = spec
        self.frontends = frontends
        self.pool = inner.pool
        self.closed = False
        self._inner = inner

    def create_agent(self) -> FakeAgent:
        return FakeAgent(self.spec)

    async def close(self) -> None:
        self.closed = True
        await self._inner.close()


class FakeRegistry:
    def default_label(self) -> str:
        return "fake::model"

    def resolve(self, label: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(label=label, context_window=0)


def _fake_build(profile: Any, *, registry: Any = None) -> FakeBuild:
    inner = real_build_profile(profile, registry=FakeRegistry())
    return FakeBuild(inner.spec, list(CURRENT_BINDINGS), inner)


@pytest.fixture(autouse=True)
def _patch_build(monkeypatch: pytest.MonkeyPatch) -> None:
    RECORD.clear()
    CURRENT_BINDINGS.clear()
    FAIL_AGENTS.clear()
    APPLY_FAILURES.clear()
    monkeypatch.setattr(pool_module, "build_profile", _fake_build)


def _persona(tmp_path: Path, *, name: str, ident: str, inbox: str = "${inbox}") -> Path:
    path = tmp_path / name
    path.write_text(
        json.dumps({"version": 1, "id": ident, "inbox": inbox, "prompt": []}),
        encoding="utf-8",
    )
    return path


def _pool_file(tmp_path: Path, routes: list[dict[str, Any]], limits: dict[str, Any] | None = None) -> Path:
    payload = {"version": 1, "routes": routes}
    if limits is not None:
        payload["limits"] = limits
    path = tmp_path / "pool.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _standard(tmp_path: Path, limits: dict[str, Any] | None = None) -> Path:
    _persona(tmp_path, name="alice.json", ident="alice")
    return _pool_file(
        tmp_path,
        [
            {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "i1"}},
            {"conversation": "c2", "profile": "alice.json", "vars": {"inbox": "i2"}},
        ],
        limits,
    )


# -- 加载期校验 --------------------------------------------------------------


def test_load_validates_and_keeps_order(tmp_path: Path) -> None:
    pool = AgentPool.load(_standard(tmp_path))

    assert pool.conversations() == ("c1", "c2")
    assert [route.vars["inbox"] for route in pool.routes()] == ["i1", "i2"]
    assert pool.limits.max_sessions == 8


def test_load_index_password(tmp_path: Path) -> None:
    _persona(tmp_path, name="alice.json", ident="alice")
    path = tmp_path / "pool.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": [
                    {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "i1"}}
                ],
                "index": {"password": "secret"},
            }
        ),
        encoding="utf-8",
    )

    pool = AgentPool.load(path)
    assert pool.index_password == "secret"


async def test_reload_updates_index_password(tmp_path: Path) -> None:
    path = _standard(tmp_path)
    pool = AgentPool.load(path)
    await pool.start()
    data = json.loads(path.read_text(encoding="utf-8"))
    data["index"] = {"password": "rotated"}
    path.write_text(json.dumps(data), encoding="utf-8")

    report = await pool.reload()

    assert report.failed == ()
    assert pool.index_password == "rotated"
    await pool.stop()


def test_pool_route_is_frozen(tmp_path: Path) -> None:
    route = PoolRoute(conversation="c1", profile="p.json", vars={"inbox": "i1"})
    with pytest.raises(Exception):
        route.conversation = "c2"  # type: ignore[misc]


def test_duplicate_conversation_fails(tmp_path: Path) -> None:
    _persona(tmp_path, name="alice.json", ident="alice")
    path = _pool_file(
        tmp_path,
        [
            {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "i1"}},
            {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "i2"}},
        ],
    )
    with pytest.raises(PoolConfigError, match="重复"):
        AgentPool.load(path)


def test_max_sessions_is_a_hard_cap(tmp_path: Path) -> None:
    path = _standard(tmp_path, limits={"max_sessions": 1})
    with pytest.raises(PoolConfigError, match="max_sessions"):
        AgentPool.load(path)


def test_inbox_collision_fails(tmp_path: Path) -> None:
    _persona(tmp_path, name="alice.json", ident="alice")
    path = _pool_file(
        tmp_path,
        [
            {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "same"}},
            {"conversation": "c2", "profile": "alice.json", "vars": {"inbox": "same"}},
        ],
    )
    with pytest.raises(PoolConfigError, match="inbox_dir 冲突"):
        AgentPool.load(path)


def test_conversation_variable_must_not_be_echoed(tmp_path: Path) -> None:
    _persona(tmp_path, name="alice.json", ident="alice")
    path = _pool_file(
        tmp_path,
        [
            {
                "conversation": "c1",
                "profile": "alice.json",
                "vars": {"inbox": "i1", "conversation": "shadow"},
            }
        ],
    )
    with pytest.raises(PoolConfigError, match="conversation"):
        AgentPool.load(path)


def test_undefined_variable_fails_at_load(tmp_path: Path) -> None:
    _persona(tmp_path, name="alice.json", ident="alice", inbox="${missing}")
    path = _pool_file(tmp_path, [{"conversation": "c1", "profile": "alice.json"}])
    with pytest.raises(PoolConfigError, match="missing"):
        AgentPool.load(path)


def test_missing_profile_fails_at_load(tmp_path: Path) -> None:
    path = _pool_file(tmp_path, [{"conversation": "c1", "profile": "nope.json"}])
    with pytest.raises(PoolConfigError, match="不存在"):
        AgentPool.load(path)


def _prefix_profiles(*configs: dict[str, Any]) -> dict[str, Any]:
    """``conversation -> profile``：只带 ``frontend_bindings`` 的最小形状。"""
    profiles: dict[str, Any] = {}
    for conversation, config in zip(("c1", "c2"), configs):
        binding = SimpleNamespace(id="avatar", config=config)
        profiles[conversation] = SimpleNamespace(
            frontend_bindings={"avatar": binding}
        )
    return profiles


def test_duplicate_http_prefix_fails_at_load() -> None:
    """两个会话解析到同一前缀 → 加载期报错并点名两个会话。"""
    profiles = _prefix_profiles(
        {"http_prefix": "/avatar/fixed"},
        {"http_prefix": "/avatar/fixed"},
    )
    with pytest.raises(PoolConfigError, match="http_prefix 冲突"):
        pool_module._check_http_prefixes(profiles)


def test_http_prefix_placeholder_is_unique_per_conversation(tmp_path: Path) -> None:
    CURRENT_BINDINGS.append(
        _binding({"http_prefix": "/avatar/${conversation}"}, frontend_id="avatar")
    )
    pool = AgentPool.load(_standard(tmp_path))
    assert pool.conversations() == ("c1", "c2")


def test_http_prefix_placeholder_check() -> None:
    profiles = _prefix_profiles(
        {"http_prefix": "/avatar/${conversation}"},
        {"http_prefix": "/avatar/${conversation}"},
    )
    pool_module._check_http_prefixes(profiles)


def test_http_prefix_charset_is_validated() -> None:
    profiles = _prefix_profiles({"http_prefix": "/avatar/../x"}, {})
    with pytest.raises(PoolConfigError, match="http_prefix 非法"):
        pool_module._check_http_prefixes(profiles)


# -- 启动 / 停止 -------------------------------------------------------------


async def test_start_isolates_failures_and_reports_status(tmp_path: Path) -> None:
    _persona(tmp_path, name="alice.json", ident="alice")
    _persona(tmp_path, name="bad.json", ident="bad")
    CURRENT_BINDINGS.append(_binding({"x": 1}))
    FAIL_AGENTS.add("bad")
    path = _pool_file(
        tmp_path,
        [
            {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "i1"}},
            {"conversation": "c2", "profile": "bad.json", "vars": {"inbox": "i2"}},
        ],
    )
    pool = AgentPool.load(path)

    report = await pool.start()

    assert report.started == ("c1",)
    assert [key for key, _ in report.failed] == ["c2"]
    assert pool.conversations() == ("c1", "c2")
    status = pool.status()
    assert [item.conversation for item in status.conversations] == ["c1"]
    assert status.conversations[0].frontends[0].state == "running"
    assert ("fe.start", "c1") in RECORD
    await pool.stop()


async def test_stop_is_reverse_order_and_idempotent(tmp_path: Path) -> None:
    CURRENT_BINDINGS.append(_binding())
    pool = AgentPool.load(_standard(tmp_path))
    await pool.start()
    RECORD.clear()

    await pool.stop()
    await pool.stop()

    assert RECORD == [
        ("fe.stop", "c2"),
        ("agent.close", "alice"),
        ("fe.stop", "c1"),
        ("agent.close", "alice"),
    ]
    assert pool.status().conversations == ()


async def test_frontend_start_failure_degrades_only_that_frontend(tmp_path: Path) -> None:
    class Broken(RecordingFrontend):
        async def start(self, handle: Any) -> None:
            raise RuntimeError("nope")

    CURRENT_BINDINGS.append(FrontendBinding(id="rec", factory=Broken, config={}))
    pool = AgentPool.load(_standard(tmp_path))

    report = await pool.start()

    assert report.started == ("c1", "c2")
    status = pool.status()
    assert [item.frontends[0].state for item in status.conversations] == ["failed", "failed"]
    assert "nope" in (status.conversations[0].frontends[0].error or "")
    await pool.stop()


# -- 运行期增删 --------------------------------------------------------------


async def test_add_and_remove(tmp_path: Path) -> None:
    pool = AgentPool.load(_standard(tmp_path))
    await pool.start()

    _persona(tmp_path, name="bob.json", ident="bob")
    await pool.add(
        PoolRoute(conversation="c3", profile="bob.json", vars={"inbox": "i3"})
    )
    assert "c3" in pool.conversations()
    assert any(item.conversation == "c3" for item in pool.status().conversations)

    with pytest.raises(PoolError, match="已存在"):
        await pool.add(PoolRoute(conversation="c3", profile="bob.json", vars={"inbox": "i3"}))

    await pool.remove("c3")
    assert "c3" not in pool.conversations()
    await pool.stop()


async def test_add_respects_max_sessions(tmp_path: Path) -> None:
    path = _standard(tmp_path, limits={"max_sessions": 2})
    pool = AgentPool.load(path)
    _persona(tmp_path, name="bob.json", ident="bob")
    with pytest.raises(PoolError, match="max_sessions"):
        await pool.add(PoolRoute(conversation="c3", profile="bob.json", vars={"inbox": "i3"}))


# -- reload ------------------------------------------------------------------


async def test_reload_adds_removes_and_applies(tmp_path: Path) -> None:
    CURRENT_BINDINGS.append(_binding({"v": 1}))
    path = _standard(tmp_path)
    pool = AgentPool.load(path)
    await pool.start()
    _persona(tmp_path, name="bob.json", ident="bob")
    _pool_file(
        tmp_path,
        [
            {"conversation": "c2", "profile": "alice.json", "vars": {"inbox": "i2"}},
            {"conversation": "c3", "profile": "bob.json", "vars": {"inbox": "i3"}},
        ],
    )

    report = await pool.reload()

    assert set(report.applied) == {"c2", "c3"}
    assert report.failed == ()
    assert set(pool.conversations()) == {"c2", "c3"}
    await pool.stop()


async def test_reload_restarts_only_changed_frontends(tmp_path: Path) -> None:
    CURRENT_BINDINGS.append(_binding({"v": 1}))
    path = _standard(tmp_path)
    pool = AgentPool.load(path)
    await pool.start()
    RECORD.clear()

    CURRENT_BINDINGS[0] = _binding({"v": 2})
    report = await pool.reload()

    assert set(report.applied) == {"c1", "c2"}
    assert ("fe.stop", "c1") in RECORD and ("fe.stop", "c2") in RECORD
    assert ("fe.start", "c1") in RECORD and ("fe.start", "c2") in RECORD
    await pool.stop()


async def test_reload_failure_keeps_old_session(tmp_path: Path) -> None:
    CURRENT_BINDINGS.append(_binding())
    path = _standard(tmp_path)
    pool = AgentPool.load(path)
    await pool.start()
    APPLY_FAILURES.add("alice")

    report = await pool.reload()

    assert report.applied == ()
    assert {key for key, _ in report.failed} == {"c1", "c2"}
    assert set(pool.conversations()) == {"c1", "c2"}
    assert len(pool.status().conversations) == 2
    await pool.stop()


async def test_reload_rejects_inbox_identity_change(tmp_path: Path) -> None:
    CURRENT_BINDINGS.append(_binding())
    path = _standard(tmp_path)
    pool = AgentPool.load(path)
    await pool.start()
    # 路由改到另一个 inbox ⇒ apply() 的身份不可变会拒绝
    _pool_file(
        tmp_path,
        [
            {"conversation": "c1", "profile": "alice.json", "vars": {"inbox": "moved"}},
        ],
    )
    report = await pool.reload()
    assert [key for key, _ in report.failed] == ["c1"]
    assert "inbox_dir" in report.failed[0][1] or "身份" in report.failed[0][1]
    await pool.stop()
