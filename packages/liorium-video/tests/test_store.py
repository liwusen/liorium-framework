"""SegmentStore：staging 隐藏、原子发布、VFS 懒惰读、TTL/段数/配额清理。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from liorium.video import (
    FrameEntry,
    ImageEntry,
    ProcessingMeta,
    SegmentExistsError,
    SegmentMetadata,
    SegmentStore,
    StoreError,
    Timeline,
    UnsafePathError,
)
from liorium.video.models import AudioEntry, VideoEntry
from liorium.video.store import InvalidMetadataError

WEBP = b"RIFF\x20\x00\x00\x00WEBPVP8 "  # 只为存储层测试，不需要可解码
PNG = b"\x89PNG\r\n\x1a\n"
MP4 = b"\x00\x00\x00\x18ftypmp42test-video"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt test-audio"
CLOCK = 1_000.0


def _iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=UTC).isoformat()


def _metadata(
    segment_id: str,
    *,
    start_ms: int = 0,
    end_ms: int = 1_000,
    expires_ms: int = 2_000_000,
    owner_kind: str = "watch",
    owner_id: str = "watchA",
    frame_files: tuple[str, ...] = ("frames/0000000000.webp",),
    full_resolution: bool = False,
    with_media: bool = False,
    created_ms: int = 1_000_000,
) -> SegmentMetadata:
    return SegmentMetadata(
        segment_id=segment_id,
        operation_id=owner_id,
        owner_kind=owner_kind,
        source="screen://0",
        profile="screen",
        timeline=Timeline(start_ms=start_ms, end_ms=end_ms),
        config={"profile": "screen", "fingerprint": "f" * 64},
        processing=ProcessingMeta(
            mode="realtime",
            analysis_fps=2.0,
            actual_analysis_fps=2.0,
            chunks=1,
            analysis_frames=2,
        ),
        frames=tuple(
            FrameEntry(
                timestamp_ms=start_ms + index,
                file=file,
                width=16,
                height=9,
                full_resolution=(
                    f"full_resolution/{Path(file).stem}.png" if full_resolution else None
                ),
                full_resolution_bytes=len(PNG) if full_resolution else 0,
            )
            for index, file in enumerate(frame_files)
        ),
        contact_sheet=ImageEntry(
            file="contact_sheet.webp", width=320, height=180, size_bytes=len(WEBP)
        ),
        summary="summary.md",
        created_at=_iso(created_ms),
        expires_at=_iso(expires_ms),
        expires_at_ms=expires_ms,
        watch_id=owner_id if owner_kind == "watch" else None,
        process_id=owner_id if owner_kind == "result" else None,
        media_kind="video" if with_media else "image",
        video=(
            VideoEntry(
                file="clip.mp4",
                width=16,
                height=9,
                duration_ms=end_ms - start_ms,
                size_bytes=len(MP4),
            )
            if with_media
            else None
        ),
        audio=(
            AudioEntry(
                file="audio.wav",
                duration_ms=end_ms - start_ms,
                size_bytes=len(WAV),
            )
            if with_media
            else None
        ),
    )


def _stage(
    store: SegmentStore,
    owner_id: str,
    segment_id: str,
    *,
    expires_ms: int = 2_000_000,
    full_resolution: bool = False,
    with_media: bool = False,
    created_ms: int = 1_000_000,
):
    directory = store.staging_segment_dir(owner_id, segment_id)
    (directory / "frames").mkdir(parents=True, exist_ok=True)
    (directory / "contact_sheet.webp").write_bytes(WEBP)
    (directory / "frames" / "0000000000.webp").write_bytes(WEBP)
    metadata = _metadata(
        segment_id,
        expires_ms=expires_ms,
        owner_id=owner_id,
        full_resolution=full_resolution,
        with_media=with_media,
        created_ms=created_ms,
    )
    if full_resolution:
        (directory / "full_resolution").mkdir(parents=True, exist_ok=True)
        (directory / "full_resolution" / "0000000000.png").write_bytes(PNG)
    if with_media:
        (directory / "clip.mp4").write_bytes(MP4)
        (directory / "audio.wav").write_bytes(WAV)
    return metadata


def _publish(
    store: SegmentStore,
    owner_id: str = "watchA",
    segment_id: str = "seg-1",
    *,
    full_resolution: bool = False,
    with_media: bool = False,
    expires_ms: int = 2_000_000,
    created_ms: int = 1_000_000,
):
    metadata = _stage(
        store,
        owner_id,
        segment_id,
        full_resolution=full_resolution,
        with_media=with_media,
        expires_ms=expires_ms,
        created_ms=created_ms,
    )
    return store.publish(
        owner_id, segment_id, kind="watch", owner_id=owner_id, metadata=metadata
    )


def _publish_full_audio(
    store: SegmentStore,
    operation_id: str,
    *,
    kind: str = "watch",
    owner_id: str | None = None,
):
    staging = store.staging_root(operation_id)
    source = staging / "media" / "full_audio.wav"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(WAV)
    return store.publish_operation_audio(
        operation_id,
        "media/full_audio.wav",
        kind=kind,
        owner_id=owner_id or operation_id,
    )


def test_layout_and_staging_is_not_visible(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    assert (store.root / "watches").is_dir()
    assert (store.root / "results").is_dir()
    assert (store.root / ".staging").is_dir()
    _stage(store, "watchA", "seg-1")
    vfs = store.build_vfs()
    assert vfs.exists("/watches")
    assert vfs.exists("/results")
    assert not vfs.exists("/.staging")
    assert not vfs.exists("/staging")
    # 未 publish 的 segment 不出现在 VFS 里。
    assert not vfs.exists("/watches/watchA")


def test_publish_is_atomic_and_staging_is_removed(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store)
    assert stored.directory.is_dir()
    assert (stored.directory / "metadata.json").is_file()
    assert not (store.root / ".staging" / "watchA").exists()
    assert [item.segment_id for item in store.list_segments("watch", "watchA")] == ["seg-1"]

    with pytest.raises(SegmentExistsError):
        _publish(store)


def test_publish_rejects_empty_or_foreign_staging(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    empty = store.staging_segment_dir("watchA", "seg-empty")
    assert empty.is_dir()
    with pytest.raises(StoreError):
        store.publish(
            "watchA",
            "seg-empty",
            kind="watch",
            owner_id="watchA",
            metadata=_metadata("seg-empty"),
        )


def test_path_traversal_and_absolute_paths_are_rejected(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    with pytest.raises(UnsafePathError):
        store.staging_segment_dir("..", "seg-1")
    with pytest.raises(UnsafePathError):
        store.staging_segment_dir("watchA", "../../seg-1")
    with pytest.raises(UnsafePathError):
        store.staging_segment_dir("watchA", "C:\\evil")
    with pytest.raises(UnsafePathError):
        store.publish_operation_audio(
            "watchA", "../audio.wav", kind="watch", owner_id="watchA"
        )
    with pytest.raises(UnsafePathError):
        store.read_asset("watch", "watchA", "seg-1", "../metadata.json")

    _publish(store)
    with pytest.raises(UnsafePathError):
        store.read_asset("watch", "watchA", "seg-1", "/etc/passwd")


def test_metadata_must_be_serializable_and_valid(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    directory = store.staging_segment_dir("watchA", "seg-1")
    (directory / "contact_sheet.webp").write_bytes(WEBP)
    with pytest.raises(InvalidMetadataError):
        store.publish(
            "watchA",
            "seg-1",
            kind="watch",
            owner_id="watchA",
            metadata={"segment_id": "seg-1", "timeline": {"frames": WEBP}},
        )


def test_vfs_reads_lazily_and_staging_stays_hidden(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store)
    vfs = store.build_vfs()
    base = f"/watches/watchA/segments/{stored.segment_id}"

    assert sorted(vfs.root.children) == ["results", "watches"]
    assert vfs.resolve(base).node.is_directory
    assert vfs.resolve(base + "/frames").node.is_directory
    (stored.directory / "summary.md").write_text("first", encoding="utf-8")
    first = asyncio.run(vfs.read_text(base + "/summary.md"))
    assert first == "first"

    # 直接改磁盘后再次读取必须看到新内容（VFS 不缓存 bytes）。
    (stored.directory / "summary.md").write_text("second", encoding="utf-8")
    second = asyncio.run(vfs.read_text(base + "/summary.md"))
    assert second == "second"

    image = asyncio.run(vfs.read(base + "/contact_sheet.webp"))
    assert image is not None and image.mime == "image/webp"
    assert image.data == WEBP

    # 整个 segment 删除后，下一次解析就不存在（不返回幽灵节点）。
    store.delete_segment("watch", "watchA", stored.segment_id)
    assert not vfs.exists(base)
    assert not vfs.exists(base + "/contact_sheet.webp")


def test_vfs_exposes_unprocessed_full_resolution_frames(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store, full_resolution=True)
    vfs = store.build_vfs()
    base = f"/watches/watchA/segments/{stored.segment_id}"

    node = vfs.resolve(base + "/full_resolution").node
    assert node is not None and node.is_directory
    image = asyncio.run(vfs.read(base + "/full_resolution/0000000000.png"))
    assert image is not None and image.mime == "image/png"
    assert image.data == PNG


def test_update_metadata_is_atomic_and_bumps_version(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store)
    updated = store.update_metadata(
        "watch",
        "watchA",
        stored.segment_id,
        patch={"asr": [], "missing": ["asr_missing"]},
    )
    assert updated.metadata.version == stored.metadata.version + 1
    reread = store.get_segment("watch", "watchA", stored.segment_id)
    assert reread is not None
    assert reread.metadata.missing == ("asr_missing",)


def test_ttl_deletes_only_published_and_keeps_active_staging(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    expired = _publish(store, segment_id="seg-expired")
    fresh = _stage(store, "watchA", "seg-fresh", expires_ms=3_000_000)
    store.publish(
        "watchA", "seg-fresh", kind="watch", owner_id="watchA", metadata=fresh
    )
    active = store.staging_segment_dir("watchB", "seg-active")
    (active / "frame.webp").write_bytes(WEBP)

    report = store.cleanup(now_ms=2_500_000)
    assert [item.segment_id for item in report.deleted] == ["seg-expired"]
    assert expired.directory.exists() is False
    assert (store.root / "watches" / "watchA" / "segments" / "seg-fresh").is_dir()
    assert active.is_dir()  # staging 不按 TTL 删除
    assert store.cleanup_staging(active_operations=["watchB"]) == ()
    assert active.is_dir()
    assert store.cleanup_staging() == ("watchB",)
    assert not active.exists()


def test_max_segments_deletes_oldest_per_operation(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    for index in range(4):
        metadata = _metadata(
            f"seg-{index}",
            start_ms=index * 1_000,
            end_ms=(index + 1) * 1_000,
            expires_ms=9_000_000,
        )
        directory = store.staging_segment_dir("watchA", f"seg-{index}")
        (directory / "contact_sheet.webp").write_bytes(WEBP)
        store.publish(
            "watchA", f"seg-{index}", kind="watch", owner_id="watchA", metadata=metadata
        )

    report = store.cleanup(now_ms=1_000_000, max_segments=2)
    deleted = {item.segment_id for item in report.deleted}
    assert deleted == {"seg-0", "seg-1"}
    assert [item.segment_id for item in store.list_segments("watch", "watchA")] == [
        "seg-2",
        "seg-3",
    ]


def test_quota_deletes_oldest_across_operations(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    for index in range(3):
        metadata = _metadata(
            f"seg-{index}",
            start_ms=index * 1_000,
            end_ms=(index + 1) * 1_000,
            expires_ms=9_000_000,
        )
        directory = store.staging_segment_dir("watchA", f"seg-{index}")
        (directory / "contact_sheet.webp").write_bytes(WEBP * 20)
        store.publish(
            "watchA", f"seg-{index}", kind="watch", owner_id="watchA", metadata=metadata
        )

    report = store.cleanup(now_ms=1_000_000, quota_bytes=1)
    assert [item.reason for item in report.deleted] == ["quota", "quota", "quota"]
    assert report.bytes_freed > 0
    assert store.list_segments("watch", "watchA") == []


def test_corrupt_metadata_is_skipped_not_fatal(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store)
    (stored.directory / "metadata.json").write_text("{not json", encoding="utf-8")
    assert store.get_segment("watch", "watchA", stored.segment_id) is None
    assert store.list_segments("watch", "watchA") == []


def test_v3_media_survive_publish_and_late_asr_update(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store, with_media=True)
    assert stored.metadata.media_kind == "video"
    assert stored.metadata.video is not None and stored.metadata.video.file == "clip.mp4"
    assert stored.metadata.audio is not None and stored.metadata.audio.file == "audio.wav"

    late_asr = stored.metadata.to_dict()
    late_asr["asr"] = [{"index": 0, "start_ms": 0, "end_ms": 100, "status": "done"}]
    updated = store.update_metadata(
        "watch",
        "watchA",
        stored.segment_id,
        metadata=late_asr,
    )
    assert updated.metadata.video == stored.metadata.video
    assert updated.metadata.audio == stored.metadata.audio
    raw = store.read_metadata_json("watch", "watchA", stored.segment_id)
    assert raw["media_kind"] == "video"
    assert raw["video"]["file"] == "clip.mp4"
    assert raw["audio"]["file"] == "audio.wav"


def test_vfs_exposes_segment_media_and_v2_has_no_media_nodes(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store, with_media=True)
    legacy = _publish(store, owner_id="watchV2")
    vfs = store.build_vfs()
    base = f"/watches/watchA/segments/{stored.segment_id}"

    video = asyncio.run(vfs.read(base + "/clip.mp4"))
    assert video is not None and video.mime == "video/mp4" and video.data == MP4
    audio = asyncio.run(vfs.read(base + "/audio.wav"))
    assert audio is not None and audio.mime == "audio/wav" and audio.data == WAV
    assert store.read_asset("watch", "watchA", stored.segment_id, "clip.mp4") == MP4
    assert store.read_asset("watch", "watchA", stored.segment_id, "audio.wav") == WAV

    legacy_base = f"/watches/watchV2/segments/{legacy.segment_id}"
    assert legacy.metadata.media_kind == "image"
    assert legacy.metadata.video is None and legacy.metadata.audio is None
    assert not vfs.exists(legacy_base + "/clip.mp4")
    assert not vfs.exists(legacy_base + "/audio.wav")
    assert asyncio.run(vfs.read(legacy_base + "/contact_sheet.webp")).data == WEBP


def test_operation_full_audio_publish_read_and_vfs_are_atomic(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    staging = store.staging_root("processA")
    source = staging / "media" / "full_audio.wav"
    source.parent.mkdir(parents=True)
    source.write_bytes(WAV)
    asr_slot = staging / "audio" / "seg-1-0.wav"
    asr_slot.parent.mkdir()
    asr_slot.write_bytes(b"temporary ASR slot")
    vfs = store.build_vfs()

    published = store.publish_operation_audio(
        "processA", "media/full_audio.wav", kind="result", owner_id="processA"
    )

    assert published.path == store.root / "results" / "processA" / "media" / "audio.wav"
    assert published.relative_path == "results/processA/media/audio.wav"
    assert published.size_bytes == len(WAV)
    assert published.modified_ms == int(CLOCK * 1000)
    assert not source.exists()
    assert asr_slot.read_bytes() == b"temporary ASR slot"
    assert store.read_operation_audio("result", "processA") == WAV
    vfs_path = "/results/processA/media/audio.wav"
    audio = asyncio.run(vfs.read(vfs_path))
    assert audio is not None and audio.mime == "audio/wav" and audio.data == WAV
    assert not vfs.exists("/results/processA/media/full_audio.wav")
    assert not vfs.exists("/results/processA/audio")
    assert store.cleanup_staging(active_operations=["processA"]) == ()
    assert asr_slot.is_file()

    source.write_bytes(b"replacement must not overwrite")
    with pytest.raises(SegmentExistsError):
        store.publish_operation_audio("processA", kind="result", owner_id="processA")
    assert published.path.read_bytes() == WAV


def test_ttl_removes_owner_audio_with_expired_last_segment(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    stored = _publish(store, with_media=True)
    audio = _publish_full_audio(store, "watchA")

    report = store.cleanup(now_ms=2_500_000)

    assert [(item.segment_id, item.reason) for item in report.deleted] == [("seg-1", "ttl")]
    assert [(item.owner_id, item.reason) for item in report.deleted_audio] == [
        ("watchA", "orphan")
    ]
    assert not stored.directory.exists()
    assert not audio.path.exists()
    assert report.bytes_freed >= len(MP4) + len(WAV) * 2


def test_quota_includes_operation_audio_without_deleting_newer_segment(tmp_path: Path) -> None:
    clock = [CLOCK]
    store = SegmentStore(tmp_path / "stream", clock=lambda: clock[0])
    old = _publish(store, created_ms=1_000_000, expires_ms=9_000_000)
    clock[0] = 1_500.0
    audio = _publish_full_audio(store, "watchB")
    clock[0] = 2_000.0
    fresh = _publish(
        store,
        owner_id="watchB",
        created_ms=2_000_000,
        expires_ms=9_000_000,
    )
    quota = sum(item.stat().st_size for item in fresh.directory.rglob("*") if item.is_file())

    report = store.cleanup(now_ms=3_000_000, quota_bytes=quota)

    assert [item.segment_id for item in report.deleted] == [old.segment_id]
    assert [(item.owner_id, item.reason) for item in report.deleted_audio] == [
        ("watchB", "quota")
    ]
    assert not old.directory.exists()
    assert not audio.path.exists()
    assert fresh.directory.is_dir()
    assert store.get_operation_audio("watch", "watchB") is None


def test_deleting_only_last_segment_removes_owner_audio(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: CLOCK)
    first = _publish(store, segment_id="seg-1")
    _publish(store, segment_id="seg-2")
    audio = _publish_full_audio(store, "watchA")
    vfs = store.build_vfs()
    vfs_path = "/watches/watchA/media/audio.wav"

    assert store.delete_segment("watch", "watchA", first.segment_id)
    assert audio.path.is_file()
    assert vfs.exists(vfs_path)
    assert store.delete_segment("watch", "watchA", "seg-2")
    assert not audio.path.exists()
    assert store.get_operation_audio("watch", "watchA") is None
    assert not vfs.exists(vfs_path)
