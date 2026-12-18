"""桥：Python 预置对象、Shell CLI、token / 路径边界、清理。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence
from http.client import HTTPConnection
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from liorium.core.ports import ToolDescriptor
from liorium.core.types import Text
from liorium.core_tool.bridge.errors import BridgeError
from liorium.core_tool.bridge.service import BridgeService
from liorium.core_tool.execute import make_execute_tool
from liorium.core_tool.runtime import ToolRuntime
from liorium.vfs import VirtualFileSystem

IS_WINDOWS = sys.platform == "win32"


class _Store:
    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.media: dict[str, list[dict[str, Any]]] = {}
        self.counter = 0

    def put(self, text: str, *, tool_name: str = "", metadata=None) -> str:
        self.counter += 1
        artifact_id = f"a{self.counter}"
        self.items[artifact_id] = text
        return artifact_id

    def put_multimodal(self, payload, *, tool_name: str = "") -> str:
        return self.put(str(payload.get("text", "")), tool_name=tool_name)

    def put_media(
        self,
        kind: str,
        *,
        path=None,
        data: bytes | None = None,
        mime: str = "",
        tool_name: str = "",
        meta=None,
    ) -> str:
        self.counter += 1
        artifact_id = f"a{self.counter}"
        size = 0
        if path is not None:
            size = Path(str(path)).stat().st_size
        elif data is not None:
            size = len(data)
        self.items[artifact_id] = ""
        self.media[artifact_id] = [
            {"kind": kind, "mime": mime, "bytes": size}
        ]
        return artifact_id

    def get(self, artifact_id: str) -> str | None:
        return self.items.get(artifact_id)

    def list_ids(self) -> list[str]:
        return list(self.items)

    def summary(self, artifact_id: str) -> str:
        return self.items.get(artifact_id, "")[:20]

    def exists(self, artifact_id: str) -> bool:
        return artifact_id in self.items


class _Harness:
    def __init__(self) -> None:
        self.events: list[tuple[str, Mapping[str, Any]]] = []
        self.logs: list[tuple[str, str, Mapping[str, Any]]] = []

    def info(self) -> Mapping[str, Any]:
        return {"agent_id": "bridge-test", "turn_id": None, "bridge_version": 1}

    def list_tools(self) -> Sequence[ToolDescriptor]:
        return [
            ToolDescriptor(
                name="echo",
                description="echo args",
                schema={"type": "object", "properties": {}},
            )
        ]

    async def invoke_tool(self, name: str, args_: Mapping[str, Any]) -> Any:
        if name == "echo":
            return {"called": name, "args": dict(args_)}
        raise RuntimeError("unknown")

    def emit(self, name: str, data: Mapping[str, Any]) -> None:
        self.events.append((name, dict(data)))

    def log(self, level: str, message: str, **fields: Any) -> None:
        self.logs.append((level, message, dict(fields)))

    async def usage(self) -> Mapping[str, Any]:
        return {"totals": {"input_tokens": 1, "output_tokens": 2}}

    def status(self) -> Mapping[str, Any]:
        return {"running": False, "agent_id": "bridge-test"}


@pytest.fixture
async def bridge_runtime(workspace: Path, vfs: VirtualFileSystem) -> ToolRuntime:
    await vfs.write("/notes/a.md", Text("alpha"))
    runtime = ToolRuntime(
        vfs=vfs,
        workspace_root=workspace,
        artifacts=_Store(),
        harness=_Harness(),
    )
    yield runtime
    await runtime.aclose()


async def test_bridge_python_api(bridge_runtime: ToolRuntime) -> None:
    tool = make_execute_tool(bridge_runtime)
    code = """
