"""``/uploads`` 磁盘投影：跨重启读图，并接入 mm_bridge。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage
from liorium.agent.runtime.middleware.mm_bridge import MultimodalBridgeMiddleware
from liorium.agent.runtime.output_store import OutputStore
from liorium.agent.runtime.uploads import build_uploads_vfs
from liorium.core.errors import VfsError
from liorium.core.types import Audio, Image, Video
from liorium.vfs.fs import VirtualFileSystem

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)


def _mounted(tmp_path: Path) -> VirtualFileSystem:
    fs = VirtualFileSystem(owner_id="uploads-test")
    fs.mount_vfs(
        "/uploads",
        build_uploads_vfs(tmp_path / "uploads", owner_id="uploads-test"),
        readonly=True,
    )
    return fs


async def test_uploads_projection_reads_image_from_disk(tmp_path: Path) -> None:
    target = tmp_path / "uploads" / "m1" / "猫.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(TINY_PNG)

    fs = _mounted(tmp_path)
    content = await fs.read("/uploads/m1/猫.png")

    assert isinstance(content, Image)
    assert content.data == TINY_PNG
    assert content.mime == "image/png"


async def test_uploads_projection_survives_new_vfs(tmp_path: Path) -> None:
    """新建 VFS 等价于进程重启：磁盘上的图片仍能被投影读到。"""
    target = tmp_path / "uploads" / "m1" / "cat.jpg"
    target.parent.mkdir(parents=True)
    target.write_bytes(TINY_PNG)

    fs = _mounted(tmp_path)
    content = await fs.read("/uploads/m1/cat.jpg")

    assert isinstance(content, Image)
    assert content.mime == "image/jpeg"
    assert content.data == TINY_PNG


async def test_uploads_projection_reads_video_and_audio(tmp_path: Path) -> None:
    folder = tmp_path / "uploads" / "m1"
    folder.mkdir(parents=True)
    clip = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16
    voice = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16
    (folder / "clip.mp4").write_bytes(clip)
    (folder / "voice.wav").write_bytes(voice)

    fs = _mounted(tmp_path)
    video = await fs.read("/uploads/m1/clip.mp4")
    audio = await fs.read("/uploads/m1/voice.wav")

    assert isinstance(video, Video)
    assert video.mime == "video/mp4" and video.data == clip
    assert isinstance(audio, Audio)
    assert audio.mime == "audio/wav" and audio.data == voice


async def test_uploads_projection_ignores_non_images(tmp_path: Path) -> None:
    message_dir = tmp_path / "uploads" / "m1"
    message_dir.mkdir(parents=True)
    (message_dir / "note.txt").write_text("hi", encoding="utf-8")

    fs = _mounted(tmp_path)

    assert await fs.stat("/uploads/m1/note.txt") is None
    assert [node.name for node in await fs.list("/uploads/m1")] == []


async def test_uploads_projection_rejects_traversal_names(tmp_path: Path) -> None:
    (tmp_path / "uploads").mkdir()
    fs = _mounted(tmp_path)
    projection = build_uploads_vfs(tmp_path / "uploads")
    provider = projection.root.child_provider
    assert provider is not None

    assert provider(projection.root, "..") is None
    assert provider(projection.root, "../outside.png") is None
    assert provider(projection.root, "a/b") is None
    with pytest.raises(VfsError):
        await fs.stat("/..")


@pytest.mark.asyncio
async def test_mm_bridge_resolves_agent_upload_ref(tmp_path: Path) -> None:
    target = tmp_path / "uploads" / "m1" / "cat.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(TINY_PNG)
    fs = _mounted(tmp_path)

    message = HumanMessage(
        content=[
            {"type": "text", "text": "看图"},
            {"type": "image_ref", "uri": "agent://uploads/m1/cat.png"},
        ],
        id="u1",
    )
    seen: list[list] = []

    async def handler(request):
        seen.append(list(request.messages))
        return "ok"

    middleware = MultimodalBridgeMiddleware(OutputStore(), vfs=fs)
    assert await middleware.awrap_model_call(_request([message]), handler) == "ok"

    blocks = seen[0][0].content
    assert blocks[0] == {"type": "text", "text": "看图"}
    assert blocks[1]["type"] == "image_url"
    assert blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")


def _request(messages: list) -> object:
    from langchain.agents.middleware import ModelRequest

    return ModelRequest(model=object(), messages=list(messages))  # type: ignore[arg-type]
