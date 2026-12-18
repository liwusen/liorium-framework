"""``ConversationHandle.deliver``：附件落盘与图片引用。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from liorium.frontend.handle import ConversationHandle
from liorium.frontend.types import Attachment, Inbound
from liorium.vfs.fs import VirtualFileSystem

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\xdac\xf8\xcf\xc0\x00\x00\x03\x01"
    b"\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeAgent:
    def __init__(self, inbox: Path) -> None:
        self.spec = SimpleNamespace(inbox_dir=inbox)
        self.vfs = VirtualFileSystem(owner_id="handle-test")
        self.pushed: list[dict[str, Any]] = []

    def push(
        self,
        text: str,
        *,
        id: str,
        origin: str,
        images: tuple[str, ...] = (),
        videos: tuple[str, ...] = (),
        audios: tuple[str, ...] = (),
    ) -> None:
        self.pushed.append(
            {
                "text": text,
                "id": id,
                "origin": origin,
                "images": tuple(images),
                "videos": tuple(videos),
                "audios": tuple(audios),
            }
        )


async def test_deliver_persists_image_and_passes_vfs_ref(tmp_path: Path) -> None:
    agent = _FakeAgent(tmp_path)
    handle = ConversationHandle(agent, "conv", frontend_id="test")
    inbound = Inbound(
        conversation="conv",
        message_id="m1",
        sender="web",
        text="看看这张图",
        attachments=(
            Attachment(kind="image", name="猫.png", mime="image/png", data=TINY_PNG),
        ),
    )

    assert await handle.deliver(inbound) == "m1"

    path = tmp_path / "uploads" / "m1" / "猫.png"
    assert path.read_bytes() == TINY_PNG
    assert agent.pushed == [
        {
            "text": "看看这张图\n\n[附件] agent://uploads/m1/猫.png",
            "id": "m1",
            "origin": "frontend:test",
            "images": ("agent://uploads/m1/猫.png",),
            "videos": (),
            "audios": (),
        }
    ]


async def test_deliver_keeps_non_image_on_disk_without_image_ref(
    tmp_path: Path,
) -> None:
    agent = _FakeAgent(tmp_path)
    handle = ConversationHandle(agent, "conv")
    inbound = Inbound(
        conversation="conv",
        message_id="m2",
        sender="web",
        text="看文件",
        attachments=(
            Attachment(kind="file", name="note.txt", mime="text/plain", data=b"hi"),
        ),
    )

    await handle.deliver(inbound)

    path = tmp_path / "uploads" / "m2" / "note.txt"
    assert path.read_bytes() == b"hi"
    pushed = agent.pushed[0]
    assert pushed["images"] == ()
    assert str(path) in pushed["text"]
    assert "agent://" not in pushed["text"]


async def test_deliver_without_attachments_passes_empty_images(tmp_path: Path) -> None:
    agent = _FakeAgent(tmp_path)
    handle = ConversationHandle(agent, "conv")

    await handle.deliver(
        Inbound(conversation="conv", message_id="m3", sender="web", text="hi")
    )

    assert agent.pushed[0]["images"] == ()
    assert agent.pushed[0]["videos"] == ()
    assert agent.pushed[0]["audios"] == ()
    assert agent.pushed[0]["text"] == "hi"


async def test_deliver_passes_audio_ref_and_marks_upload(tmp_path: Path) -> None:
    agent = _FakeAgent(tmp_path)
    handle = ConversationHandle(agent, "conv", frontend_id="test")
    inbound = Inbound(
        conversation="conv",
        message_id="m4",
        sender="web",
        text="听听这段",
        attachments=(
            Attachment(kind="audio", name="voice.ogg", mime="audio/ogg", data=b"ogg-bytes"),
        ),
    )

    assert await handle.deliver(inbound) == "m4"

    path = tmp_path / "uploads" / "m4" / "voice.ogg"
    assert path.read_bytes() == b"ogg-bytes"
    pushed = agent.pushed[0]
    assert pushed["images"] == ()
    assert pushed["videos"] == ()
    assert pushed["audios"] == ("agent://uploads/m4/voice.ogg",)
    assert pushed["text"] == "听听这段\n\n[附件] agent://uploads/m4/voice.ogg"


async def test_deliver_classifies_video_and_audio_file_by_mime(tmp_path: Path) -> None:
    agent = _FakeAgent(tmp_path)
    handle = ConversationHandle(agent, "conv")
    inbound = Inbound(
        conversation="conv",
        message_id="m5",
        sender="web",
        text="两个附件",
        attachments=(
            Attachment(kind="file", name="song.mp3", mime="audio/mpeg", data=b"mp3"),
            Attachment(kind="file", name="clip.mp4", mime="video/mp4", data=b"mp4"),
        ),
    )

    await handle.deliver(inbound)

    pushed = agent.pushed[0]
    assert pushed["audios"] == ("agent://uploads/m5/song.mp3",)
    assert pushed["videos"] == ("agent://uploads/m5/clip.mp4",)
    assert pushed["images"] == ()


async def test_deliver_keeps_non_media_file_as_disk_path(tmp_path: Path) -> None:
    agent = _FakeAgent(tmp_path)
    handle = ConversationHandle(agent, "conv")
    inbound = Inbound(
        conversation="conv",
        message_id="m6",
        sender="web",
        text="看文件",
        attachments=(
            Attachment(kind="file", name="note.txt", mime="text/plain", data=b"hi"),
        ),
    )

    await handle.deliver(inbound)

    pushed = agent.pushed[0]
    assert pushed["audios"] == () and pushed["videos"] == () and pushed["images"] == ()
    assert "agent://" not in pushed["text"]