tools = await tool.list()
print(len(tools), tools[0]["name"])
print((await tool.call("echo", {"x": 1}))["args"]["x"])
print((await vfs.read_text("agent://notes/a.md"))["text"])
await vfs.write_text("agent://notes/b.txt", "bee")
print((await vfs.read_text("agent://notes/b.txt"))["text"])
print(await vfs.exists("agent://notes/b.txt"))
await vfs.edit_text("agent://notes/b.txt", "bee", "boo")
print((await vfs.read_text("agent://notes/b.txt"))["text"])
await vfs.mkdir("agent://tmp")
print(any(item["name"] == "tmp" for item in await vfs.list("agent://")))
print([item["name"] for item in await vfs.find("*.md", "agent://notes")])
print(any(item["path"].endswith("/notes") for item in await vfs.tree("agent://", 1)))
print((await vfs.stat("agent://notes/a.md"))["kind"])
await vfs.write_bytes("agent://notes/b.bin", b"\\x00\\x01")
print(len(await vfs.read_bytes("agent://notes/b.bin")))
aid = (await artifacts.put("saved"))["id"]
print((await artifacts.get(aid))["content"])
print(await artifacts.exists(aid))
print((await artifacts.summary(aid))["exists"])
print((await harness.info())["agent_id"])
await harness.log("info", "hello", step=1)
await harness.emit("test.event", {"v": 1})
print("totals" in (await harness.usage()))
print((await harness.status())["agent_id"])
"""
    output = await tool.ainvoke(
        {"command": code, "language": "python", "persistent": False}
    )
    assert "命令执行失败" not in output, output
    for expected in [
        "1 echo",
        "1",
        "alpha",
        "bee",
        "True",
        "boo",
        "True",
        "['a.md']",
        "True",
        "text",
        "2",
        "True",
        "saved",
        "True",
        "True",
        "bridge-test",
        "True",
        "bridge-test",
    ]:
        assert expected in output, (expected, output)
    assert bridge_runtime.harness is not None
    assert bridge_runtime.harness.events == [("test.event", {"v": 1})]
    assert bridge_runtime.harness.logs[0][0:2] == ("info", "hello")


async def test_bridge_recursion_is_forbidden(bridge_runtime: ToolRuntime) -> None:
    tool = make_execute_tool(bridge_runtime)
    output = await tool.ainvoke(
        {
            "command": "await tool.call('execute', {'command': 'echo x'})",
            "language": "python",
            "persistent": False,
        }
    )
    assert "recursion_forbidden" in output


async def test_bridge_job_recursion_is_forbidden(bridge_runtime: ToolRuntime) -> None:
    tool = make_execute_tool(bridge_runtime)
    output = await tool.ainvoke(
        {
            "command": "await tool.call('job', {'command': 'echo x'})",
            "language": "python",
            "persistent": False,
        }
    )
    assert "recursion_forbidden" in output


async def test_bridge_rejects_non_vfs_paths(bridge_runtime: ToolRuntime) -> None:
    tool = make_execute_tool(bridge_runtime)
    output = await tool.ainvoke(
        {
            "command": "print((await vfs.read_text('file:///etc/passwd'))['text'])",
            "language": "python",
            "persistent": False,
        }
    )
    assert "VFS 路径必须带 scheme://" in output


async def test_bridge_shell_cli(bridge_runtime: ToolRuntime) -> None:
    tool = make_execute_tool(bridge_runtime)
    output = await tool.ainvoke(
        {"command": "liorium-bridge vfs read-text agent://notes/a.md"}
    )
    assert "alpha" in output
    listing = await tool.ainvoke({"command": "liorium-bridge tool list"})
    assert "echo" in listing
    info = await tool.ainvoke({"command": "liorium-bridge harness info"})
    assert "bridge-test" in info
    await tool.ainvoke({"command": "liorium-bridge vfs write-text agent://notes/tmp/x hi"})
    removed = await tool.ainvoke(
        {"command": "liorium-bridge vfs remove agent://notes/tmp --recursive"}
    )
    assert '"removed": true' in removed
    assert "命令执行失败" not in output


async def test_bridge_token_is_required(bridge_runtime: ToolRuntime) -> None:
    bridge = await bridge_runtime.start_bridge()
    body = json.dumps({"method": "harness.info", "params": {}}).encode()
    request = Request(
        bridge.url,
        data=body,
        headers={
            "Authorization": "Bearer wrong",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    opener = build_opener(ProxyHandler({}))
    with pytest.raises(HTTPError) as caught:
        await asyncio.to_thread(lambda: opener.open(request, timeout=10).read())
    assert caught.value.code == 401


async def test_bridge_rejects_oversize_body(bridge_runtime: ToolRuntime) -> None:
    bridge = await bridge_runtime.start_bridge()
    parts = urlsplit(bridge.url)
    connection = HTTPConnection(parts.hostname or "127.0.0.1", parts.port or 80, timeout=10)
    connection.putrequest("POST", parts.path)
    connection.putheader("Authorization", f"Bearer {bridge.token}")
    connection.putheader("Content-Length", str(16 * 1024 * 1024 + 1))
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == 413
    connection.close()


async def test_bridge_put_media_validates_and_cleans_only_staging(
    bridge_runtime: ToolRuntime, tmp_path: Path
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    service = BridgeService(bridge_runtime, staging_dir=staging)
    mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16

    clip = staging / "clip.mp4"
    clip.write_bytes(mp4)
    result = await service.dispatch(
        "artifacts.put_media",
        {"path": str(clip), "mime": "video/mp4", "cleanup": True},
    )
    assert result["kind"] == "video"
    assert result["mime"] == "video/mp4"
    assert result["bytes"] == len(mp4)
    assert not clip.exists()

    outside = tmp_path / "outside.mp4"
    outside.write_bytes(mp4)
    with pytest.raises(BridgeError, match="STAGING"):
        await service.dispatch(
            "artifacts.put_media",
            {"path": str(outside), "mime": "video/mp4", "cleanup": True},
        )
    assert outside.exists()

    wav = staging / "voice.wav"
    wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16)
    with pytest.raises(BridgeError, match="mime"):
        await service.dispatch(
            "artifacts.put_media",
            {"path": str(wav), "mime": "", "cleanup": True},
        )
    assert not wav.exists()

    fake = staging / "fake.mp4"
    fake.write_bytes(b"not-a-container")
    with pytest.raises(BridgeError, match="签名"):
        await service.dispatch(
            "artifacts.put_media",
            {"path": str(fake), "mime": "video/mp4", "cleanup": True},
        )
    assert not fake.exists()


async def test_bridge_env_overlay_exposes_staging(bridge_runtime: ToolRuntime) -> None:
    bridge = await bridge_runtime.start_bridge()
    env = bridge.env_overlay({})
    assert env["LIORIUM_BRIDGE_STAGING"]
    assert Path(env["LIORIUM_BRIDGE_STAGING"]).is_dir()


async def test_bridge_closes_port(bridge_runtime: ToolRuntime) -> None:
    bridge = await bridge_runtime.start_bridge()
    url = bridge.url
    assert url.startswith("http://127.0.0.1:")
    launcher = bridge._launcher_dir
    assert launcher is not None and launcher.is_dir()
    await bridge_runtime.aclose()
    assert not launcher.exists()

    request = Request(
        url,
        data=b'{"method":"harness.info","params":{}}',
        headers={"Authorization": f"Bearer {bridge.token}"},
        method="POST",
    )
    opener = build_opener(ProxyHandler({}))
    with pytest.raises(Exception):
        await asyncio.to_thread(lambda: opener.open(request, timeout=2).read())


async def test_bridge_vfs_search_artifacts_list_and_scheme_guard(
    workspace: Path, vfs: VirtualFileSystem
) -> None:
    from liorium.vfs.node import VfsNode

    store = _Store()
    await vfs.write("/notes/a.md", Text("needle in notes\n"))
    text = "first\nneedle in output\n"
    artifact_id = store.put(text, tool_name="read")
    projection = VirtualFileSystem(owner_id="artifacts")
    projection.root.should_be_included_in_search = False
    projection.root.add_child(
        VfsNode(
            name=artifact_id,
            provider=lambda _n, i=artifact_id: Text(store.items[i]),
            meta={"kind": "text", "size": len(text)},
        )
    )
    vfs.mount_vfs("/artifacts", projection, readonly=True)
    runtime = ToolRuntime(
        vfs=vfs,
        workspace_root=workspace,
        artifacts=store,
        harness=_Harness(),
    )
    tool = make_execute_tool(runtime)
    code = """
hits = (await vfs.search("needle", "artifacts://"))["hits"]
print(len(hits), hits[0]["display"], hits[0]["line"], hits[0]["text"])
print([item["id"] for item in await artifacts.list()])
print((await vfs.list("artifacts://"))[0]["kind"], (await vfs.list("artifacts://"))[0]["size"])
print(await modules.names())
try:
    await vfs.write_text("memroy://x.md", "x")
except BridgeError as exc:
    print(exc.code, "未知 VFS scheme" in exc.message)
"""
    try:
        output = await tool.ainvoke(
            {"command": code, "language": "python", "persistent": False}
        )
        assert "命令执行失败" not in output, output
        assert f"1 artifacts://{artifact_id} 2 needle in output" in output
        assert artifact_id in output
        assert f"text {len(text)}" in output
        assert "[]" in output  # 未注册能力包模块
        assert "vfs_error True" in output
        assert not vfs.exists("/memroy/x.md")
    finally:
        await runtime.aclose()
