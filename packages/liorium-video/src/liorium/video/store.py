"""磁盘 SegmentStore：staging/publish、原子写、懒惰索引、TTL/配额与 VFS 投影。

物理布局（计划 §9）::

    <root>/
    ├── watches/<watch_id>/segments/<segment_id>/
    ├── watches/<watch_id>/media/audio.wav
    ├── results/<process_id>/segments/<segment_id>/
    ├── results/<process_id>/media/audio.wav
    ├── .staging/<operation_id>/<segment_id>/
    └── .staging/<operation_id>/media/full_audio.wav

不变量：

- staging 永不对外可见；VFS 只从 ``watches/``、``results/`` 枚举；
- 发布是同一文件系统内的 ``os.replace(staging_segment, final_segment)``，先写
  metadata 再 rename，读方永远看不到半成品；
- metadata / VFS 只存相对路径，读取图片时每次从磁盘读，不缓存 bytes；
- 清理只删除最旧的 **published** segment，活动 staging 不按 TTL 删除。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from liorium.core.types import Binary, Image, Text, VfsContent
from liorium.vfs import VfsNode, VirtualFileSystem
from liorium.video.models import SegmentMetadata

log = logging.getLogger("liorium.video.store")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_KIND_DIRS = {"watch": "watches", "result": "results"}
_IMAGE_SUFFIXES = {".webp", ".png", ".jpg", ".jpeg"}
_TEXT_SUFFIXES = {".json", ".md", ".txt", ".log"}


class StoreError(RuntimeError):
    """SegmentStore 的基类错误。"""


class UnsafePathError(StoreError):
    """ID / 相对路径越界（绝对路径、``..``、symlink 逃逸）。"""


class SegmentExistsError(StoreError):
    """同名 published segment 已存在。"""


class SegmentNotFoundError(StoreError):
    """published segment 不存在。"""


class InvalidMetadataError(StoreError):
    """metadata 不是合法 JSON 或缺少必要字段。"""


@dataclass(frozen=True, slots=True)
class StoredSegment:
    kind: str
    owner_id: str
    segment_id: str
    directory: Path
    metadata: SegmentMetadata

    @property
    def metadata_path(self) -> Path:
        return self.directory / "metadata.json"

    @property
    def relative_directory(self) -> str:
        return f"{_KIND_DIRS[self.kind]}/{self.owner_id}/segments/{self.segment_id}"


@dataclass(frozen=True, slots=True)
class StoredOperationAudio:
    """已发布的 operation 完整音轨；``relative_path`` 可直接用于生成 stream URI。"""

    kind: str
    owner_id: str
    path: Path
    size_bytes: int
    modified_ms: int

    @property
    def relative_path(self) -> str:
        return f"{_KIND_DIRS[self.kind]}/{self.owner_id}/media/audio.wav"


@dataclass(frozen=True, slots=True)
class DeletedSegment:
    kind: str
    owner_id: str
    segment_id: str
    reason: str
    bytes_freed: int


@dataclass(frozen=True, slots=True)
class DeletedOperationAudio:
    kind: str
    owner_id: str
    reason: str
    bytes_freed: int


@dataclass(frozen=True, slots=True)
class CleanupReport:
    deleted: tuple[DeletedSegment, ...] = ()
    bytes_freed: int = 0
    staging_removed: tuple[str, ...] = ()
    deleted_audio: tuple[DeletedOperationAudio, ...] = ()


def _validate_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise UnsafePathError(f"{label} 非法: {value!r}")
    return value


def _validate_relative(relative: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise UnsafePathError("相对路径不能为空")
    if "\\" in relative or "\x00" in relative:
        raise UnsafePathError(f"相对路径只能使用 '/' 且不能含 NUL: {relative!r}")
    path = Path(relative)
    if path.is_absolute() or path.drive or path.root:
        raise UnsafePathError(f"拒绝绝对路径: {relative!r}")
    parts = path.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise UnsafePathError(f"相对路径越界: {relative!r}")
    return path


def _epoch_ms(value: str | None) -> int:
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value).timestamp() * 1000)
    except (TypeError, ValueError):
        return 0


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


class SegmentStore:
    """受管根目录下的 segment 存储。

    ``root`` 由调用方传入（``AgentSpec.inbox_dir / "stream"``）；本类不读取
    Agent / VFS 配置，也不理解 source。
    """

    def __init__(self, root: str | Path, *, clock: Callable[[], float] | None = None) -> None:
        if not str(root).strip():
            raise StoreError("SegmentStore root 不能为空")
        path = Path(root).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreError(f"无法创建 stream 根目录 {path}: {exc}") from exc
        if not path.is_dir():
            raise StoreError(f"stream 根不是目录: {path}")
        self.root = path.resolve()
        self._clock = clock or time.time
        for child in ("watches", "results", ".staging"):
            (self.root / child).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 路径
    # ------------------------------------------------------------------

    def _safe_join(self, base: Path, *parts: str) -> Path:
        base_resolved = base.resolve()
        candidate = base
        for part in parts:
            rel = _validate_relative(part)
            candidate = candidate / rel
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:  # pragma: no cover - 权限/坏链接
            raise UnsafePathError(f"路径无法解析: {candidate}: {exc}") from exc
        if not resolved.is_relative_to(base_resolved):
            raise UnsafePathError(f"路径越界: {candidate}")
        return resolved

    def _segment_dir(self, kind: str, owner_id: str, segment_id: str) -> Path:
        kind_dir = self._kind_dir(kind)
        _validate_id(owner_id, "owner_id")
        _validate_id(segment_id, "segment_id")
        base = kind_dir / owner_id / "segments"
        target = self._safe_join(base, segment_id)
        if target.parent != base.resolve():
            raise UnsafePathError(f"segment 路径越界: {target}")
        return target

    def _kind_dir(self, kind: str) -> Path:
        try:
            name = _KIND_DIRS[kind]
        except KeyError:
            raise StoreError(f"未知 owner_kind {kind!r}；只能是 watch / result") from None
        return self.root / name

    def _operation_audio_path(self, kind: str, owner_id: str) -> Path:
        kind_dir = self._kind_dir(kind)
        _validate_id(owner_id, "owner_id")
        owner = self._safe_join(kind_dir, owner_id)
        target = self._safe_join(owner, "media/audio.wav")
        if target != owner / "media" / "audio.wav":
            raise UnsafePathError(f"operation audio 路径越界: {target}")
        return target

    def _safe_segment_relative(self, relative: str) -> Path:
        return _validate_relative(relative)

    # ------------------------------------------------------------------
    # staging
    # ------------------------------------------------------------------

    def staging_root(self, operation_id: str) -> Path:
        _validate_id(operation_id, "operation_id")
        path = self._safe_join(self.root / ".staging", operation_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def staging_segment_dir(self, operation_id: str, segment_id: str) -> Path:
        _validate_id(segment_id, "segment_id")
        root = self.staging_root(operation_id)
        path = self._safe_join(root, segment_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def discard_staging(self, operation_id: str) -> bool:
        """删除某操作的全部 staging（取消 / 失败 / stop）；不碰 published。"""

        _validate_id(operation_id, "operation_id")
        path = self._safe_join(self.root / ".staging", operation_id)
        if not path.exists():
            return False
        shutil.rmtree(path)
        return True

    def _remove_empty_staging_root(self, operation_id: str) -> None:
        staging_root = self.root / ".staging" / operation_id
        try:
            if staging_root.is_dir() and not any(staging_root.iterdir()):
                staging_root.rmdir()
        except OSError:  # pragma: no cover - 并发清理
            pass

    def cleanup_staging(
        self,
        active_operations: Iterable[str] = (),
        *,
        max_age_s: float | None = None,
        now: float | None = None,
    ) -> tuple[str, ...]:
        """清理不活跃的 staging；``max_age_s`` 给定时只清更老的。"""

        active = {_validate_id(item, "active operation_id") for item in active_operations}
        now_ts = self._clock() if now is None else now
        removed: list[str] = []
        staging = self.root / ".staging"
        for child in staging.iterdir():
            if not child.is_dir() or not _ID_RE.fullmatch(child.name):
                continue
            if child.name in active:
                continue
            if max_age_s is not None:
                try:
                    age = now_ts - child.stat().st_mtime
                except OSError:
                    continue
                if age < max_age_s:
                    continue
            if self._safe_join(staging, child.name) != child.resolve():
                continue
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
        return tuple(sorted(removed))

    # ------------------------------------------------------------------
    # 发布 / 更新
    # ------------------------------------------------------------------

    def publish(
        self,
        operation_id: str,
        segment_id: str,
        *,
        kind: str,
        owner_id: str,
        metadata: SegmentMetadata | Mapping[str, Any],
    ) -> StoredSegment:
        """写 metadata 后把 staging segment 原子 rename 到 published 目录。"""

        _validate_id(operation_id, "operation_id")
        _validate_id(segment_id, "segment_id")
        _validate_id(owner_id, "owner_id")
        self._kind_dir(kind)

        data = self._normalize_metadata(metadata)
        if str(data.get("segment_id")) != segment_id:
            raise InvalidMetadataError("metadata.segment_id 与发布参数不一致")
        if data.get("operation_id") and str(data["operation_id"]) != operation_id:
            raise InvalidMetadataError("metadata.operation_id 与发布参数不一致")
        if data.get("owner_kind") and str(data["owner_kind"]) != kind:
            raise InvalidMetadataError("metadata.owner_kind 与发布参数不一致")

        staging_segment = self.staging_segment_dir(operation_id, segment_id)
        if not staging_segment.is_dir() or not any(staging_segment.iterdir()):
            raise SegmentNotFoundError(f"staging segment 不存在或为空: {staging_segment}")
        self._write_metadata(staging_segment, data)

        final_dir = self._segment_dir(kind, owner_id, segment_id)
        final_dir.parent.mkdir(parents=True, exist_ok=True)
        if final_dir.exists():
            raise SegmentExistsError(f"segment 已存在: {kind}/{owner_id}/{segment_id}")
        try:
            os.replace(staging_segment, final_dir)
        except OSError as exc:
            raise StoreError(f"发布 segment 失败: {exc}") from exc

        self._remove_empty_staging_root(operation_id)

        stored = StoredSegment(
            kind=kind,
            owner_id=owner_id,
            segment_id=segment_id,
            directory=final_dir,
            metadata=SegmentMetadata.from_dict(data),
        )
        log.debug("published segment %s/%s/%s", kind, owner_id, segment_id)
        return stored

    def publish_operation_audio(
        self,
        operation_id: str,
        staging_relative: str = "media/full_audio.wav",
        *,
        kind: str,
        owner_id: str,
    ) -> StoredOperationAudio:
        """把 operation staging 内已关闭的完整 WAV 原子发布为 owner 媒体资产。

        源路径只能是该 operation staging 内的相对路径；ASR 的 ``audio/`` 槽位
        不会被枚举或自动发布。默认源为 ``media/full_audio.wav``。
        """

        staging_root = self.staging_root(operation_id)
        source = self._safe_join(staging_root, staging_relative)
        expected_source = staging_root / _validate_relative(staging_relative)
        if source != expected_source:
            raise UnsafePathError(f"operation audio 源路径不能是链接: {staging_relative!r}")
        if not source.is_file():
            raise SegmentNotFoundError(f"operation 完整音频不存在: {source}")

        final_path = self._operation_audio_path(kind, owner_id)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        if final_path.exists():
            raise SegmentExistsError(f"operation 完整音频已存在: {kind}/{owner_id}")
        now = self._clock()
        try:
            # 发布时间同时是 retention / 配额排序的持久时间戳。
            os.utime(source, (now, now))
            os.replace(source, final_path)
        except OSError as exc:
            raise StoreError(f"发布 operation 完整音频失败: {exc}") from exc
        self._remove_empty_staging_root(operation_id)
        stored = self.get_operation_audio(kind, owner_id)
        if stored is None:  # pragma: no cover - 发布后并发删除
            raise StoreError("operation 完整音频发布后不可读")
        log.debug("published operation audio %s/%s", kind, owner_id)
        return stored

    def get_operation_audio(self, kind: str, owner_id: str) -> StoredOperationAudio | None:
        path = self._operation_audio_path(kind, owner_id)
        try:
            if not path.is_file():
                return None
            stat = path.stat()
        except OSError:
            return None
        return StoredOperationAudio(
            kind=kind,
            owner_id=owner_id,
            path=path,
            size_bytes=stat.st_size,
            modified_ms=int(stat.st_mtime * 1000),
        )

    def read_operation_audio(self, kind: str, owner_id: str) -> bytes:
        """读取已发布完整音轨；每次读盘，不读取 staging 或 ASR 槽位。"""

        path = self._operation_audio_path(kind, owner_id)
        if not path.is_file():
            raise SegmentNotFoundError(f"operation 完整音频不存在: {path}")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise StoreError(f"读取 operation 完整音频失败: {path}: {exc}") from exc

    def _delete_operation_audio(self, kind: str, owner_id: str) -> StoredOperationAudio | None:
        stored = self.get_operation_audio(kind, owner_id)
        if stored is None:
            return None
        try:
            stored.path.unlink()
        except FileNotFoundError:
            return None
        return stored

    def update_metadata(
        self,
        kind: str,
        owner_id: str,
        segment_id: str,
        *,
        patch: Mapping[str, Any] | None = None,
        metadata: SegmentMetadata | Mapping[str, Any] | None = None,
        increment_version: bool = True,
    ) -> StoredSegment:
        """原子更新已发布 metadata（迟到 ASR / 心跳）；不重新发布、不改图片。"""

        directory = self._segment_dir(kind, owner_id, segment_id)
        if not directory.is_dir():
            raise SegmentNotFoundError(f"segment 不存在: {kind}/{owner_id}/{segment_id}")
        current_path = directory / "metadata.json"
        try:
            data = json.loads(current_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SegmentNotFoundError(f"metadata 不存在: {current_path}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise InvalidMetadataError(f"metadata 不可读: {current_path}: {exc}") from exc
        if metadata is not None:
            data = self._normalize_metadata(metadata)
        if patch:
            data = _deep_merge_dict(data, dict(patch))
        if increment_version:
            data["version"] = int(data.get("version", 0)) + 1
        normalized = self._normalize_metadata(data)
        if str(normalized.get("segment_id")) != segment_id:
            raise InvalidMetadataError("更新后的 metadata.segment_id 不匹配")
        self._write_metadata(directory, normalized)
        return StoredSegment(
            kind=kind,
            owner_id=owner_id,
            segment_id=segment_id,
            directory=directory,
            metadata=SegmentMetadata.from_dict(normalized),
        )

    def _normalize_metadata(
        self, metadata: SegmentMetadata | Mapping[str, Any]
    ) -> dict[str, Any]:
        if isinstance(metadata, SegmentMetadata):
            data = metadata.to_dict()
        elif isinstance(metadata, Mapping):
            data = dict(metadata)
        else:
            raise InvalidMetadataError(
                f"metadata 必须是 SegmentMetadata 或 mapping，得到 {type(metadata).__name__}"
            )
        try:
            json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise InvalidMetadataError(f"metadata 不是 JSON 可序列化: {exc}") from exc
        try:
            model = SegmentMetadata.from_dict(data)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidMetadataError(f"metadata 缺少必要字段或类型错误: {exc}") from exc
        normalized = model.to_dict()
        if int(normalized.get("expires_at_ms") or 0) <= 0:
            raise InvalidMetadataError("metadata.expires_at_ms 必须 > 0")
        if not normalized.get("created_at") or not normalized.get("expires_at"):
            raise InvalidMetadataError("metadata 缺少 created_at / expires_at")
        return normalized

    def _write_metadata(self, directory: Path, data: Mapping[str, Any]) -> None:
        payload = json.dumps(
            dict(data), ensure_ascii=False, indent=2, sort_keys=True
        ).encode("utf-8")
        _atomic_write(directory / "metadata.json", payload)

    # ------------------------------------------------------------------
    # 读取 / 枚举（懒惰磁盘索引）
    # ------------------------------------------------------------------

    def list_segment_ids(self, kind: str, owner_id: str) -> list[str]:
        """只列目录名，不读 metadata（VFS 列表的最便宜路径）。"""

        _validate_id(owner_id, "owner_id")
        base = self._kind_dir(kind) / owner_id / "segments"
        if not base.is_dir():
            return []
        ids: list[str] = []
        try:
            entries = list(base.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir() or not _ID_RE.fullmatch(entry.name):
                continue
            try:
                if self._safe_join(base, entry.name) != entry.resolve():
                    continue
            except (OSError, UnsafePathError):
                continue
            ids.append(entry.name)
        return sorted(ids)

    def list_owners(self, kind: str) -> list[str]:
        base = self._kind_dir(kind)
        owners: list[str] = []
        try:
            entries = list(base.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir() or not _ID_RE.fullmatch(entry.name):
                continue
            try:
                if self._safe_join(base, entry.name) != entry.resolve():
                    continue
            except (OSError, UnsafePathError):
                continue
            owners.append(entry.name)
        return sorted(owners)

    def get_segment(self, kind: str, owner_id: str, segment_id: str) -> StoredSegment | None:
        directory = self._segment_dir(kind, owner_id, segment_id)
        if not directory.is_dir():
            return None
        try:
            data = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
            metadata = SegmentMetadata.from_dict(data)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            log.warning("跳过损坏的 segment metadata %s: %s", directory, exc)
            return None
        return StoredSegment(
            kind=kind,
            owner_id=owner_id,
            segment_id=segment_id,
            directory=directory,
            metadata=metadata,
        )

    def list_segments(
        self,
        kind: str,
        owner_id: str,
        *,
        include_expired: bool = False,
        now_ms: int | None = None,
    ) -> list[StoredSegment]:
        """每次调用扫描磁盘（不缓存）；按 segment 起始时间排序。"""

        now = int(self._clock() * 1000) if now_ms is None else now_ms
        result: list[StoredSegment] = []
        for segment_id in self.list_segment_ids(kind, owner_id):
            stored = self.get_segment(kind, owner_id, segment_id)
            if stored is None:
                continue
            if not include_expired and stored.metadata.expires_at_ms <= now:
                continue
            result.append(stored)
        result.sort(key=lambda item: (item.metadata.timeline.start_ms, item.segment_id))
        return result

    def read_asset(self, kind: str, owner_id: str, segment_id: str, relative: str) -> bytes:
        """读取 segment 内任意文件；每次读盘，不缓存。"""

        directory = self._segment_dir(kind, owner_id, segment_id)
        rel = self._safe_segment_relative(relative)
        target = self._safe_join(directory, rel.as_posix())
        if not target.is_file():
            raise SegmentNotFoundError(f"segment 文件不存在: {target}")
        try:
            return target.read_bytes()
        except OSError as exc:
            raise StoreError(f"读取 segment 文件失败: {target}: {exc}") from exc

    def read_metadata_json(self, kind: str, owner_id: str, segment_id: str) -> dict[str, Any]:
        directory = self._segment_dir(kind, owner_id, segment_id)
        path = directory / "metadata.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InvalidMetadataError(f"metadata 不可读: {path}: {exc}") from exc

    # ------------------------------------------------------------------
    # 删除 / 清理
    # ------------------------------------------------------------------

    def delete_segment(self, kind: str, owner_id: str, segment_id: str) -> bool:
        directory = self._segment_dir(kind, owner_id, segment_id)
        if not directory.is_dir():
            return False
        shutil.rmtree(directory)
        if not self.list_segment_ids(kind, owner_id):
            try:
                self._delete_operation_audio(kind, owner_id)
            except OSError as exc:  # pragma: no cover - 文件占用，cleanup 会重试
                log.warning("删除孤立 operation 音频失败 %s/%s: %s", kind, owner_id, exc)
        return True

    def cleanup(
        self,
        *,
        now_ms: int | None = None,
        retention_seconds: int | None = None,
        max_segments: int | None = None,
        quota_bytes: int | None = None,
    ) -> CleanupReport:
        """TTL / 每操作段数 / 全局磁盘配额；完整音频与所属段共同计入生命周期。"""

        now = int(self._clock() * 1000) if now_ms is None else now_ms
        records: list[tuple[StoredSegment, int, int]] = []  # (stored, created_ms, size)
        audio_records: list[tuple[StoredOperationAudio, int, int]] = []
        for kind in _KIND_DIRS:
            for owner_id in self.list_owners(kind):
                for stored in self.list_segments(
                    kind, owner_id, include_expired=True, now_ms=now
                ):
                    created = _epoch_ms(stored.metadata.created_at) or int(
                        stored.directory.stat().st_mtime * 1000
                    )
                    records.append((stored, created, _dir_size(stored.directory)))
                audio = self.get_operation_audio(kind, owner_id)
                if audio is not None:
                    audio_records.append((audio, audio.modified_ms, audio.size_bytes))

        remaining_segments: dict[tuple[str, str], int] = {}
        for stored, _created, _size in records:
            owner = (stored.kind, stored.owner_id)
            remaining_segments[owner] = remaining_segments.get(owner, 0) + 1
        audio_record_by_owner = {
            (audio.kind, audio.owner_id): (audio, size) for audio, _created, size in audio_records
        }

        deleted: dict[tuple[str, str, str], DeletedSegment] = {}
        deleted_audio: dict[tuple[str, str], DeletedOperationAudio] = {}

        def mark_audio(audio: StoredOperationAudio, size: int, reason: str) -> int:
            key = (audio.kind, audio.owner_id)
            if key in deleted_audio:
                return 0
            deleted_audio[key] = DeletedOperationAudio(
                kind=audio.kind,
                owner_id=audio.owner_id,
                reason=reason,
                bytes_freed=size,
            )
            return size

        def mark(stored: StoredSegment, size: int, reason: str) -> int:
            key = (stored.kind, stored.owner_id, stored.segment_id)
            if key in deleted:
                return 0
            deleted[key] = DeletedSegment(
                kind=stored.kind,
                owner_id=stored.owner_id,
                segment_id=stored.segment_id,
                reason=reason,
                bytes_freed=size,
            )
            freed = size
            owner = (stored.kind, stored.owner_id)
            remaining_segments[owner] -= 1
            if remaining_segments[owner] == 0 and owner in audio_record_by_owner:
                audio, audio_size = audio_record_by_owner[owner]
                freed += mark_audio(audio, audio_size, "orphan")
            return freed

        # 1) TTL：段使用 metadata；完整音频使用发布时的 mtime 应用显式 retention。
        for stored, created, size in sorted(records, key=lambda item: item[1]):
            expired = stored.metadata.expires_at_ms <= now
            if retention_seconds is not None:
                expired = expired or (now - created) >= retention_seconds * 1000
            if expired:
                mark(stored, size, "ttl")
        if retention_seconds is not None:
            for audio, created, size in audio_records:
                if (now - created) >= retention_seconds * 1000:
                    mark_audio(audio, size, "ttl")

        # 2) 每操作最大段数：保留最新，删最旧；音频本身不占段数名额。
        if max_segments is not None and max_segments > 0:
            groups: dict[tuple[str, str], list[tuple[StoredSegment, int, int]]] = {}
            for item in records:
                groups.setdefault((item[0].kind, item[0].owner_id), []).append(item)
            for group in groups.values():
                group.sort(key=lambda item: (item[1], item[0].segment_id))
                for stored, _created, size in group[: max(0, len(group) - max_segments)]:
                    mark(stored, size, "count")

        # 3) 全局配额：段（含 clip/audio）和 operation 完整音频统一按年龄淘汰。
        if quota_bytes is not None and quota_bytes >= 0:
            total = (
                sum(item[2] for item in records)
                + sum(item[2] for item in audio_records)
                - sum(item.bytes_freed for item in deleted.values())
                - sum(item.bytes_freed for item in deleted_audio.values())
            )
            candidates: list[
                tuple[int, int, str, int, StoredSegment | StoredOperationAudio, int]
            ] = [
                (
                    created,
                    stored.metadata.timeline.start_ms,
                    f"{stored.kind}/{stored.owner_id}/{stored.segment_id}",
                    0,
                    stored,
                    size,
                )
                for stored, created, size in records
            ]
            candidates.extend(
                (
                    created,
                    0,
                    f"{audio.kind}/{audio.owner_id}/media/audio.wav",
                    1,
                    audio,
                    size,
                )
                for audio, created, size in audio_records
            )
            for _created, _start, _name, _is_audio, asset, size in sorted(
                candidates, key=lambda item: item[:4]
            ):
                if total <= quota_bytes:
                    break
                if isinstance(asset, StoredOperationAudio):
                    total -= mark_audio(asset, size, "quota")
                else:
                    total -= mark(asset, size, "quota")

        actual: list[DeletedSegment] = []
        audio_removed_by_segment: set[tuple[str, str]] = set()
        audio_by_owner = {owner: item[0] for owner, item in audio_record_by_owner.items()}
        for key, item in deleted.items():
            kind, owner_id, segment_id = key
            try:
                if self.delete_segment(kind, owner_id, segment_id):
                    actual.append(item)
                    audio = audio_by_owner.get((kind, owner_id))
                    if audio is not None and not audio.path.exists():
                        audio_removed_by_segment.add((kind, owner_id))
            except OSError as exc:  # pragma: no cover - 文件占用
                log.warning("删除过期 segment 失败 %s/%s/%s: %s", kind, owner_id, segment_id, exc)

        actual_audio: list[DeletedOperationAudio] = []
        for key, item in deleted_audio.items():
            if key in audio_removed_by_segment:
                actual_audio.append(item)
                continue
            if item.reason == "orphan" and self.list_segment_ids(key[0], key[1]):
                continue
            try:
                if self._delete_operation_audio(key[0], key[1]) is not None:
                    actual_audio.append(item)
            except OSError as exc:  # pragma: no cover - 文件占用
                log.warning("删除过期 operation 音频失败 %s/%s: %s", key[0], key[1], exc)

        return CleanupReport(
            deleted=tuple(actual),
            bytes_freed=(
                sum(item.bytes_freed for item in actual)
                + sum(item.bytes_freed for item in actual_audio)
            ),
            deleted_audio=tuple(actual_audio),
        )

    # ------------------------------------------------------------------
    # VFS 懒惰投影
    # ------------------------------------------------------------------

    def build_vfs(self) -> VirtualFileSystem:
        """只包含 ``watches/`` 与 ``results/`` 的只读投影。

        profiles / status / manifest 由 Realm 在 P4 叠加；本方法保证 staging 完全
        不在树里，且每次 ``child_provider`` / ``provider`` 都重新读盘。
        """

        fs = VirtualFileSystem(root_name="", owner_id="video")
        for kind in _KIND_DIRS:
            fs.root.children[_KIND_DIRS[kind]] = self._kind_node(kind)
        return fs

    def _kind_node(self, kind: str) -> VfsNode:
        return VfsNode(
            name=_KIND_DIRS[kind],
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=lambda _node, name, k=kind: self._owner_node(k, name),
            children_provider=lambda _node, k=kind: [
                self._owner_node(k, owner) for owner in self.list_owners(k)
            ],
        )

    def _owner_node(self, kind: str, owner_id: str) -> VfsNode | None:
        if not _ID_RE.fullmatch(owner_id or ""):
            return None
        base = self._kind_dir(kind) / owner_id
        if not base.is_dir():
            return None
        segments = self._segments_node(kind, owner_id)

        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            if name == "segments":
                return segments
            if name == "media" and self.get_operation_audio(kind, owner_id) is not None:
                return self._operation_media_node(kind, owner_id)
            return None

        def _children(_node: VfsNode) -> list[VfsNode]:
            nodes = [segments]
            if self.get_operation_audio(kind, owner_id) is not None:
                nodes.append(self._operation_media_node(kind, owner_id))
            return nodes

        return VfsNode(
            name=owner_id,
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=_children,
            meta={"kind": kind, "owner_id": owner_id},
        )

    def _operation_media_node(self, kind: str, owner_id: str) -> VfsNode:
        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            if name == "audio.wav" and self.get_operation_audio(kind, owner_id) is not None:
                return self._operation_audio_node(kind, owner_id)
            return None

        return VfsNode(
            name="media",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=lambda _node: [
                node
                for child in ("audio.wav",)
                if (node := _child(_node, child)) is not None
            ],
        )

    def _operation_audio_node(self, kind: str, owner_id: str) -> VfsNode:
        def _provider(_node: VfsNode) -> VfsContent | None:
            try:
                return Binary(self.read_operation_audio(kind, owner_id), "audio/wav")
            except (SegmentNotFoundError, StoreError, UnsafePathError):
                return None

        return VfsNode(
            name="audio.wav",
            provider=_provider,
            readonly=True,
            should_be_included_in_search=False,
            meta={"path": "media/audio.wav", "role": "operation_audio"},
        )

    def _segments_node(self, kind: str, owner_id: str) -> VfsNode:
        return VfsNode(
            name="segments",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=lambda _node, name, k=kind, o=owner_id: self._segment_node(k, o, name),
            children_provider=lambda _node, k=kind, o=owner_id: [
                node
                for segment_id in self.list_segment_ids(k, o)
                if (node := self._segment_node(k, o, segment_id)) is not None
            ],
        )

    def _segment_node(self, kind: str, owner_id: str, segment_id: str) -> VfsNode | None:
        stored = self.get_segment(kind, owner_id, segment_id)
        if stored is None:
            return None
        metadata = stored.metadata
        children: dict[str, VfsNode] = {
            "metadata.json": self._file_node(stored, "metadata.json", "metadata"),
        }
        if metadata.summary:
            children["summary.md"] = self._file_node(stored, metadata.summary, "summary")
        if metadata.contact_sheet:
            name = Path(metadata.contact_sheet.file).name
            children[name] = self._file_node(
                stored, metadata.contact_sheet.file, "contact_sheet"
            )
        if metadata.video:
            children[Path(metadata.video.file).name] = self._file_node(
                stored, metadata.video.file, "video"
            )
        if metadata.audio:
            children[Path(metadata.audio.file).name] = self._file_node(
                stored, metadata.audio.file, "audio"
            )
        if metadata.frames:
            children["frames"] = self._frames_node(stored)
        if any(entry.full_resolution for entry in metadata.frames):
            children["full_resolution"] = self._full_resolution_node(stored)
        return VfsNode(
            name=segment_id,
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            children=children,
            meta={
                "kind": kind,
                "owner_id": owner_id,
                "segment_id": segment_id,
                "start_ms": metadata.timeline.start_ms,
                "end_ms": metadata.timeline.end_ms,
                "expires_at_ms": metadata.expires_at_ms,
                "version": metadata.version,
                "frame_count": len(metadata.frames),
                "full_resolution_count": sum(
                    1 for entry in metadata.frames if entry.full_resolution
                ),
                "degraded": list(metadata.degraded),
                "missing": list(metadata.missing),
            },
        )

    def _frames_node(self, stored: StoredSegment) -> VfsNode:
        kind, owner_id, segment_id = stored.kind, stored.owner_id, stored.segment_id

        def _children(_node: VfsNode) -> list[VfsNode]:
            current = self.get_segment(kind, owner_id, segment_id)
            if current is None:
                return []
            return [
                self._file_node(current, entry.file, "frame")
                for entry in current.metadata.frames
            ]

        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            current = self.get_segment(kind, owner_id, segment_id)
            if current is None:
                return None
            for entry in current.metadata.frames:
                if Path(entry.file).name == name:
                    return self._file_node(current, entry.file, "frame")
            return None

        return VfsNode(
            name="frames",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=_children,
        )

    def _full_resolution_node(self, stored: StoredSegment) -> VfsNode:
        kind, owner_id, segment_id = stored.kind, stored.owner_id, stored.segment_id

        def _entries() -> list[str]:
            current = self.get_segment(kind, owner_id, segment_id)
            if current is None:
                return []
            return [
                entry.full_resolution
                for entry in current.metadata.frames
                if entry.full_resolution
            ]

        def _children(_node: VfsNode) -> list[VfsNode]:
            current = self.get_segment(kind, owner_id, segment_id)
            if current is None:
                return []
            return [
                self._file_node(current, relative, "full_resolution")
                for relative in _entries()
            ]

        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            current = self.get_segment(kind, owner_id, segment_id)
            if current is None:
                return None
            for relative in _entries():
                if Path(relative).name == name:
                    return self._file_node(current, relative, "full_resolution")
            return None

        return VfsNode(
            name="full_resolution",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=_children,
        )

    def _file_node(self, stored: StoredSegment, relative: str, role: str) -> VfsNode:
        kind, owner_id, segment_id = stored.kind, stored.owner_id, stored.segment_id

        def _provider(_node: VfsNode) -> VfsContent | None:
            # 每次读取都重新走磁盘；已删除 / 越界时节点表现为不可读。
            try:
                payload = self.read_asset(kind, owner_id, segment_id, relative)
            except (SegmentNotFoundError, StoreError, UnsafePathError):
                return None
            if role == "metadata":
                return Text(payload.decode("utf-8", errors="replace"))
            if role == "summary":
                return Text(payload.decode("utf-8", errors="replace"))
            suffix = Path(relative).suffix.lower()
            if suffix in _IMAGE_SUFFIXES:
                return Image(payload, _mime_for(suffix))
            if suffix in _TEXT_SUFFIXES:
                return Text(payload.decode("utf-8", errors="replace"))
            return Binary(payload, _mime_for(suffix))

        return VfsNode(
            name=Path(relative).name,
            content=None,
            provider=_provider,
            readonly=True,
            should_be_included_in_search=False,
            meta={"path": relative, "role": role},
        )


def _mime_for(suffix: str) -> str:
    return {
        ".webp": "image/webp",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".mp4": "video/mp4",
        ".wav": "audio/wav",
    }.get(suffix, "application/octet-stream")


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover - 并发清理
                pass


def _deep_merge_dict(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge_dict(current, value)
        else:
            merged[key] = value
    return merged


__all__ = [
    "CleanupReport",
    "DeletedOperationAudio",
    "DeletedSegment",
    "InvalidMetadataError",
    "SegmentExistsError",
    "SegmentNotFoundError",
    "SegmentStore",
    "StoreError",
    "StoredOperationAudio",
    "StoredSegment",
    "UnsafePathError",
]
