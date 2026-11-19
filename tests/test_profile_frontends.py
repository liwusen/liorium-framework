"""Profile 接入：``frontends`` 条目、``vars`` 注入、realm 工厂模式。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from liorium.profile import AgentProfile, ProfileSchemaError, ProfileSourceError

_HELPER = '''
from pydantic import BaseModel

CREATED = 0


class FrontendConfig(BaseModel):
    peer: str
    limit: int = 2


class DummyFrontend:
    id = "dummy"
    Config = FrontendConfig
    requires = ()

    def __init__(self, spec):
        self.spec = spec

    async def start(self, handle):
        return None

    async def stop(self):
        return None


def make_dummy(spec):
    return DummyFrontend(spec)


make_dummy.id = "dummy"
make_dummy.Config = FrontendConfig


class RealmConfig(BaseModel):
    note: str = "hello"


class DummyRealm:
    id = "dummy"
    Config = RealmConfig
    requires = ()

    def __init__(self, spec):
        global CREATED
        CREATED += 1
        self.spec = spec


def make_realm(spec):
    return DummyRealm(spec)


make_realm.id = "dummy"
make_realm.Config = RealmConfig
'''


def _profile(tmp_path: Path, *, frontends: list[dict[str, Any]] | None = None) -> Path:
    (tmp_path / "fx.py").write_text(_HELPER, encoding="utf-8")
    payload = {
        "version": 1,
        "id": "alice",
        "inbox": "${inbox}",
        "frontends": frontends
        if frontends is not None
        else [
            {
                "id": "dummy",
                "source": "./fx.py:make_dummy",
                "config": {"peer": "${conversation}"},
            }
        ],
        "realms": [{"id": "dummy", "source": "./fx.py:make_realm", "config": {}}],
    }
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_frontends_load_with_vars_and_config_defaults(tmp_path: Path) -> None:
    profile = AgentProfile.load(
        _profile(tmp_path), vars={"inbox": "a", "conversation": "wxid_a"}
    )

    assert profile.frontends[0].id == "dummy"
    assert profile.frontends[0].config == {"peer": "wxid_a", "limit": 2}
    binding = profile.frontend_bindings["dummy"]
    assert binding.factory.__name__ == "make_dummy"
    assert binding.config["peer"] == "wxid_a"


def test_class_source_is_also_accepted(tmp_path: Path) -> None:
    path = _profile(
        tmp_path,
        frontends=[
            {
                "id": "dummy",
                "source": "./fx.py:DummyFrontend",
                "config": {"peer": "p"},
            }
        ],
    )
    profile = AgentProfile.load(path, vars={"inbox": "a", "conversation": "c"})
    assert profile.frontend_bindings["dummy"].factory.__name__ == "DummyFrontend"


def test_vars_override_environment_and_are_required(tmp_path: Path) -> None:
    path = _profile(tmp_path)
    profile = AgentProfile.load(
        path,
        env={"inbox": "from-env", "conversation": "env-peer"},
        vars={"inbox": "route-inbox", "conversation": "route-peer"},
    )
    assert profile.inbox == "route-inbox"
    assert profile.frontends[0].config["peer"] == "route-peer"

    with pytest.raises(ProfileSchemaError, match="conversation"):
        AgentProfile.load(path, env={"inbox": "x"})


def test_frontend_id_mismatch_is_a_source_error(tmp_path: Path) -> None:
    path = _profile(
        tmp_path,
        frontends=[{"id": "other", "source": "./fx.py:make_dummy", "config": {"peer": "p"}}],
    )
    with pytest.raises(ProfileSourceError, match="不一致"):
        AgentProfile.load(path, vars={"inbox": "a", "conversation": "c"})


def test_duplicate_frontend_ids_fail_at_schema(tmp_path: Path) -> None:
    path = _profile(
        tmp_path,
        frontends=[
            {"id": "dummy", "source": "./fx.py:make_dummy", "config": {"peer": "p"}},
            {"id": "dummy", "source": "./fx.py:make_dummy", "config": {"peer": "p"}},
        ],
    )
    with pytest.raises(ProfileSchemaError, match="重复"):
        AgentProfile.load(path, vars={"inbox": "a", "conversation": "c"})


def test_realm_factory_mode_validates_config_and_is_lazy(tmp_path: Path) -> None:
    profile = AgentProfile.load(
        _profile(tmp_path), vars={"inbox": "a", "conversation": "c"}
    )

    factory = profile.realm_factories["dummy"]
    assert factory.__name__ == "make_realm"
    assert profile.realms[0].config == {"note": "hello"}
    assert factory.__globals__["CREATED"] == 0, "加载期绝不能调用工厂"


def test_build_carries_frontend_bindings_and_vars_inbox(tmp_path: Path) -> None:
    profile = AgentProfile.load(
        _profile(tmp_path), vars={"inbox": "a", "conversation": "c"}
    )

    class FakeRegistry:
        def default_label(self) -> str:
            return "p::m"

        def resolve(self, label: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(label=label, context_window=0)

    build = profile.build(registry=FakeRegistry())
    try:
        assert build.spec.id == "alice"
        assert build.spec.inbox_dir.name == "a"
        assert [item.id for item in build.frontends] == ["dummy"]
        assert build.frontends[0].config["peer"] == "c"
    finally:
        import asyncio

        asyncio.run(build.close())
