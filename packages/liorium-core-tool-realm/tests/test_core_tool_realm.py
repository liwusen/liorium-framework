"""``CoreToolRealm``：工具子集 / prompt 段 / 生命周期 / 与 ``RealmContext`` 的接线。

这里只用 ``RealmContext`` 起 realm，**不 import ``liorium.agent``** —— 和 todo-realm 一样，
证明"加一个工具能力包"不需要背 Agent 运行时。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from liorium.core.errors import RealmError
from liorium.core_tool.tools import CORE_TOOL_NAMES
from liorium.core_tool_realm import CORE_REALM_ID, CoreToolRealm
from liorium.realm_base import JsonStateStore, RealmContext
from liorium.vfs import VirtualFileSystem


class StubArtifacts:
    """最小 ``ArtifactStore``：``ToolRuntime`` 只做协议检查，测试不关心内容。"""

    def __init__(self) -> None:
        self.items: dict[str, Any] = {}
        self._seq = 0

    def put(self, text: str, *, tool_name: str = "", metadata: Any = None) -> str:
        self._seq += 1
        artifact_id = f"a{self._seq}"
        self.items[artifact_id] = text
        return artifact_id

    def put_multimodal(self, payload: Any, *, tool_name: str = "") -> str:
        return self.put(str(payload), tool_name=tool_name)

    def put_media(
        self,
        kind: str,
        *,
        path: Any = None,
        data: bytes | None = None,
        mime: str = "",
        tool_name: str = "",
        meta: Any = None,
    ) -> str:
        del kind, path, data, mime, meta
        return self.put("", tool_name=tool_name)

    def get(self, artifact_id: str) -> Any:
        return self.items.get(artifact_id)

    def summary(self, artifact_id: str) -> str:
        return str(self.items.get(artifact_id, ""))[:60]

    def exists(self, artifact_id: str) -> bool:
        return artifact_id in self.items


async def started(
    tmp_path: Path,
    *,
    params: dict[str, Any] | None = None,
    toolsets: dict[str, Any] | None = None,
    artifacts: Any = "__default__",
    harness: Any = None,
    host: Any = None,
    media: Any = None,
    model_input_modalities: tuple[str, ...] = (),
    api_format: str | None = None,
) -> tuple[CoreToolRealm, RealmContext]:
    realm = CoreToolRealm(SimpleNamespace(params=dict(params or {})))
    ctx = RealmContext(
        realm_id=CORE_REALM_ID,
        vfs=VirtualFileSystem(owner_id="test"),
        state=JsonStateStore(tmp_path / "realm_state" / "core.json", realm_id=CORE_REALM_ID),
        config=dict(params or {}),
        inbox_dir=tmp_path,
        workspace_root=tmp_path,
        artifacts=StubArtifacts() if artifacts == "__default__" else artifacts,
        agent_spec=SimpleNamespace(toolsets=dict(toolsets or {}), media=media),
        model_input_modalities=model_input_modalities,
        api_format=api_format,
        harness=harness,
        host=host,
    )
    # 与 RealmManager.start() 一致：先 load 再 start
    ctx.state.load()
    await realm.start(ctx)
    return realm, ctx


def names(realm: CoreToolRealm) -> list[str]:
    return [tool.name for tool in realm.tools()]


def expected_names() -> list[str]:
    return list(CORE_TOOL_NAMES) + ["wait_for_job"]


# ---------------------------------------------------------------------------
# 工具面
# ---------------------------------------------------------------------------


async def test_default_is_the_six_core_tools(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    assert names(realm) == expected_names()
    assert realm.id == "core"
    assert realm.instance_scope == "agent"


async def test_params_tools_selects_subset(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path, params={"tools": ["read", "find"]})
    assert names(realm) == ["read", "find"]


async def test_job_toolset_adds_wait_and_jobs_mount(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path, params={"tools": ["job"]})
    assert names(realm) == ["job", "wait_for_job"]
    assert "/jobs" in realm.mounts()


async def test_params_tools_accepts_comma_string(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path, params={"tools": "read, write ,read"})
    assert names(realm) == ["read", "write"]


async def test_agent_spec_toolsets_default_is_the_subset(tmp_path: Path) -> None:
    """``AgentSpec.toolsets["default"]`` 仍然是工具子集的既有语义（Q1 方案 A）。"""
    realm, _ctx = await started(tmp_path, toolsets={"default": ("search", "execute")})
    assert names(realm) == ["search", "execute"]


async def test_params_win_over_toolsets(tmp_path: Path) -> None:
    realm, _ctx = await started(
        tmp_path, params={"tools": ["read"]}, toolsets={"default": ("read", "write")}
    )
    assert names(realm) == ["read"]


async def test_empty_subset_means_no_tools(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path, toolsets={"default": ()})
    assert realm.tools() == []
    assert realm.prompt_fragment() == ""


async def test_unknown_tool_name_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="未知的核心工具名"):
        await started(tmp_path, params={"tools": ["write", "nope"]})


async def test_tools_param_type_error(tmp_path: Path) -> None:
    with pytest.raises(RealmError, match="需要字符串或字符串序列"):
        await started(tmp_path, params={"tools": 42})


async def test_stop_removes_tools(tmp_path: Path) -> None:
    realm, ctx = await started(tmp_path)
    assert names(realm)
    await realm.stop(ctx)
    assert realm.tools() == []


async def test_tools_returns_a_copy(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    listing = realm.tools()
    listing.clear()
    assert len(realm.tools()) == len(expected_names())


# ---------------------------------------------------------------------------
# 接线：工作区根 / artifacts
# ---------------------------------------------------------------------------


async def test_read_uses_workspace_root(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("第一行\n第二行\n", encoding="utf-8")
    realm, _ctx = await started(tmp_path)
    read = next(tool for tool in realm.tools() if tool.name == "read")
    output = await read.ainvoke({"uri": "notes.txt"})
    assert "第一行" in str(output)


async def test_missing_artifacts_is_a_loud_error(tmp_path: Path) -> None:
    with pytest.raises(RealmError, match="artifacts 端口"):
        await started(tmp_path, artifacts=None)


async def test_artifacts_override_can_be_passed_to_constructor(tmp_path: Path) -> None:
    realm = CoreToolRealm(SimpleNamespace(params={}), artifacts=StubArtifacts())
    ctx = RealmContext(
        realm_id=CORE_REALM_ID,
        vfs=VirtualFileSystem(owner_id="test"),
        state=JsonStateStore(tmp_path / "realm_state" / "core.json", realm_id=CORE_REALM_ID),
        config={},
        inbox_dir=tmp_path,
        workspace_root=tmp_path,
        artifacts=None,
    )
    ctx.state.load()
    await realm.start(ctx)
    assert names(realm) == expected_names()


async def test_invalid_max_output_chars_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(RealmError, match="max_tool_output_chars"):
        await started(tmp_path, params={"max_tool_output_chars": -1})


# ---------------------------------------------------------------------------
# prompt 段
# ---------------------------------------------------------------------------


async def test_prompt_fragment_lists_present_tools(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path, params={"tools": ["read"]})
    fragment = realm.prompt_fragment()
    assert "read" in fragment
    assert "write" not in fragment
    assert "execute" not in fragment  # 没装就不吹
    assert "文件读写与搜索用" in fragment
    assert "artifacts://" in fragment


async def test_prompt_fragment_mentions_execute_when_present(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path, params={"tools": ["execute"]})
    fragment = realm.prompt_fragment()
    assert "execute" in fragment
    assert "toolMMOutput.put" in fragment
    assert "base64" in fragment
    assert "批量" in fragment
    assert "tool.list" in fragment
    assert "reset=True" in fragment
    assert "vfs.search" in fragment
    assert "modules.names()" in fragment
    assert "await modules.names()" in fragment


async def test_prompt_fragment_chains_search_and_read_to_artifacts(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    fragment = realm.prompt_fragment()
    assert 'search(pattern, path="artifacts://")' in fragment
    assert 'read("artifacts://<id>:N-M")' in fragment
    assert 'read("agent://")' in fragment
    assert "不要猜未挂载的 scheme" in fragment
    assert "agent://docs/core/" in fragment


async def test_prompt_fragment_before_start_uses_full_workflow(tmp_path: Path) -> None:
    realm = CoreToolRealm(SimpleNamespace(params={}))
    fragment = realm.prompt_fragment()
    for name in ("read", "write", "search", "execute", "job"):
        assert name in fragment
    assert "toolMMOutput.put" in fragment


async def test_prompt_and_read_description_follow_model_modalities(tmp_path: Path) -> None:
    media = SimpleNamespace(
        image=SimpleNamespace(enabled=True, native=None),
        video=SimpleNamespace(enabled=True, native=None),
        audio=SimpleNamespace(enabled=True, native=None),
    )
    realm, _ctx = await started(
        tmp_path,
        media=media,
        model_input_modalities=("text", "image/png", "video/mp4", "audio/wav"),
        api_format="openai_chat",
    )
    fragment = realm.prompt_fragment()
    assert "图片" in fragment and "视频" in fragment and "音频" in fragment
    assert "视频理解系统" in fragment
    assert "长视频" in fragment and "实时" in fragment
    assert "可能成本更高" in fragment
    read_tool = next(tool for tool in realm.tools() if tool.name == "read")
    assert "视频理解系统" in read_tool.description
    assert "音频" in read_tool.description

    image_only, _ = await started(
        tmp_path / "image_only",
        media=media,
        model_input_modalities=("text", "image/png"),
        api_format="openai_chat",
    )
    image_fragment = image_only.prompt_fragment()
    assert "图片" in image_fragment
    assert "视频理解系统" not in image_fragment
    read_image = next(tool for tool in image_only.tools() if tool.name == "read")
    assert "视频理解系统" not in read_image.description
    assert "当前模型支持原生输入 图片" in read_image.description


async def test_prompt_respects_disabled_video_config(tmp_path: Path) -> None:
    media = SimpleNamespace(
        image=SimpleNamespace(enabled=True, native=None),
        video=SimpleNamespace(enabled=False, native=None),
        audio=SimpleNamespace(enabled=True, native=None),
    )
    realm, _ctx = await started(
        tmp_path,
        media=media,
        model_input_modalities=("text", "image/png", "video/mp4", "audio/wav"),
        api_format="openai_chat",
    )
    fragment = realm.prompt_fragment()
    assert "视频理解系统" not in fragment
    read_tool = next(tool for tool in realm.tools() if tool.name == "read")
    assert "视频理解系统" not in read_tool.description


# ---------------------------------------------------------------------------
# docs 挂载 / 生命周期
# ---------------------------------------------------------------------------


async def test_mounts_core_docs(tmp_path: Path) -> None:
    realm, _ctx = await started(tmp_path)
    mounts = realm.mounts()
    assert "/docs/core" in mounts
    mount = mounts["/docs/core"]
    assert mount.readonly is True
    text = await mount.vfs.read_text("EXECUTE.md")
    assert "execute" in text
    bridge = await mount.vfs.read_text("BRIDGE.md")
    assert "liorium-bridge" in bridge
    jobs_doc = await mount.vfs.read_text("JOBS.md")
    assert "jobs://" in jobs_doc and "reminder" in jobs_doc
    await realm.stop(_ctx)


async def test_job_mount_and_auto_major_notification(tmp_path: Path) -> None:
    class Host:
        def __init__(self) -> None:
            self.pushes: list[tuple[str, dict[str, Any]]] = []
            self.emits: list[tuple[str, dict[str, Any]]] = []

        def push(self, text: str, **kwargs: Any) -> str:
            self.pushes.append((text, kwargs))
            return "id"

        def emit(self, name: str, data: Any) -> None:
            self.emits.append((name, dict(data)))

        def interrupt(self, reason: str = "realm") -> bool:
            return False

        def turn_info(self) -> None:
            return None

    host = Host()
    realm, _ctx = await started(tmp_path, host=host)
    try:
        assert "/jobs" in realm.mounts()
        tools = {tool.name: tool for tool in realm.tools()}
        output = await tools["job"].ainvoke({"command": "echo hi", "timeout": 10})
        job_id = output.splitlines()[0][len("[Job: ") : -1]
        await tools["wait_for_job"].ainvoke({"job_id": job_id, "timeout": 10})
        assert host.pushes
        text, kwargs = host.pushes[0]
        assert job_id in text
        assert kwargs["bucket"] == "major" and kwargs["auto"] is True
        assert any(name == "job.terminal" and data["job_id"] == job_id for name, data in host.emits)
    finally:
        await realm.stop(_ctx)


async def test_job_environment_reminder_does_not_use_auto(tmp_path: Path) -> None:
    class Host:
        def __init__(self) -> None:
            self.pushes: list[dict[str, Any]] = []

        def push(self, text: str, **kwargs: Any) -> str:
            self.pushes.append(kwargs)
            return "id"

        def emit(self, name: str, data: Any) -> None:
            pass

        def interrupt(self, reason: str = "realm") -> bool:
            return False

        def turn_info(self) -> None:
            return None

    host = Host()
    realm, _ctx = await started(tmp_path, host=host)
    try:
        tools = {tool.name: tool for tool in realm.tools()}
        output = await tools["job"].ainvoke(
            {"command": "echo hi", "timeout": 10, "reminder": "environment"}
        )
        job_id = output.splitlines()[0][len("[Job: ") : -1]
        await tools["wait_for_job"].ainvoke({"job_id": job_id, "timeout": 10})
        assert host.pushes[0]["bucket"] == "environment"
        assert "auto" not in host.pushes[0]
    finally:
        await realm.stop(_ctx)


async def test_harness_is_passed_to_runtime(tmp_path: Path) -> None:
    class Harness:
        def info(self):
            return {}

        def list_tools(self):
            return []

        async def invoke_tool(self, name, args):
            return None

        def emit(self, name, data):
            return None

        def log(self, level, message, **fields):
            return None

        async def usage(self):
            return {}

        def status(self):
            return {}

    harness = Harness()
    realm, ctx = await started(tmp_path, harness=harness)
    assert realm._runtime.harness is harness
    await realm.stop(ctx)


async def test_stop_closes_runtime(tmp_path: Path, monkeypatch) -> None:
    from liorium.core_tool.runtime import ToolRuntime

    closed = []
    original = ToolRuntime.aclose

    async def fake_aclose(self):
        closed.append(self)

    monkeypatch.setattr(ToolRuntime, "aclose", fake_aclose)
    realm, ctx = await started(tmp_path)
    runtime = realm._runtime
    await realm.stop(ctx)
    assert closed == [runtime]
    monkeypatch.setattr(ToolRuntime, "aclose", original)
