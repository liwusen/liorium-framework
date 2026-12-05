"""页面附件的暂存区：上传 → chip → 发送后转成 ``Attachment`` 交给 ``deliver``。

存储布局：``<tmp>/attachments/<conversation>/<uuid>__<safe_name>``。``id`` 只用
uuid，文件名只用于展示与 mime 推断；不写 sidecar，TTL 用文件 mtime。

约束（计划 §4.5）：单会话最多 ``attachments_max_files`` 个、单文件
``attachments_max_bytes`` 字节、``attachments_ttl_seconds`` 秒未投递即清理。
文件名去掉路径分隔符与 ``..``，永远落在会话目录内。
"""

from __future__ import annotations

import mimetypes
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "StoredAttachment",
    "attachment_dir",
    "cleanup",
    "delete_stored",
    "list_stored",
    "read_stored",
    "store_upload",
]

_UNSAFE = re.compile(r'[<>:"|?*\x00-\x1f]+')
_COMPONENT = re.compile(r"[^A-Za-z0-9._@-]+")

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_AUDIO_SUFFIXES = {".wav", ".mp3", ".ogg", ".m4a", ".flac", ".opus", ".webm"}
_VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".avi", ".webm"}


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    """暂存区里的一条附件（``path`` 是磁盘文件本身）。"""

    id: str
    name: str
    kind: str
    mime: str
    size: int
    path: Path
    created_at: float

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "mime": self.mime,
            "size": self.size,
        }


def safe_component(raw: str) -> str:
    """把会话键变成安全的目录名（微信 jid 的 ``@`` 保留）。"""
    value = _COMPONENT.sub("_", str(raw or "")).strip("._")
    return value or "conversation"


def safe_filename(raw: str) -> str:
    """文件名清洗：去目录、去 ``..``、限长 120。"""
    name = str(raw or "").replace("\\", "/").split("/")[-1]
    name = name.replace("\x00", "").strip().strip(".")
    name = _UNSAFE.sub("_", name).strip(" .")
    if not name:
        name = "file"
    if len(name) > 120:
        stem, dot, suffix = name.rpartition(".")
        if dot and len(suffix) <= 12:
            name = f"{stem[: 120 - len(suffix) - 1]}.{suffix}"
        else:
            name = name[:120]
    return name


def kind_for(mime: str, name: str) -> str:
    """按 mime 优先、扩展名兜底判 kind（与 ``Attachment.kind`` 同名）。"""
    base = str(mime or "").split(";")[0].strip().lower()
    if base.startswith("image/"):
        return "image"
    if base.startswith("audio/"):
        return "audio"
    if base.startswith("video/"):
        return "video"
    suffix = Path(name).suffix.lower()
    if suffix in _IMAGE_SUFFIXES:
        return "image"
    if suffix in _AUDIO_SUFFIXES:
        return "audio"
    if suffix in _VIDEO_SUFFIXES:
        return "video"
    return "file"


def attachment_dir(frontend: Any) -> Path:
    """``<tmp>/attachments/<conversation>``；``LIORIUM_AVATAR_TMP`` 可覆盖 tmp 根。"""
    import os

    override = os.environ.get("LIORIUM_AVATAR_TMP", "").strip()
    base = Path(override).expanduser() if override else Path.home() / ".liorium" / "tmp"
    return base / "attachments" / safe_component(frontend.conversation)


def _parse(path: Path) -> StoredAttachment | None:
    name = path.name
    if "__" not in name or not path.is_file():
        return None
    raw_id, _, shown = name.partition("__")
    if not raw_id:
        return None
    mime, _ = mimetypes.guess_type(shown)
    try:
        stat = path.stat()
    except OSError:
        return None
    return StoredAttachment(
        id=raw_id,
        name=shown,
        kind=kind_for(mime or "", shown),
        mime=mime or "application/octet-stream",
        size=stat.st_size,
        path=path,
        created_at=stat.st_mtime,
    )


def list_stored(frontend: Any) -> list[StoredAttachment]:
    """会话暂存区的全部附件（按上传时间排序）。"""
    directory = attachment_dir(frontend)
    if not directory.is_dir():
        return []
    found: list[StoredAttachment] = []
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    for entry in entries:
        parsed = _parse(entry)
        if parsed is not None:
            found.append(parsed)
    found.sort(key=lambda item: item.created_at)
    return found


def read_stored(frontend: Any, attachment_id: str) -> StoredAttachment | None:
    """按 id 取一条（找不到返回 ``None``，调用方决定 404/跳过）。"""
    wanted = str(attachment_id or "").strip()
    if not wanted:
        return None
    directory = attachment_dir(frontend)
    if not directory.is_dir():
        return None
    try:
        entries = list(directory.iterdir())
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith(f"{wanted}__"):
            return _parse(entry)
    return None


def store_upload(frontend: Any, name: str, mime: str, data: bytes) -> StoredAttachment:
    """落盘一条上传；调用方负责数量/大小上限。"""
    directory = attachment_dir(frontend)
    directory.mkdir(parents=True, exist_ok=True)
    raw_id = uuid.uuid4().hex
    shown = safe_filename(name)
    path = directory / f"{raw_id}__{shown}"
    path.write_bytes(data)
    guessed, _ = mimetypes.guess_type(shown)
    return StoredAttachment(
        id=raw_id,
        name=shown,
        kind=kind_for(mime or guessed or "", shown),
        mime=(mime or guessed or "application/octet-stream"),
        size=len(data),
        path=path,
        created_at=time.time(),
    )


def delete_stored(item: StoredAttachment) -> None:
    try:
        item.path.unlink()
    except OSError:
        pass


def cleanup(frontend: Any, *, ttl_seconds: float, now: float | None = None) -> int:
    """删除超过 TTL 的暂存文件；返回删除数量。"""
    current = time.time() if now is None else now
    removed = 0
    for item in list_stored(frontend):
        if current - item.created_at <= ttl_seconds:
            continue
        delete_stored(item)
        removed += 1
    directory = attachment_dir(frontend)
    try:
        directory.rmdir()
    except OSError:
        pass
    return removed
