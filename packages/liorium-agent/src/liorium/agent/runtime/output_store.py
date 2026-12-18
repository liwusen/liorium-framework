"""工具输出完整内容存储（``artifact://<id>``）。

媒体字节与元数据分离：

- ``root=None`` 时纯内存，媒体 bytes 留在 ``Artifact.media``；
- 给定 ``root`` 时媒体写入 ``<root>/media/<artifact_id>.<ext>``，``artifact.json``
  只记录 ``kind`` / ``mime`` / ``bytes`` / ``file``（不写 base64），读取时按需读盘；
- id 形如 ``{短名}_{递增计数}``（``shell_1`` / ``py_2`` / ``tool_3``）；
- ``summary()`` 给模型看：60000 字符 / 300 行上限 + 逐字 footer；媒体按类型摘要；
- 旧 ``artifact.json`` 的 ``images`` 字段读回时迁移成 ``media`` 的 image 项，新写入
  只写 ``media``。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from liorium.core.media import (
    MediaKind,
    extension_for_mime,
    media_kind_for_mime,
    normalize_mime,
)

#: 摘要的字符上限（``vfs-output-mw.md`` §4.4 冻结常量）。
DEFAULT_MAX_SUMMARY = 60000
#: 摘要的行数上限（同上）。
DEFAULT_MAX_LINES = 300

#: 截断 footer（逐字冻结；半角逗号与句点，不要「修正」成中文标点）。
TRUNCATION_FOOTER = "[内容过长,已经截断.请使用行数选择器读取完整输出: artifact://{output_id}]"

#: 旧格式图片未声明 MIME 时的回退值。
DEFAULT_IMAGE_MIME = "image/png"

_MEDIA_LABELS: dict[str, str] = {
    "image": "图片",
    "video": "视频",
    "audio": "音频",
}

#: 已知工具的短名（``vfs-output-mw.md`` §4.2）。
_KNOWN_SHORT_NAMES = {
    "sys_exec": "shell",
    "python_exec": "py",
    "read_text_file": "read",
    "write_text_file": "write",
    "list_directory": "ls",
    "memory_search": "mem",
    "request_human_approval": "hil",
    "show_nimble_window": "nimble",
}

_TOOL_NAME_SUFFIXES = ("Tool", "_tool", "Func")

_COPY_CHUNK = 1024 * 1024


def _short_tool_name(tool_name: str) -> str:
    """把工具名投影成 artifact id 用的短名。

    ``strip()`` 后为空 → ``tool``；去掉 ``Tool`` / ``_tool`` / ``Func`` 后缀；
    查表；否则取小写前 12 个字符。
    """
    name = str(tool_name or "").strip() or "tool"
    for suffix in _TOOL_NAME_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
            break
    name = name.strip() or "tool"
    short = _KNOWN_SHORT_NAMES.get(name.lower())
    if short is not None:
        return short
    return name.lower()[:12] or "tool"


def _decode_data_url(url: str) -> tuple[bytes, str] | None:
    """解出 ``data:<mime>;base64,<payload>``；不是这种形态返回 ``None``。"""
    if not url.startswith("data:"):
        return None
    header, separator, payload = url.partition(",")
    if not separator or ";base64" not in header:
        return None
    mime = header[len("data:") :].replace(";base64", "").strip() or DEFAULT_IMAGE_MIME
    try:
        return base64.b64decode(payload), normalize_mime(mime)
    except (ValueError, TypeError):
        return None


def _decode_data_url_image(image: Any) -> dict[str, Any] | None:
    if isinstance(image, Mapping):
        if isinstance(image.get("kind"), str):
            return None
        mime = str(image.get("mime") or "")
        data = image.get("data")
        if isinstance(data, (bytes, bytearray, memoryview)):
            return {
                "kind": "image",
                "data": bytes(data),
                "mime": normalize_mime(mime) or DEFAULT_IMAGE_MIME,
            }
        url = image.get("url")
        if isinstance(url, str):
            decoded = _decode_data_url(url)
            if decoded is not None:
                raw, url_mime = decoded
                return {
                    "kind": "image",
                    "data": raw,
                    "mime": normalize_mime(mime) or url_mime,
                }
        return None
    if isinstance(image, str):
        decoded = _decode_data_url(image)
        if decoded is not None:
            raw, url_mime = decoded
            return {"kind": "image", "data": raw, "mime": url_mime}
    return None


def _normalize_media_entry(item: Any, default_kind: MediaKind | None = None) -> dict[str, Any] | None:
    """把一条媒体输入规范成 ``{"kind", "mime", "data"}``（用于 put_multimodal）。"""
    if not isinstance(item, Mapping):
        return None
    kind_raw = str(item.get("kind") or default_kind or "").strip().lower()
    kind = media_kind_for_mime(item.get("mime")) or (
        kind_raw if kind_raw in _MEDIA_LABELS else None
    )
    if kind is None:
        kind = default_kind
    if kind is None:
        return None
    data = item.get("data")
    mime = normalize_mime(str(item.get("mime") or ""))
    if isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data)
    elif isinstance(item.get("url"), str):
        decoded = _decode_data_url(str(item["url"]))
        if decoded is None:
            return None
        raw, url_mime = decoded
        mime = mime or url_mime
    else:
        return None
    if not mime:
        mime = "image/png" if kind == "image" else ""
    if not mime or media_kind_for_mime(mime) != kind:
        return None
    return {"kind": kind, "mime": mime, "data": raw}


@dataclass
class Artifact:
    """一份完整的工具输出。"""

    output_id: str
    content: str = ""
    tool_name: str = ""
    content_type: str = "text"
    """``"text"`` / ``"image"`` / ``"multimodal"``，决定 ``summary()`` 分支。"""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    media: list[dict[str, Any]] = field(default_factory=list)
    """媒体条目：``kind`` / ``mime`` / ``bytes``，内存模式带 ``data``，磁盘模式带 ``file``。"""

    @property
    def media_count(self) -> int:
        return len(self.media)

    @property
    def size(self) -> int:
        """粗估字节数（文本长度 + 全部媒体字节）。"""
        media_bytes = 0
        for item in self.media:
            if isinstance(item.get("bytes"), int):
                media_bytes += max(0, int(item["bytes"]))
            elif isinstance(item.get("data"), (bytes, bytearray, memoryview)):
                media_bytes += len(item["data"])
        return len(self.content) + media_bytes

    @property
    def lines(self) -> int:
        return self.content.count("\n") + (1 if self.content else 0)

    def summary(
        self,
        max_chars: int = DEFAULT_MAX_SUMMARY,
        max_lines: int = DEFAULT_MAX_LINES,
    ) -> str:
        """给模型看的截断预览（``vfs-output-mw.md`` §4.4 逐字模板）。"""
        if self.media:
            labels: list[str] = []
            for item in self.media:
                kind = str(item.get("kind") or "image")
                label = _MEDIA_LABELS.get(kind, "媒体")
                if label not in labels:
                    labels.append(label)
            return f"[{'/'.join(labels)}: artifact://{self.output_id}]"
        if self.content_type in ("image", "video", "audio"):
            label = _MEDIA_LABELS.get(self.content_type, "媒体")
            return f"[{label}: artifact://{self.output_id}]"
        if self.content_type == "multimodal":
            return self.content or "(空输出)"
        if not self.content:
            return "(空输出)"
        lines = self.content.split("\n")
        if len(lines) <= max_lines and len(self.content) <= max_chars:
            return self.content
        preview = "\n".join(lines[:max_lines])
        if len(preview) > max_chars:
            preview = preview[:max_chars] + "…"
        footer = TRUNCATION_FOOTER.format(output_id=self.output_id)
        return preview + "\n" + footer

    def get(self, offset: int = 0, limit: int | None = None) -> str:
        """按行取全文（``offset`` 0 起；媒体不在这里还原成 data URL）。"""
        if not self.content:
            return ""
        lines = self.content.split("\n")
        if limit is None:
            return "\n".join(lines[offset:])
        return "\n".join(lines[offset : offset + limit])

    def to_dict(self) -> dict[str, Any]:
        """持久化形态：只写 ``media`` 元数据（磁盘模式不含 base64）。"""
        media: list[dict[str, Any]] = []
        for item in self.media:
            entry: dict[str, Any] = {
                "kind": str(item.get("kind") or "image"),
                "mime": str(item.get("mime") or DEFAULT_IMAGE_MIME),
                "bytes": int(item.get("bytes") or 0),
            }
            if isinstance(item.get("file"), str) and item["file"]:
                entry["file"] = item["file"]
            elif isinstance(item.get("data"), (bytes, bytearray, memoryview)):
                entry["data_base64"] = base64.b64encode(bytes(item["data"])).decode("ascii")
            media.append(entry)
        return {
            "output_id": self.output_id,
            "content": self.content,
            "tool_name": self.tool_name,
            "content_type": self.content_type,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "media": media,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> Artifact:
        """从持久化形态重建；兼容旧 ``images`` 的 base64 形态。"""
        media: list[dict[str, Any]] = []
        raw_media = payload.get("media")
        if isinstance(raw_media, list):
            for item in raw_media:
                if not isinstance(item, Mapping):
                    continue
                mime = normalize_mime(str(item.get("mime") or ""))
                kind_raw = str(item.get("kind") or "").strip().lower()
                kind = kind_raw if kind_raw in _MEDIA_LABELS else media_kind_for_mime(mime)
                if kind is None:
                    kind = "image"
                file_name = item.get("file")
                encoded = item.get("data_base64")
                entry: dict[str, Any] = {
                    "kind": kind,
                    "mime": mime or (DEFAULT_IMAGE_MIME if kind == "image" else ""),
                }
                if isinstance(file_name, str) and file_name:
                    entry["file"] = file_name
                    try:
                        entry["bytes"] = int(item.get("bytes") or 0)
                    except (TypeError, ValueError):
                        entry["bytes"] = 0
                elif isinstance(encoded, str) and encoded:
                    try:
                        raw = base64.b64decode(encoded)
                    except (ValueError, TypeError):
                        continue
                    if not raw:
                        continue
                    entry["data"] = raw
                    entry["bytes"] = len(raw)
                else:
                    continue
                media.append(entry)
        else:
            # 旧 artifact.json：``images: [{"mime": ..., "base64": ...}]``
            for item in list(payload.get("images") or []):
                if not isinstance(item, Mapping):
                    continue
                encoded = item.get("base64")
                if not isinstance(encoded, str) or not encoded:
                    continue
                try:
                    raw = base64.b64decode(encoded)
                except (ValueError, TypeError):
                    continue
                if not raw:
                    continue
                media.append(
                    {
                        "kind": "image",
                        "data": raw,
                        "mime": normalize_mime(str(item.get("mime") or DEFAULT_IMAGE_MIME))
                        or DEFAULT_IMAGE_MIME,
                        "bytes": len(raw),
                    }
                )
        return cls(
            output_id=str(payload.get("output_id") or ""),
            content=str(payload.get("content") or ""),
            tool_name=str(payload.get("tool_name") or ""),
            content_type=str(payload.get("content_type") or "text"),
            metadata=dict(payload.get("metadata") or {}),
            created_at=float(payload.get("created_at") or time.time()),
            media=media,
        )


class OutputStore:
    """工具输出存储：实现 ``liorium.core.ports.ArtifactStore`` 协议。

    ``root=None``（默认）时纯内存；给定目录时把元数据写进 ``<root>/artifact.json``，
    媒体字节外置到 ``<root>/media/<id>.<ext>``。写入采用临时文件 + ``os.replace``。
    """

    def __init__(
        self,
        root: Path | None = None,
        *,
        max_chars: int = DEFAULT_MAX_SUMMARY,
        max_lines: int = DEFAULT_MAX_LINES,
    ) -> None:
        self._root = Path(root) if root is not None else None
        self._max_chars = int(max_chars)
        self._max_lines = int(max_lines)
        self._artifacts: dict[str, Artifact] = {}
        self._counter = 0
        self._lock = threading.RLock()
        self._load()

    # ── 只读视图 ──────────────────────────────────────────────────────────

    @property
    def root(self) -> Path | None:
        return self._root

    @property
    def storage_path(self) -> Path | None:
        """持久化文件路径；纯内存模式返回 ``None``。"""
        if self._root is None:
            return None
        return self._root / "artifact.json"

    @property
    def media_dir(self) -> Path | None:
        return self._root / "media" if self._root is not None else None

    @property
    def max_chars(self) -> int:
        return self._max_chars

    @property
    def max_lines(self) -> int:
        return self._max_lines

    def get(self, artifact_id: str) -> Artifact | None:
        """按 id 取回完整记录；不存在返回 ``None``。"""
        return self._artifacts.get(artifact_id)

    def exists(self, artifact_id: str) -> bool:
        return artifact_id in self._artifacts

    def summary(self, artifact_id: str) -> str:
        """给模型的截断摘要；未知 id 返回冻结文本 ``[找不到 artifact: ...]``。"""
        with self._lock:
            artifact = self._artifacts.get(artifact_id)
        if artifact is None:
            return f"[找不到 artifact: {artifact_id}]"
        return artifact.summary(self._max_chars, self._max_lines)

    def peek(self, artifact_id: str) -> dict[str, Any] | None:
        """只含元信息（不含正文）的视图。"""
        with self._lock:
            artifact = self._artifacts.get(artifact_id)
        if artifact is None:
            return None
        return {
            "output_id": artifact.output_id,
            "tool_name": artifact.tool_name,
            "size": artifact.size,
            "lines": artifact.lines,
            "created_at": artifact.created_at,
        }

    def list_ids(self) -> list[str]:
        """全部 id，按 ``created_at`` 升序（最新的在最后）。"""
        with self._lock:
            return sorted(self._artifacts, key=lambda key: self._artifacts[key].created_at)

    def read_media_bytes(self, artifact_id: str, index: int = 0) -> tuple[bytes, str, str] | None:
        """按需读取媒体字节，返回 ``(data, mime, kind)``；缺失 / 越界返回 ``None``。"""
        artifact = self.get(artifact_id)
        if artifact is None or index < 0 or index >= len(artifact.media):
            return None
        item = artifact.media[index]
        kind = str(item.get("kind") or "image")
        mime = str(item.get("mime") or DEFAULT_IMAGE_MIME)
        data = item.get("data")
        if isinstance(data, (bytes, bytearray, memoryview)):
            return bytes(data), mime, kind
        file_name = item.get("file")
        if not isinstance(file_name, str) or not file_name or self._root is None:
            return None
        try:
            root = self._root.resolve()
            target = (self._root / file_name).resolve()
            target.relative_to(root)
            if not target.is_file():
                return None
            return target.read_bytes(), mime, kind
        except (OSError, ValueError):
            return None

    def __contains__(self, artifact_id: object) -> bool:
        return artifact_id in self._artifacts

    def __len__(self) -> int:
        with self._lock:
            return len(self._artifacts)

    # ── 写入 / 重置 ──────────────────────────────────────────────────────

    def put(
        self,
        text: str,
        *,
        tool_name: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """存一段文本，返回 artifact id（``{短名}_{计数}``）。"""
        with self._lock:
            output_id = self._next_id(tool_name)
            artifact = Artifact(
                output_id=output_id,
                content=str(text or ""),
                tool_name=str(tool_name or ""),
                metadata=dict(metadata or {}),
            )
            self._artifacts[artifact.output_id] = artifact
            self._save()
            return artifact.output_id

    def put_media(
        self,
        kind: MediaKind,
        *,
        path: str | Path | None = None,
        data: bytes | None = None,
        mime: str = "",
        tool_name: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> str:
        """保存一份媒体并返回 artifact id；磁盘模式把字节外置到 ``media/``。"""
        if kind not in _MEDIA_LABELS:
            raise ValueError(f"未知媒体类型: {kind!r}")
        if path is None and data is None:
            raise ValueError("put_media 需要 path 或 data")
        if path is not None and data is not None:
            raise ValueError("put_media 的 path 与 data 只能给一个")
        normalized_mime = normalize_mime(mime)
        if not normalized_mime and path is not None:
            from liorium.core.media import extension_mime

            normalized_mime = extension_mime(Path(path)) or ""
        if not normalized_mime and kind == "image":
            normalized_mime = DEFAULT_IMAGE_MIME
        if not normalized_mime or media_kind_for_mime(normalized_mime) != kind:
            raise ValueError(f"媒体 MIME 与类型不符: kind={kind!r}, mime={mime!r}")

        with self._lock:
            output_id = self._allocate_id(tool_name)
            entry: dict[str, Any]
            if self._root is not None:
                rel_path, size = self._store_file(output_id, kind, normalized_mime, path, data)
                entry = {
                    "kind": kind,
                    "mime": normalized_mime,
                    "bytes": size,
                    "file": rel_path,
                }
            else:
                raw = bytes(data) if data is not None else Path(str(path)).read_bytes()
                entry = {
                    "kind": kind,
                    "mime": normalized_mime,
                    "bytes": len(raw),
                    "data": raw,
                }
            metadata: dict[str, Any] = {}
            if meta:
                metadata["meta"] = dict(meta)
            artifact = Artifact(
                output_id=output_id,
                content="",
                tool_name=str(tool_name or ""),
                content_type="multimodal",
                metadata=metadata,
                media=[entry],
            )
            self._artifacts[output_id] = artifact
            self._counter += 1
            self._save()
            return output_id

    def put_multimodal(self, payload: Mapping[str, Any], *, tool_name: str = "") -> str:
        """存一份多模态结果（兼容旧 ``images`` / 新 ``media`` 输入）。"""
        media: list[dict[str, Any]] = []
        raw_media = payload.get("media")
        if isinstance(raw_media, list):
            for raw in raw_media:
                normalized = _normalize_media_entry(raw)
                if normalized is not None:
                    media.append(normalized)
        else:
            for key, kind in (("images", "image"), ("videos", "video"), ("audios", "audio")):
                for raw in list(payload.get(key) or []):
                    if kind == "image":
                        normalized = _decode_data_url_image(raw)
                    else:
                        normalized = _normalize_media_entry(raw, default_kind=kind)
                    if normalized is not None:
                        media.append(normalized)
        metadata: dict[str, Any] = {"media_count": len(media)}
        meta = payload.get("meta")
        if isinstance(meta, Mapping):
            metadata["meta"] = dict(meta)
        with self._lock:
            output_id = self._allocate_id(tool_name)
            stored: list[dict[str, Any]] = []
            try:
                for index, item in enumerate(media):
                    if self._root is not None:
                        rel_path, size = self._store_bytes(
                            output_id,
                            item["kind"],
                            item["mime"],
                            bytes(item["data"]),
                            index=index,
                            total=len(media),
                        )
                        stored.append(
                            {
                                "kind": item["kind"],
                                "mime": item["mime"],
                                "bytes": size,
                                "file": rel_path,
                            }
                        )
                    else:
                        raw_bytes = bytes(item["data"])
                        stored.append(
                            {
                                "kind": item["kind"],
                                "mime": item["mime"],
                                "bytes": len(raw_bytes),
                                "data": raw_bytes,
                            }
                        )
            except Exception:
                self._cleanup_pending(output_id, stored)
                raise
            artifact = Artifact(
                output_id=output_id,
                content=str(payload.get("text") or ""),
                tool_name=str(tool_name or ""),
                content_type="multimodal",
                metadata=metadata,
                media=stored,
            )
            self._artifacts[output_id] = artifact
            self._counter += 1
            self._save()
            return output_id

    def reset(self) -> None:
        """清空全部 artifact / 媒体文件并把计数归零。"""
        with self._lock:
            self._artifacts.clear()
            self._counter = 0
            if self._root is not None:
                media_dir = self._root / "media"
                try:
                    if media_dir.is_dir():
                        for child in media_dir.iterdir():
                            if child.is_file() or child.is_symlink():
                                try:
                                    child.unlink()
                                except OSError:
                                    pass
                except OSError:
                    pass
            self._save()

    def clear(self) -> None:
        """``reset()`` 的别名。"""
        self.reset()

    # ── 内部 ─────────────────────────────────────────────────────────────

    def _allocate_id(self, tool_name: str) -> str:
        return f"{_short_tool_name(tool_name)}_{self._counter + 1}"

    def _next_id(self, tool_name: str) -> str:
        self._counter += 1
        return f"{_short_tool_name(tool_name)}_{self._counter}"

    @staticmethod
    def _media_relative(
        output_id: str, mime: str, *, index: int = 0, total: int = 1
    ) -> Path:
        ext = extension_for_mime(mime)
        suffix = f"-{index}" if total > 1 else ""
        return Path("media") / f"{output_id}{suffix}.{ext}"

    def _store_file(
        self,
        output_id: str,
        kind: MediaKind,
        mime: str,
        source: str | Path | None,
        data: bytes | None,
    ) -> tuple[str, int]:
        if data is not None:
            return self._store_bytes(output_id, kind, mime, bytes(data), index=0, total=1)
        assert source is not None
        source_path = Path(source)
        if not source_path.is_file():
            raise FileNotFoundError(f"媒体文件不存在: {source_path}")
        rel = self._media_relative(output_id, mime)
        assert self._root is not None
        target = self._root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            with source_path.open("rb") as src, tmp_path.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=_COPY_CHUNK)
            size = tmp_path.stat().st_size
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        return rel.as_posix(), size

    def _store_bytes(
        self,
        output_id: str,
        kind: MediaKind,
        mime: str,
        raw: bytes,
        *,
        index: int,
        total: int,
    ) -> tuple[str, int]:
        del kind
        rel = self._media_relative(output_id, mime, index=index, total=total)
        assert self._root is not None
        target = self._root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp_path.open("wb") as handle:
                handle.write(raw)
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        return rel.as_posix(), len(raw)

    def _cleanup_pending(self, output_id: str, stored: list[dict[str, Any]]) -> None:
        if self._root is None:
            return
        for item in stored:
            file_name = item.get("file")
            if isinstance(file_name, str) and file_name:
                try:
                    (self._root / file_name).unlink()
                except OSError:
                    pass
        media_dir = self._root / "media"
        try:
            for child in media_dir.glob(f"{output_id}*.tmp"):
                child.unlink(missing_ok=True)
        except OSError:
            pass

    def _load(self) -> None:
        path = self.storage_path
        if path is None or not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 缺失 / 解析失败都静默退回空 store（规格 §4.3）。
            return
        if not isinstance(payload, Mapping):
            return
        try:
            self._counter = int(payload.get("counter") or 0)
        except (TypeError, ValueError):
            self._counter = 0
        self._artifacts = {}
        for item in list(payload.get("artifacts") or []):
            if not isinstance(item, Mapping):
                continue
            try:
                artifact = Artifact.from_dict(item)
            except (TypeError, ValueError):
                continue
            if artifact.output_id:
                self._artifacts[artifact.output_id] = artifact

    def _save(self) -> None:
        path = self.storage_path
        if path is None:
            return
        payload = {
            "counter": self._counter,
            "artifacts": [artifact.to_dict() for artifact in self._artifacts.values()],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)


__all__ = [
    "DEFAULT_IMAGE_MIME",
    "DEFAULT_MAX_LINES",
    "DEFAULT_MAX_SUMMARY",
    "TRUNCATION_FOOTER",
    "Artifact",
    "OutputStore",
]
