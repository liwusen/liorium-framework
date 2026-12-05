"""``AvatarRealm``：六工具、能力缓存、交互分级与只读 VFS。

测试不 import ``liorium.agent``：``RealmContext`` + 假宿主端口就能覆盖全部行为。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from liorium.avatar_interact import realm as realm_module
from liorium.avatar_interact.realm import (
    AvatarRealm,
    CAPABILITY_REQUEST_MIN_INTERVAL_SECONDS,
    CAPABILITY_STALE_SECONDS,
    DOCS_PREFIX,
    INTERACTION_BUFFER_MAX,
    _summarize,
)
from liorium.core.errors import RealmError
from liorium.realm_base import JsonStateStore, RealmContext, RealmMessage
from liorium.vfs.fs import VirtualFileSystem


class FakeHost:
    """记录 ``emit`` / ``push`` / ``interrupt`` 的假宿主端口。"""

    def __init__(self, turn: Any = None) -> None:
        self.emits: list[tuple[str, dict[str, Any]]] = []
        self.pushes: list[dict[str, Any]] = []
        self.interrupts: list[str] = []
        self._turn = turn

    def emit(self, name: str, data: dict[str, Any]) -> None:
        self.emits.append((name, dict(data)))

    def push(
        self, text: str, *, bucket: str = "environment", origin: str = "", timeout=None
    ) -> str:
        entry_id = f"realm:avatar:{len(self.pushes) + 1}"
        self.pushes.append(
            {"text": text, "bucket": bucket, "origin": origin, "timeout": timeout, "id": entry_id}
        )
        return entry_id

    def interrupt(self, reason: str = "realm") -> bool:
        self.interrupts.append(reason)
        return True

    def turn_info(self):
        return self._turn

    def commands(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (data["command"], data["payload"])
            for name, data in self.emits
            if name == "avatar.command"
        ]

    def requests(self) -> int:
        return sum(1 for name, _ in self.emits if name == "avatar.request_capabilities")


class FakeSink:
    """Context 通道：记录 ``inject`` 的条目。"""

    def __init__(self) -> None:
        self.items: list[Any] = []

    def queue(self, items) -> None:
        self.items.extend(items)


async def started(
    tmp_path: Path, *, turn: Any = None
) -> tuple[AvatarRealm, RealmContext, FakeHost, FakeSink]:
    realm = AvatarRealm()
    host = FakeHost(turn=turn)
    sink = FakeSink()
    ctx = RealmContext(
        realm_id="avatar",
        vfs=VirtualFileSystem(owner_id="avatar"),
        state=JsonStateStore(tmp_path / "realm_state" / "avatar.json", realm_id="avatar"),
        host=host,
        context=sink,
    )
    await realm.start(ctx)
    return realm, ctx, host, sink


def message(name: str, data: dict[str, Any] | None = None) -> RealmMessage:
    return RealmMessage(realm_id="avatar", name=name, data=data or {})


async def report(
    realm: AvatarRealm,
    *,
    model_type: str = "live2d",
    emotions: list[str] | None = None,
    expressions: list[str] | None = None,
    motions: list[str] | None = None,
    facs_keys: list[str] | None = None,
) -> dict[str, Any]:
    raw = await realm.on_message(
        message(
            "avatar.report_capabilities",
            {
                "capabilities": {
                    "model_type": model_type,
                    "model_path": "models/test/model3.json",
                    "emotions": emotions if emotions is not None else ["neutral", "happy"],
                    "expressions": expressions if expressions is not None else ["smile"],
                    "motions": motions if motions is not None else ["Idle", "Tap"],
                    "facs_keys": facs_keys if facs_keys is not None else ["headZ", "browInnerUp"],
                    "profile_source": "generated",
                }
            },
        )
    )
    return json.loads(raw)


async def interact(
    realm: AvatarRealm, *, tier: str = "light", kind: str = "tap", summary: str = ""
) -> dict[str, Any]:
    raw = await realm.on_message(
        message(
            "avatar.interaction",
            {
                "interaction": {
                    "tier": tier,
                    "kind": kind,
                    "at": realm_module._now(),
                    **({"summary": summary} if summary else {}),
                }
            },
        )
    )
    return json.loads(raw)


# ---------------------------------------------------------------------------
# 契约 / 工具
# ---------------------------------------------------------------------------


async def test_class_contract_and_tool_names(tmp_path: Path) -> None:
    realm, _ctx, _host, _sink = await started(tmp_path)
    assert realm.id == "avatar"
    assert realm.state_scope == "agent"
    assert realm.instance_scope == "agent"
    assert {tool.name for tool in realm.tools()} == {
        "listAvatarCapabilities",
        "setAvatarEmotion",
        "setAvatarExpression",
        "playAvatarMotion",
        "setAvatarParameters",
        "clearAvatarPerformance",
    }


async def test_six_tools_emit_commands_with_faust_shapes(tmp_path: Path) -> None:
    realm, _ctx, host, _sink = await started(tmp_path)
    await report(realm)

    caps = json.loads(await realm.listAvatarCapabilities())
    assert caps["status"] == "ok"
    assert caps["model_type"] == "live2d"
    assert caps["motions"] == ["Idle", "Tap"]
    assert caps["facs_keys"] == ["headZ", "browInnerUp"]
    assert caps["capabilities_age"] >= 0

    emotion = json.loads(await realm.setAvatarEmotion("happy", 0.8))
    assert emotion == {
        "status": "ok",
        "command": "AVATAR_EMOTION",
        "applied": {"emotion": "happy", "intensity": 0.8},
        "clamped": [],
        "hold_ms": 0,
    }

    expression = json.loads(await realm.setAvatarExpression("smile", 2.5))
    assert expression["command"] == "AVATAR_EXPRESSION"
    assert expression["hold_ms"] == 2500

    motion = json.loads(await realm.playAvatarMotion("Tap"))
    assert motion["command"] == "AVATAR_MOTION"
    assert motion["hold_ms"] == 3000

    facs = json.loads(await realm.setAvatarParameters({"headZ": 1.0}, 1.0))
    assert facs["command"] == "AVATAR_FACS"
    assert facs["applied"] == {"headZ": 1.0}
    assert facs["hold_ms"] == 1000

    cleared = json.loads(await realm.clearAvatarPerformance())
    assert cleared["command"] == "AVATAR_CLEAR"
    assert cleared["applied"] == {"scope": "all"}

    assert [cmd for cmd, _ in host.commands()] == [
        "AVATAR_EMOTION",
        "AVATAR_EXPRESSION",
        "AVATAR_MOTION",
        "AVATAR_FACS",
        "AVATAR_CLEAR",
    ]


async def test_tool_errors_unknown_names_and_images_branch(tmp_path: Path) -> None:
    realm, _ctx, host, _sink = await started(tmp_path)
    await report(
        realm,
        model_type="images",
        emotions=["neutral"],
        expressions=[],
        motions=[],
        facs_keys=[],
    )

    unknown = json.loads(await realm.setAvatarExpression("smile"))
    assert unknown["status"] == "error"
    assert "未知情绪图组" in unknown["error"]
    assert unknown["available"] == ["neutral"]

    motion = json.loads(await realm.playAvatarMotion("Tap"))
    assert motion["status"] == "error"
    assert "图片模型没有动作组" in motion["error"]

    facs = json.loads(await realm.setAvatarParameters({"headZ": 0.2}))
    assert facs["status"] == "error"
    assert "无可用参数层" in facs["error"]

    emotion = json.loads(await realm.setAvatarEmotion("neutral"))
    assert emotion["status"] == "ok"
    assert [cmd for cmd, _ in host.commands()] == ["AVATAR_EMOTION"]


async def test_hold_seconds_clamped_and_intensity_and_facs_clamped(tmp_path: Path) -> None:
    realm, _ctx, _host, _sink = await started(tmp_path)
    await report(realm, facs_keys=["headZ", "gazeX"])

    hot = json.loads(await realm.setAvatarEmotion("happy", 2.0))
    assert hot["applied"]["intensity"] == 1.0
    assert hot["clamped"] == ["intensity"]

    cold = json.loads(await realm.setAvatarEmotion("happy", -1))
    assert cold["applied"]["intensity"] == 0.0
    assert cold["clamped"] == ["intensity"]

    assert json.loads(await realm.setAvatarExpression("smile", 0))["hold_ms"] == 0
    assert json.loads(await realm.setAvatarExpression("smile", 30))["hold_ms"] == 30000
    assert json.loads(await realm.setAvatarExpression("smile", 99))["hold_ms"] == 30000
    assert json.loads(await realm.setAvatarExpression("smile", -5))["hold_ms"] == 0
    assert json.loads(await realm.playAvatarMotion("Tap", None))["hold_ms"] == 3000

    facs = json.loads(await realm.setAvatarParameters({"headZ": 5, "gazeX": -3}, 60))
    assert facs["applied"] == {"headZ": 1.0, "gazeX": -1.0}
    assert facs["clamped"] == ["headZ", "gazeX"]
    assert facs["hold_ms"] == 30000

    bad = json.loads(await realm.setAvatarParameters({"headZ": float("nan")}))
    assert bad["status"] == "error"
    assert "有穷数" in bad["error"]

    unavailable = json.loads(await realm.setAvatarParameters({"mouthOpen": 0.1}))
    assert unavailable["status"] == "error"
    assert "键不可用" in unavailable["error"]

    empty = json.loads(await realm.setAvatarParameters({}))
    assert empty["status"] == "error"

    scope = json.loads(await realm.clearAvatarPerformance("everything"))
    assert scope["status"] == "error"
    assert scope["available"] == ["all", "facs", "native"]


# ---------------------------------------------------------------------------
# 能力缓存 / 上报请求节流
# ---------------------------------------------------------------------------


async def test_missing_capabilities_error_and_request_throttled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, _ctx, host, _sink = await started(tmp_path)
    clock = {"now": 1000.0}
    monkeypatch.setattr(realm_module, "_now", lambda: clock["now"])

    first = json.loads(await realm.listAvatarCapabilities())
    assert first["status"] == "error"
    assert "前端尚未上报模型能力" in first["error"]
    assert host.requests() == 1

    clock["now"] += CAPABILITY_REQUEST_MIN_INTERVAL_SECONDS - 1
    second = json.loads(await realm.setAvatarEmotion("happy"))
    assert second["status"] == "error"
    assert host.requests() == 1

    clock["now"] += 2
    third = json.loads(await realm.setAvatarEmotion("happy"))
    assert third["status"] == "error"
    assert host.requests() == 2


async def test_stale_capabilities_error_and_rereport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, _ctx, host, _sink = await started(tmp_path)
    clock = {"now": 2000.0}
    monkeypatch.setattr(realm_module, "_now", lambda: clock["now"])
    await report(realm)

    clock["now"] += CAPABILITY_STALE_SECONDS + 30
    stale = json.loads(await realm.listAvatarCapabilities())
    assert stale["status"] == "error"
    assert "未上报能力" in stale["error"]
    assert host.requests() == 1

    again = json.loads(await realm.listAvatarCapabilities())
    assert again["status"] == "error"
    assert host.requests() == 1


async def test_report_echoes_unknown_facs_and_get_state(tmp_path: Path) -> None:
    realm, _ctx, _host, _sink = await started(tmp_path)
    result = await report(
        realm,
        model_type="WEIRD",
        facs_keys=["headZ", "notAKnownKey", "  ", "gazeX"],
    )
    assert result["status"] == "ok"
    assert result["model_type"] == "unknown"
    assert result["facs_key_count"] == 2
    assert result["unknown_facs_keys"] == ["notAKnownKey"]

    state = json.loads(await realm.on_message(message("avatar.get_state")))
    assert state["status"] == "ok"
    assert state["capabilities"]["facs_keys"] == ["headZ", "gazeX"]
    assert state["capabilities_age"] is not None
    assert state["interactions"] == []

    bad = json.loads(
        await realm.on_message(message("avatar.report_capabilities", {"capabilities": []}))
    )
    assert bad == {"status": "error", "detail": "capabilities must be an object"}

    with pytest.raises(RealmError):
        await realm.on_message(message("avatar.explode"))


# ---------------------------------------------------------------------------
# 交互分级
# ---------------------------------------------------------------------------


async def test_light_interaction_injects_once_without_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, _ctx, host, sink = await started(tmp_path, turn=object())
    clock = {"now": 3000.0}
    monkeypatch.setattr(realm_module, "_now", lambda: clock["now"])

    result = await interact(realm, tier="light", kind="tap", summary="用户点了你一下")
    assert result == {"status": "ok", "tier": "light", "nudge": [], "triggered": False}
    assert host.interrupts == []
    assert host.pushes == []
    assert len(sink.items) == 1
    item = sink.items[0]
    assert item.source == "avatar.interaction"
    assert item.text == "（刚才用户与你互动：用户点了你一下）"

    # 新交互是新的一批：注入内容只含新条目
    clock["now"] += 1
    realm._handle_interaction(
        {"interaction": {"tier": "light", "kind": "hover", "at": clock["now"]}}
    )
    assert len(sink.items) == 2
    assert "用户与模型交互（hover）" in sink.items[1].text
    assert "用户点了你一下" not in sink.items[1].text


async def test_heavy_interaction_interrupts_then_pushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, _ctx, host, sink = await started(tmp_path, turn=object())
    monkeypatch.setattr(realm_module, "_now", lambda: 4000.0)

    result = await interact(realm, tier="heavy", kind="stroke", summary="用户来回抚摸你")
    assert result == {"status": "ok", "tier": "heavy", "nudge": [], "triggered": True}
    assert host.interrupts == ["avatar_interaction"]
    assert len(host.pushes) == 1
    pushed = host.pushes[0]
    assert pushed["text"] == "用户与你互动：用户来回抚摸你"
    assert pushed["bucket"] == "major"
    assert pushed["origin"] == "avatar"
    assert sink.items == []


async def test_heavy_interaction_without_turn_does_not_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, _ctx, host, _sink = await started(tmp_path, turn=None)
    monkeypatch.setattr(realm_module, "_now", lambda: 5000.0)

    await interact(realm, tier="heavy", kind="long_press")
    assert host.interrupts == []
    assert host.pushes[0]["text"] == "用户与你互动：用户与模型交互（long_press）"


async def test_interaction_rejects_bad_payload(tmp_path: Path) -> None:
    realm, _ctx, _host, _sink = await started(tmp_path)
    for data in (
        {"interaction": "nope"},
        {"interaction": {"tier": "medium", "kind": "tap", "at": 1.0}},
        {"interaction": {"tier": "light", "kind": "pinch", "at": 1.0}},
        {"interaction": {"tier": "light", "kind": "tap"}},
    ):
        payload = json.loads(await realm.on_message(message("avatar.interaction", data)))
        assert payload["status"] == "error"
        assert "detail" in payload


async def test_interaction_ring_buffer_cap_and_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, _ctx, host, sink = await started(tmp_path)
    clock = {"now": 6000.0}
    monkeypatch.setattr(realm_module, "_now", lambda: clock["now"])

    for index in range(INTERACTION_BUFFER_MAX + 10):
        clock["now"] += 0.1
        await interact(realm, tier="light", kind="tap", summary=f"点{index}")
    assert len(realm._interactions) == INTERACTION_BUFFER_MAX
    assert realm._interactions[-1]["summary"] == "点59"
    assert realm._interactions[0]["summary"] == "点10"

    # 最新的轻交互只注入 TTL 内的条目
    sink.items.clear()
    clock["now"] += realm_module.INTERACTION_NOTE_TTL_SECONDS + 1
    await interact(realm, tier="light", kind="tap", summary="新点击")
    assert len(sink.items) == 1
    assert sink.items[0].text == "（刚才用户与你互动：新点击）"


def test_summarize_merges_duplicates() -> None:
    items = [
        {"summary": "用户点了你一下"},
        {"summary": "鼠标停在你身上"},
        {"summary": "用户点了你一下"},
        {"summary": "用户点了你一下"},
    ]
    assert _summarize(items) == "用户点了你一下（×3）；鼠标停在你身上"


# ---------------------------------------------------------------------------
# VFS / prompt
# ---------------------------------------------------------------------------


async def test_vfs_nodes_readable_readonly_and_out_of_search(tmp_path: Path) -> None:
    realm, _ctx, _host, _sink = await started(tmp_path)
    await report(realm)
    await interact(realm, tier="light", kind="tap", summary="点")

    mounts = realm.mounts()
    assert set(mounts) == {"/avatar", DOCS_PREFIX}
    mount = mounts["/avatar"]
    assert mount.readonly is True
    assert mount.node is None and mount.vfs is not None
    vfs = mount.vfs
    assert vfs is not None

    names = {node.name for node in await vfs.list("/")}
    assert names == {"capabilities.json", "interactions.json"}

    caps = json.loads(await vfs.read_text("/capabilities.json"))
    assert caps["model_type"] == "live2d"
    interactions = json.loads(await vfs.read_text("/interactions.json"))
    assert interactions["count"] == 1
    assert interactions["max"] == INTERACTION_BUFFER_MAX

    assert await vfs.find("*") == []
    assert sorted(await vfs.find("*", include_projected=True)) == [
        "/capabilities.json",
        "/interactions.json",
    ]

    docs = mounts[DOCS_PREFIX]
    assert docs.readonly is True
    assert docs.vfs is not None
    assert "只读投影" in await docs.vfs.read_text("/README.md")


async def test_prompt_fragment_mentions_tools_tokens_and_capability_state(tmp_path: Path) -> None:
    realm, _ctx, _host, _sink = await started(tmp_path)
    empty = realm.prompt_fragment()
    assert "listAvatarCapabilities" in empty
    assert "<{MotionName}>" in empty
    assert "<{EXPRESSION:Name}>" in empty
    assert "轻度" in empty and "重度" in empty
    assert "尚未收到前端的能力上报" in empty

    await report(realm)
    filled = realm.prompt_fragment()
    assert "当前模型：live2d" in filled
    assert "情绪 2 个" in filled
    assert "表情 1 个" in filled
    assert "动作组 2 个" in filled
    assert "可用 FACS 键 2 个" in filled
