"""v3 媒体元数据契约与 v2 兼容读取。"""

from __future__ import annotations

import json

import pytest
from liorium.video.models import (
    VIDEO_METADATA_VERSION,
    AudioEntry,
    FrameEntry,
    OcrTextState,
    ProcessManifest,
    ProcessingMeta,
    SegmentMetadata,
    SegmentRef,
    Timeline,
    VideoEntry,
)


def _metadata() -> SegmentMetadata:
    return SegmentMetadata(
        segment_id="seg-1",
        operation_id="process-1",
        owner_kind="result",
        source="file:///synthetic.mp4",
        profile="generic",
        timeline=Timeline(start_ms=1_000, end_ms=4_000, pts_start_ms=900, pts_end_ms=3_900),
        config={"fingerprint": "abc", "nested": {"kept": True}},
        processing=ProcessingMeta(
            mode="offline",
            analysis_fps=4.0,
            actual_analysis_fps=3.8,
            chunks=2,
            analysis_frames=12,
            pipeline_version="p3.2",
        ),
        media_kind="video",
        video=VideoEntry(
            file="clip.mp4",
            width=1_920,
            height=1_080,
            duration_ms=3_000,
            size_bytes=123_456,
            has_audio=True,
        ),
        audio=AudioEntry(file="audio.wav", duration_ms=3_000, size_bytes=96_000),
        frames=(
            FrameEntry(
                timestamp_ms=1_000,
                file="frames/0000001000.webp",
                width=1_920,
                height=1_080,
                reasons=("poster",),
                full_resolution="full_resolution/0000001000.png",
                full_resolution_bytes=456_789,
            ),
        ),
        process_id="process-1",
    )


def test_v3_media_metadata_json_round_trip_preserves_every_field() -> None:
    assert VIDEO_METADATA_VERSION == 3
    original = _metadata()
    payload = json.loads(json.dumps(original.to_dict(), ensure_ascii=False))
    restored = SegmentMetadata.from_dict(payload)

    assert restored == original
    assert restored.to_dict() == payload
    assert restored.processing.mode == "offline"
    assert restored.video is not None and restored.video.codec == "h264"
    assert restored.audio is not None and restored.audio.file == "audio.wav"
    assert restored.frames[0].full_resolution_bytes == 456_789


def test_v2_segment_dict_defaults_to_image_without_inventing_media() -> None:
    payload = _metadata().to_dict()
    payload["version"] = 2
    payload["processing"]["version"] = 2
    for key in ("media_kind", "video", "audio"):
        payload.pop(key)

    restored = SegmentMetadata.from_dict(payload)

    assert restored.version == 2
    assert restored.processing.version == 2
    assert restored.media_kind == "image"
    assert restored.video is None
    assert restored.audio is None
    assert restored.frames == _metadata().frames


def test_manifest_media_uris_and_nested_refs_round_trip() -> None:
    ref = SegmentRef(
        segment_id="seg-1",
        start_ms=0,
        end_ms=3_000,
        metadata_uri="stream://process-1/seg-1/metadata",
        media_kind="video",
        contact_sheet_uri="stream://process-1/seg-1/contact_sheet.webp",
        summary_uri="stream://process-1/seg-1/summary.md",
        video_uri="stream://process-1/seg-1/clip.mp4",
        audio_uri="stream://process-1/seg-1/audio.wav",
        frames=("stream://process-1/seg-1/frames/0.webp",),
        full_resolution=("stream://process-1/seg-1/full_resolution/0.png",),
    )
    manifest = ProcessManifest(
        process_id="process-1",
        source="file:///synthetic.mp4",
        profile="generic",
        segments=(ref,),
        summary_uri="stream://process-1/summary.md",
        full_audio_uri="stream://process-1/audio.wav",
        created_at="2026-01-01T00:00:00+00:00",
        expires_at="2026-01-01T01:00:00+00:00",
        degraded=("optional",),
        missing=("none",),
    )

    restored = ProcessManifest.from_dict(manifest.to_dict())

    assert restored == manifest
    assert restored.segments[0].video_uri == ref.video_uri
    assert restored.full_audio_uri == "stream://process-1/audio.wav"


def test_invalid_media_kind_is_rejected() -> None:
    payload = _metadata().to_dict()
    payload["media_kind"] = "animation"
    with pytest.raises(ValueError, match="media_kind"):
        SegmentMetadata.from_dict(payload)


def test_ocr_text_state_round_trip_and_legacy_metadata_defaults() -> None:
    state = OcrTextState(
        region_id="r1",
        start_ms=0,
        end_ms=2_700,
        text="完整的一句话",
        bbox=(10, 20, 300, 40),
        confidence=0.91,
        location="画面下部",
    )
    restored = OcrTextState.from_dict(state.to_dict())
    assert restored == state
    assert restored.bbox == (10, 20, 300, 40)

    payload = _metadata().to_dict()
    payload.pop("ocr", None)
    legacy = SegmentMetadata.from_dict(payload)
    assert legacy.ocr == ()
