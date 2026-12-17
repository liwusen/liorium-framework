"""P3 验收补充：跨操作配额、VFS 元数据/原帧路径、staging 不可枚举、单遍/两遍。

现有 ``test_store.py`` / ``test_pipeline.py`` 已覆盖主路径；本文件只补计划 §9 /
§10 / §13-P3 里容易被主路径测试漏掉的顺序与可见性约束。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from liorium.video import (
    FrameEntry,
    ImageEntry,
    OfflineVideoPipeline,
    ProcessingMeta,
    SegmentMetadata,
    SegmentStore,
    Timeline,
    VideoFrame,
    VideoPipeline,
    resolve_config,
)

WEBP = b"RIFF\x20\x00\x00\x00WEBPVP8 "


def _iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=UTC).isoformat()


def _metadata(
    segment_id: str,
    *,
    owner_kind: str,
    owner_id: str,
    created_ms: int = 1_000_000,
    start_ms: int = 0,
    end_ms: int = 1_000,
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
        frames=(FrameEntry(timestamp_ms=start_ms, file="frames/0000000000.webp", width=16, height=9),),
        contact_sheet=ImageEntry(
            file="contact_sheet.webp", width=320, height=180, size_bytes=len(WEBP)
        ),
        summary="summary.md",
        created_at=_iso(created_ms),
        expires_at=_iso(9_000_000),
        expires_at_ms=9_000_000,
        watch_id=owner_id if owner_kind == "watch" else None,
        process_id=owner_id if owner_kind == "result" else None,
    )


def _publish(
    store: SegmentStore,
    *,
    kind: str,
    owner_id: str,
    segment_id: str,
    metadata: SegmentMetadata,
):
    directory = store.staging_segment_dir(owner_id, segment_id)
    (directory / "frames").mkdir(parents=True, exist_ok=True)
    (directory / "contact_sheet.webp").write_bytes(WEBP)
    (directory / "frames" / "0000000000.webp").write_bytes(WEBP)
    (directory / "summary.md").write_text("summary", encoding="utf-8")
    return store.publish(
        owner_id, segment_id, kind=kind, owner_id=owner_id, metadata=metadata
    )


def _dir_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def test_quota_deletes_oldest_across_watch_and_result_operations(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: 1_000.0)
    # watch 的段更旧，result 的段更新；配额只够放最新的一个。
    old = _publish(
        store,
        kind="watch",
        owner_id="watchA",
        segment_id="seg-old",
        metadata=_metadata("seg-old", owner_kind="watch", owner_id="watchA", created_ms=1_000_000),
    )
    new = _publish(
        store,
        kind="result",
        owner_id="processA",
        segment_id="seg-new",
        metadata=_metadata(
            "seg-new",
            owner_kind="result",
            owner_id="processA",
            created_ms=2_000_000,
            start_ms=10_000,
            end_ms=11_000,
        ),
    )
    quota = _dir_bytes(old.directory) + _dir_bytes(new.directory) - 1

    report = store.cleanup(now_ms=1_000_000, quota_bytes=quota)

    assert [(item.kind, item.owner_id, item.segment_id, item.reason) for item in report.deleted] == [
        ("watch", "watchA", "seg-old", "quota")
    ]
    assert not old.directory.exists()
    assert new.directory.is_dir()
    assert store.list_segments("watch", "watchA") == []
    assert [item.segment_id for item in store.list_segments("result", "processA")] == [
        "seg-new"
    ]


def test_vfs_exposes_metadata_and_original_frames_but_not_staging(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: 1_000.0)
    directory = store.staging_segment_dir("watchA", "seg-1")
    (directory / "frames").mkdir(parents=True, exist_ok=True)
    (directory / "contact_sheet.webp").write_bytes(WEBP)
    (directory / "frames" / "0000000000.webp").write_bytes(WEBP)
    (directory / "summary.md").write_text("summary", encoding="utf-8")
    vfs = store.build_vfs()
    assert not vfs.exists("/watches/watchA")

    stored = store.publish(
        "watchA",
        "seg-1",
        kind="watch",
        owner_id="watchA",
        metadata=_metadata("seg-1", owner_kind="watch", owner_id="watchA"),
    )
    # 发布后同一个 VFS 实例立刻看到磁盘（懒惰索引，不重建）。
    base = f"/watches/watchA/segments/{stored.segment_id}"
    assert vfs.exists(base)
    raw = asyncio.run(vfs.read_text(base + "/metadata.json"))
    payload = json.loads(raw)
    assert payload["segment_id"] == "seg-1"
    assert payload["frames"][0]["file"] == "frames/0000000000.webp"

    frame = asyncio.run(vfs.read(base + "/frames/0000000000.webp"))
    assert frame is not None and frame.mime == "image/webp"
    assert frame.data == WEBP
    sheet = asyncio.run(vfs.read(base + "/contact_sheet.webp"))
    assert sheet is not None and sheet.mime == "image/webp"


def test_unpublished_staging_never_appears_in_listings(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream", clock=lambda: 1_000.0)
    directory = store.staging_segment_dir("watchA", "seg-1")
    (directory / "contact_sheet.webp").write_bytes(WEBP)
    (directory / "metadata.json").write_text("{}", encoding="utf-8")

    assert store.list_owners("watch") == []
    assert store.list_segment_ids("watch", "watchA") == []
    assert store.list_segments("watch", "watchA") == []
    assert store.get_segment("watch", "watchA", "seg-1") is None


def _config(**options):
    base = {
        "ocr": {"enabled": False},
        "flow": {"enabled": False},
        "collage": {"max_pixels": 300_000, "target_cell_width": 220},
    }
    for key, value in options.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return resolve_config("generic", base)


def _scene(marker: bool = False) -> np.ndarray:
    image = np.full((90, 160, 3), (110, 110, 110), dtype=np.uint8)
    image[15:40, 15:75] = (225, 225, 225)
    image[55:70, 100:140] = (60, 140, 200)
    image[75:85, 10:50] = (250, 250, 250) if marker else (40, 40, 40)
    return image


def test_realtime_analyzes_each_pushed_frame_once(tmp_path: Path) -> None:
    frames = [VideoFrame(_scene(), index * 500) for index in range(8)]
    pipeline = VideoPipeline(
        _config(), operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    completed = [artifact for frame in frames for artifact in pipeline.push(frame)]
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    processing = completed[0].metadata.processing
    assert processing.mode == "realtime"
    assert processing.analysis_frames == len(frames)
    assert completed[0].metadata.drops.dropped_frames == 0


def test_offline_two_pass_does_not_load_originals_during_analysis(tmp_path: Path) -> None:
    frames = [
        VideoFrame(_scene(marker=index % 3 == 0), index * 500) for index in range(20)
    ]
    loaded: list[int] = []

    def load_frame(timestamp_ms: int) -> VideoFrame | None:
        loaded.append(timestamp_ms)
        return frames[timestamp_ms // 500]

    def analysis_pass():
        for frame in frames:
            # 原图遍必须等分析遍结束；分析期间一次 load_frame 都不能发生。
            assert loaded == []
            yield frame

    pipeline = OfflineVideoPipeline(
        _config(frames={"budget": 4, "min_interval_ms": 0, "min_gain": 0.0}),
        operation_id="processA",
        source="file:///demo.mp4",
        output_root=tmp_path,
    )
    result = pipeline.run(analysis_pass(), load_frame)

    assert result.analysis_frames == len(frames)
    assert result.artifacts
    assert loaded
    assert len(loaded) < len(frames)
    assert set(loaded) <= {frame.timestamp_ms for frame in frames}
    assert all(artifact.metadata.processing.mode == "offline" for artifact in result.artifacts)
