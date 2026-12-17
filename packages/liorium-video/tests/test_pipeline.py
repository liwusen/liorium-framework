"""纯 pipeline 合成帧测试：分段、差异级联、选帧、拼图、声学、降级、两遍离线。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from liorium.video import (
    AudioBlock,
    CollageLayoutError,
    FrameAnalyzer,
    OfflineVideoPipeline,
    OcrLine,
    PipelineCoreError,
    PipelineInputError,
    SegmentStore,
    TesseractOcr,
    VideoFrame,
    VideoPipeline,
    plan_collage_layout,
    resolve_config,
)
from liorium.video.pipeline import (
    AnalysisRecord,
    _record_resets_settle,
    _SegmentState,
    _settle_cut_due,
    _soft_cut_due,
)
from PIL import Image as PILImage


def _solid(color: tuple[int, int, int], width: int = 160, height: int = 90) -> np.ndarray:
    return np.full((height, width, 3), color, dtype=np.uint8)


def _ui_scene(changed: bool = False, *, marker: bool = False) -> np.ndarray:
    image = _solid((110, 110, 110))
    image[15:40, 15:75] = (225, 225, 225)
    image[55:70, 100:140] = (60, 140, 200)
    if changed:
        image[50:60, 100:120] = (0, 0, 210)
    if marker:
        image[75:85, 10:50] = (250, 250, 250)
    else:
        image[75:85, 10:50] = (40, 40, 40)
    return image


def _stripes(shift: int = 0, width: int = 160, height: int = 90) -> np.ndarray:
    image = _solid((25, 25, 25), width, height)
    for x in range(0, width, 10):
        image[:, x : x + 5] = (200, 150, 50)
    image[20:40, 20:60] = (20, 220, 90)
    return np.roll(image, shift, axis=1)


def _moving_panel(step: int, width: int = 160, height: int = 90) -> np.ndarray:
    image = _solid((40, 60, 90), width, height)
    x = 10 + step * 9
    image[30:60, x : x + 22] = (240, 200, 60)
    return image


def _noise(seed: int, width: int = 160, height: int = 90) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 256, (height, width, 3), dtype=np.uint8)


class _FakeCv2:
    """确定性假 cv2：只实现 goodFeaturesToTrack + calcOpticalFlowPyrLK。"""

    TERM_CRITERIA_EPS = 1
    TERM_CRITERIA_COUNT = 2

    def __init__(self, shift: tuple[float, float] = (4.0, 0.0), *, fail: bool = False) -> None:
        self.shift = np.asarray(shift, dtype=np.float32)
        self.fail = fail
        self.feature_calls = 0
        self.flow_calls = 0

    def goodFeaturesToTrack(self, *_args, **_kwargs):
        self.feature_calls += 1
        if self.fail:
            raise RuntimeError("fake cv2 failure")
        return np.asarray(
            [[[10.0 + index * 5.0, 12.0 + index * 3.0]] for index in range(12)],
            dtype=np.float32,
        )

    def calcOpticalFlowPyrLK(self, _prev, _next, points, _next_pts, **_kwargs):
        self.flow_calls += 1
        direction = 1.0 if self.flow_calls % 2 else -1.0
        shifted = np.asarray(points, dtype=np.float32).reshape(-1, 2) + self.shift * direction
        status = np.ones((len(shifted), 1), dtype=np.uint8)
        error = np.zeros((len(shifted), 1), dtype=np.float32)
        return shifted.reshape(-1, 1, 2), status, error


def _config(profile: str = "generic", **options):
    base = {
        "ocr": {"enabled": False},
        "flow": {"enabled": False},
        # 旧用例聚焦其它算法；活动软切由下方默认配置专项测试覆盖。
        "output": {"image_active_max_ms": 120_000},
        "collage": {"max_pixels": 300_000, "target_cell_width": 220},
    }
    for key, value in options.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return resolve_config(profile, base)


def _feed(
    pipeline: VideoPipeline,
    frames: list[VideoFrame],
    *,
    queue_depth: int | None = None,
) -> list:
    completed = []
    for frame in frames:
        completed.extend(pipeline.push(frame, queue_depth=queue_depth))
    return completed


def _frame_sequence(factory, count: int, *, step_ms: int = 500) -> list[VideoFrame]:
    return [VideoFrame(factory(index), index * step_ms) for index in range(count)]


def test_hard_cut_splits_segments_and_writes_files(tmp_path: Path) -> None:
    pipeline = VideoPipeline(
        _config(),
        operation_id="watchA",
        source="camera://0",
        output_root=tmp_path,
    )
    frames = _frame_sequence(
        lambda index: _solid((30, 60, 90)) if index < 10 else _solid((200, 30, 30)), 20
    )
    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    assert len(completed) == 2
    first, second = completed
    assert first.metadata.timeline.start_ms == 0
    assert first.metadata.timeline.end_ms == 4_500
    assert second.metadata.timeline.start_ms == 5_000
    assert second.metadata.timeline.end_ms == 9_500
    assert len(first.metadata.frames) == 1
    assert first.metadata.contact_sheet is None
    assert first.contact_sheet_path is None
    assert (first.directory / "summary.md").is_file()
    for entry in first.metadata.frames:
        assert (first.directory / entry.file).is_file()
        assert entry.full_resolution is not None
        original = first.directory / entry.full_resolution
        assert original.is_file()
        assert original.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert entry.full_resolution_bytes == original.stat().st_size
        with PILImage.open(original) as image:
            assert image.format == "PNG"
            assert image.size == (entry.width, entry.height)
    payload = first.metadata.to_dict()
    assert payload["timeline"]["start_ms"] == 0
    assert payload["processing"]["pipeline_version"]
    assert payload["expires_at_ms"] > 0
    assert all("data" not in frame for frame in payload["frames"])


def test_local_ui_change_is_local_not_global_cut() -> None:
    config = resolve_config(
        "screen", {"ocr": {"enabled": False}, "flow": {"enabled": False}}
    )
    analyzer = FrameAnalyzer(config)
    analyzer.begin_segment(VideoFrame(_ui_scene(), 0))
    record = analyzer.analyze(VideoFrame(_ui_scene(changed=True), 500))

    assert record.global_change is not None and record.global_change < 0.20
    assert record.local_change is not None and record.local_change > 0.30
    assert record.local_area is not None and 0.0 < record.local_area < 0.30
    assert record.changed_regions
    assert record.hard_cut is False


def test_camera_motion_uses_sparse_lk_not_a_hard_cut(tmp_path: Path) -> None:
    config = _config("generic", flow={"enabled": True})
    fake = _FakeCv2(shift=(4.0, 0.0))
    analyzer = FrameAnalyzer(config, cv2_module=fake)
    analyzer.begin_segment(VideoFrame(_stripes(0), 0))
    record = analyzer.analyze(VideoFrame(_stripes(4), 500))
    assert fake.feature_calls >= 1
    assert fake.flow_calls >= 2  # 前向 + 反向校验
    assert record.motion is not None and record.motion.camera_motion is True
    assert record.motion.residual < 0.01
    assert record.hard_cut is False
    assert analyzer.stats.called("flow") == 1
    assert "flow" not in analyzer.stats.disabled

    pipeline = VideoPipeline(
        config,
        operation_id="watchA",
        source="camera://0",
        output_root=tmp_path,
        cv2_module=fake,
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _stripes(index * 2), 24))
    completed.extend(pipeline.finish())
    assert len(completed) == 1
    assert pipeline.stats.called("flow") > 0


def test_flow_missing_cv2_degrades_explicitly_without_phase_fallback(tmp_path: Path) -> None:
    config = _config("generic", flow={"enabled": True})
    analyzer = FrameAnalyzer(config, cv2_module=None)
    analyzer.begin_segment(VideoFrame(_stripes(0), 0))
    record = analyzer.analyze(VideoFrame(_stripes(4), 500))

    assert record.motion is None
    assert analyzer.flow_enabled is False
    assert "flow" in analyzer.stats.disabled
    assert "flow_unavailable" in analyzer.stats.degraded_reasons
    assert "cv2" in analyzer.stats.last_error["flow"]

    pipeline = VideoPipeline(
        config,
        operation_id="watchA",
        source="camera://0",
        output_root=tmp_path,
        cv2_module=None,
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _stripes(index * 2), 8))
    completed.extend(pipeline.finish())
    assert "flow_unavailable" in completed[0].metadata.degraded
    assert "flow" in completed[0].metadata.processing.disabled_stages


def test_flow_runtime_failure_disables_after_three_attempts() -> None:
    config = _config("generic", flow={"enabled": True})
    analyzer = FrameAnalyzer(config, cv2_module=_FakeCv2(fail=True))
    analyzer.begin_segment(VideoFrame(_stripes(0), 0))
    for index in range(1, 5):
        analyzer.analyze(VideoFrame(_stripes(index * 3), index * 500))

    assert analyzer.stats.failures["flow"] >= 3
    assert "flow" in analyzer.stats.disabled
    assert analyzer.flow_enabled is False
    assert analyzer.stats.called("flow") == 3


def test_static_content_across_chunks_publishes_once(tmp_path: Path) -> None:
    pipeline = VideoPipeline(
        _config(),
        operation_id="watchA",
        source="screen://0",
        output_root=tmp_path,
    )
    frames = _frame_sequence(lambda index: _ui_scene(), 60)
    completed = _feed(pipeline, frames)
    assert completed == []
    assert pipeline.segment_count == 0

    completed.extend(pipeline.finish())
    assert len(completed) == 1
    artifact = completed[0]
    assert artifact.metadata.processing.chunks >= 3
    assert artifact.metadata.timeline.end_ms == 29_500
    assert len(artifact.metadata.frames) == 1
    assert pipeline.segment_count == 1


def test_text_only_change_keeps_distinct_text_states(tmp_path: Path) -> None:
    class FakeOcr:
        def __init__(self) -> None:
            self.calls = 0

        def recognize(self, image: np.ndarray) -> str:
            self.calls += 1
            return "alpha" if image[75:85, 10:50].mean() > 100 else "beta"

    ocr = FakeOcr()
    config = resolve_config(
        "screen",
        {
            "flow": {"enabled": False},
            "frames": {"budget": 4, "min_interval_ms": 200},
            "ocr": {"enabled": True, "max_per_segment": 9},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    pipeline = VideoPipeline(
        config,
        operation_id="watchA",
        source="screen://0",
        output_root=tmp_path,
        ocr=ocr,
    )
    markers = [False, False, True, True, False, False, True, True]
    completed = _feed(
        pipeline,
        [
            VideoFrame(_ui_scene(marker=marker), index * 500)
            for index, marker in enumerate(markers)
        ],
    )
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert ocr.calls >= 2
    # 默认不为字幕变化生成多张重复图片；文字状态写入 OCR 时间轴。
    assert len(completed[0].metadata.frames) == 1
    texts = [state.text for state in completed[0].metadata.ocr]
    assert "alpha" in texts
    assert "beta" in texts
    summary = (tmp_path / completed[0].segment_id / "summary.md").read_text(encoding="utf-8")
    assert "alpha" in summary
    assert "beta" in summary
    assert pipeline.stats.called("ocr") >= 2


def test_frame_budget_and_time_coverage(tmp_path: Path) -> None:
    config = _config(
        "generic",
        frames={"budget": 3, "min_interval_ms": 0, "min_gain": 0.0},
        ocr={"enabled": False},
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _moving_panel(index), 14))
    completed.extend(pipeline.finish())
    assert len(completed) == 1
    frames = completed[0].metadata.frames
    assert 1 <= len(frames) <= 3
    timestamps = [frame.timestamp_ms for frame in frames]
    assert min(timestamps) == 0
    # 末尾若与已选帧只是慢速移动的重复，允许落在 6.0s。
    assert max(timestamps) in (6_000, 6_500)


def test_collage_shrinks_frames_instead_of_cells(tmp_path: Path) -> None:
    config = _config(
        "generic",
        frames={
            "budget": 9,
            "min_interval_ms": 0,
            "min_gain": 0.0,
            "near_duplicate_distance": 0.0,
        },
        collage={
            "max_pixels": 100_000,
            "target_cell_width": 640,
            "min_cell_width": 160,
            "min_cell_height": 90,
        },
    )
    pure = plan_collage_layout(9, 160 / 90, config.options.collage)
    assert pure.frame_count < 9
    assert pure.cell_width >= config.options.collage.min_cell_width
    assert pure.cell_height >= (
        config.options.collage.min_cell_height + config.options.collage.label_height
    )
    assert pure.pixels <= config.options.collage.max_pixels

    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _moving_panel(index), 14))
    completed.extend(pipeline.finish())
    artifact = completed[0]
    assert len(artifact.metadata.frames) <= pure.frame_count
    assert artifact.metadata.contact_sheet is not None
    sheet = artifact.metadata.contact_sheet
    assert sheet.width * sheet.height <= config.options.collage.max_pixels
    assert artifact.contact_sheet_path is not None and artifact.contact_sheet_path.is_file()


def test_plan_collage_layout_fails_when_one_cell_cannot_fit() -> None:
    # 超宽画幅把最小格宽抬到 900px，20k 画布连一格都放不下：不缩小格子，直接报错。
    config = resolve_config(
        "generic",
        {
            "collage": {
                "max_pixels": 20_000,
                "target_cell_width": 640,
                "min_cell_width": 160,
                "min_cell_height": 90,
            }
        },
    )
    with pytest.raises(CollageLayoutError):
        plan_collage_layout(4, 10.0, config.options.collage)


def test_disabled_stages_compute_nothing() -> None:
    config = resolve_config(
        "generic",
        {
            "flow": {"enabled": False},
            "ocr": {"enabled": False},
            "global_change": {"enabled": False},
            "local_change": {"enabled": False},
        },
    )
    analyzer = FrameAnalyzer(config)
    analyzer.begin_segment(VideoFrame(_stripes(0), 0))
    record = analyzer.analyze(VideoFrame(_noise(1), 500))
    assert record.global_change is None
    assert record.local_change is None
    assert record.motion is None
    assert record.text is None
    assert record.hard_cut is False
    assert analyzer.stats.calls == {}


def test_optional_ocr_failure_disables_stage_but_keeps_pipeline(tmp_path: Path) -> None:
    class BrokenOcr:
        def recognize(self, image: np.ndarray) -> str:
            raise RuntimeError("tesseract missing")

    config = _config(
        "screen",
        flow={"enabled": False},
        ocr={"enabled": True, "max_per_segment": 9},
        frames={"budget": 4, "min_interval_ms": 0},
    )
    pipeline = VideoPipeline(
        config,
        operation_id="watchA",
        source="screen://0",
        output_root=tmp_path,
        ocr=BrokenOcr(),
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _moving_panel(index), 10))
    completed.extend(pipeline.finish())
    assert "ocr" in pipeline.stats.disabled
    assert pipeline.stats.failures["ocr"] >= 3
    assert len(completed) == 1


def test_overload_degrades_and_records_reasons(tmp_path: Path) -> None:
    config = _config(
        "generic",
        flow={"enabled": True},
        ocr={"enabled": True},
        frames={"budget": 8},
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    completed = _feed(
        pipeline,
        _frame_sequence(lambda index: _moving_panel(index), 5),
        queue_depth=64,
    )
    completed.extend(pipeline.finish())

    assert pipeline.effective_analysis_fps == pytest.approx(2.0)
    assert pipeline.effective_frame_budget == 4
    assert pipeline.analyzer.flow_enabled is False
    assert pipeline.analyzer.ocr_enabled is False
    assert pipeline.dropped_frames == 0
    assert "overload:analysis_fps" in completed[0].metadata.degraded
    assert "overload:flow_disabled" in completed[0].metadata.processing.degraded_reasons


def test_overload_queue_overflow_drops_frames_and_counts_them(tmp_path: Path) -> None:
    config = _config("generic")
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    pipeline.push(VideoFrame(_moving_panel(0), 0), queue_depth=0)
    pipeline.push(
        VideoFrame(_moving_panel(1), 500),
        queue_depth=config.policy.max_queue_items + 1,
    )
    assert pipeline.dropped_frames == 1
    completed = pipeline.finish()
    assert completed[0].metadata.drops.dropped_frames == 1


def test_audio_gap_is_recorded_not_hidden(tmp_path: Path) -> None:
    config = _config("generic", asr={"enabled": True})
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    for index in range(4):
        pipeline.push(VideoFrame(_ui_scene(), index * 500))
    pipeline.push_audio(
        AudioBlock(
            np.zeros(16_000, dtype=np.float32), start_ms=0, end_ms=1_000, sample_rate=16_000
        )
    )
    pipeline.push_audio(
        AudioBlock(
            np.zeros(8_000, dtype=np.float32),
            start_ms=1_500,
            end_ms=2_000,
            sample_rate=16_000,
        )
    )
    completed = pipeline.finish()
    assert completed[0].metadata.drops.audio_gap_ms == 500
    assert "audio_gap" in completed[0].metadata.missing


def test_auto_degrade_can_be_disabled(tmp_path: Path) -> None:
    config = _config(
        "generic", auto_degrade=False, ocr={"enabled": True}, flow={"enabled": True}
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    pipeline.push(VideoFrame(_moving_panel(0), 0), queue_depth=64)
    assert pipeline.effective_analysis_fps == 4.0
    assert pipeline.effective_frame_budget == 6
    assert pipeline.analyzer.flow_enabled is True
    assert pipeline.analyzer.ocr_enabled is True


def test_acoustics_and_asr_slots(tmp_path: Path) -> None:
    config = _config(
        "generic",
        asr={"enabled": True},
        acoustics={"enabled": True, "long_silence_ms": 500},
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    for index in range(4):
        pipeline.push(VideoFrame(_ui_scene(), index * 500))

    sample_rate = 16_000
    silence = np.zeros(sample_rate, dtype=np.float32)
    tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(sample_rate) / sample_rate)).astype(
        np.float32
    )
    pipeline.push_audio(
        AudioBlock(
            np.concatenate([silence, tone]),
            start_ms=0,
            end_ms=2_000,
            sample_rate=sample_rate,
        )
    )
    completed = pipeline.finish()
    assert len(completed) == 1
    acoustics = completed[0].metadata.acoustics
    assert acoustics.enabled is True
    assert acoustics.sample_rate == sample_rate
    assert acoustics.duration_ms == 2_000
    assert acoustics.speech_ratio == pytest.approx(0.5, abs=0.08)
    assert acoustics.silence_ratio == pytest.approx(0.5, abs=0.08)
    assert acoustics.spectral_centroid_hz is not None
    assert 300 < acoustics.spectral_centroid_hz < 600
    assert acoustics.onset_count >= 1
    assert any(event.kind == "speech" for event in acoustics.events)
    assert any(event.kind == "long_silence" for event in acoustics.events)
    assert [(slot.start_ms, slot.end_ms, slot.status) for slot in completed[0].metadata.asr] == [
        (0, 2_000, "pending")
    ]


def test_disabled_acoustics_and_asr_compute_nothing(tmp_path: Path) -> None:
    config = _config(
        "generic",
        acoustics={"enabled": False},
        asr={"enabled": False},
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    pipeline.push(VideoFrame(_ui_scene(), 0))
    pipeline.push_audio(
        AudioBlock(np.zeros(1_600, dtype=np.float32), start_ms=0, end_ms=100, sample_rate=16_000)
    )
    completed = pipeline.finish()
    assert completed[0].metadata.acoustics.enabled is False
    assert completed[0].metadata.acoustics.speech_ms == 0
    assert completed[0].metadata.asr == ()
    assert "asr_disabled" in completed[0].metadata.missing


def test_continuous_change_is_bounded_by_logical_segment_max(tmp_path: Path) -> None:
    config = _config(
        "generic",
        segment={"max_ms": 4_000, "chunk_max_ms": 2_000, "chunk_min_ms": 500},
        frames={"budget": 6, "min_interval_ms": 0, "min_gain": 0.0},
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _moving_panel(index), 20))
    completed.extend(pipeline.finish())

    assert len(completed) >= 2
    for artifact in completed:
        duration = artifact.metadata.timeline.duration_ms
        assert 0 < duration <= config.options.segment.max_ms + 500
    assert completed[0].metadata.timeline.start_ms == 0
    assert completed[1].metadata.timeline.start_ms > completed[0].metadata.timeline.end_ms


def test_static_content_crosses_max_without_republish(tmp_path: Path) -> None:
    config = _config(
        "generic",
        segment={"max_ms": 4_000, "chunk_max_ms": 2_000, "chunk_min_ms": 500},
    )
    pipeline = VideoPipeline(
        config, operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    completed = _feed(pipeline, _frame_sequence(lambda index: _ui_scene(), 20))
    assert completed == []
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    artifact = completed[0]
    assert artifact.metadata.timeline.duration_ms > config.options.segment.max_ms
    assert artifact.metadata.processing.chunks >= 3
    assert len(artifact.metadata.frames) == 1


def test_offline_two_pass_uses_seek_loader(tmp_path: Path) -> None:
    config = _config(
        "generic",
        frames={"budget": 4, "min_interval_ms": 0, "min_gain": 0.0},
    )
    frames = [
        VideoFrame(_ui_scene(marker=index % 3 == 0), index * 500) for index in range(20)
    ]
    loaded: list[int] = []

    def load(timestamp_ms: int) -> VideoFrame | None:
        loaded.append(timestamp_ms)
        return frames[timestamp_ms // 500]

    pipeline = OfflineVideoPipeline(
        config, operation_id="processA", source="file:///demo.mp4", output_root=tmp_path
    )
    result = pipeline.run(frames, load)

    assert result.artifacts
    assert result.analysis_frames == 20
    assert 0 < len(loaded) < len(frames)
    assert all(artifact.metadata.processing.mode == "offline" for artifact in result.artifacts)
    assert all(artifact.metadata.process_id == "processA" for artifact in result.artifacts)
    assert all(
        artifact.contact_sheet_path is not None
        for artifact in result.artifacts
        if len(artifact.metadata.frames) > 1
    )
    assert all(
        artifact.contact_sheet_path is None
        for artifact in result.artifacts
        if len(artifact.metadata.frames) == 1
    )


def test_invalid_input_and_empty_finish(tmp_path: Path) -> None:
    pipeline = VideoPipeline(
        _config(), operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    pipeline.push(VideoFrame(_ui_scene(), 1_000))
    with pytest.raises(PipelineInputError):
        pipeline.push(VideoFrame(_ui_scene(), 500))
    with pytest.raises(PipelineInputError):
        pipeline.push(VideoFrame(np.zeros((2, 2, 3), dtype=np.uint8), 1_500))

    empty = VideoPipeline(
        _config(), operation_id="watchB", source="camera://0", output_root=tmp_path / "b"
    )
    with pytest.raises(PipelineCoreError):
        empty.finish()


def test_cancel_does_not_publish(tmp_path: Path) -> None:
    pipeline = VideoPipeline(
        _config(), operation_id="watchA", source="camera://0", output_root=tmp_path
    )
    _feed(pipeline, _frame_sequence(lambda index: _moving_panel(index), 4))
    pipeline.cancel()
    assert pipeline.finish() == []
    assert pipeline.segment_count == 0


def test_pipeline_artifact_publishes_through_store(tmp_path: Path) -> None:
    store = SegmentStore(tmp_path / "stream")
    operation = "watchA"
    pipeline = VideoPipeline(
        _config(),
        operation_id=operation,
        source="camera://0",
        output_root=store.staging_root(operation),
    )
    _feed(pipeline, _frame_sequence(lambda index: _ui_scene(), 4))
    artifact = pipeline.finish()[0]

    stored = store.publish(
        operation,
        artifact.segment_id,
        kind="watch",
        owner_id=operation,
        metadata=artifact.metadata,
    )
    assert stored.directory.is_dir()
    assert [item.segment_id for item in store.list_segments("watch", operation)] == [
        artifact.segment_id
    ]
    assert not (store.root / ".staging" / operation).exists()


def _subtitle_scene(variant: int = 0) -> np.ndarray:
    image = _solid((45, 50, 55))
    image[8:26, 12:90] = (190, 190, 190)
    image[68:80, 18:142] = (235, 235, 235)
    for x in range(24 + variant, 132, 9):
        image[69:79, x : x + 4] = (20, 20, 20)
    return image


def test_subtitle_change_is_not_a_hard_cut() -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {"enabled": False},
            "flow": {"enabled": False},
            "global_change": {"absolute_threshold": 0.02, "adaptive": False},
        },
    )
    analyzer = FrameAnalyzer(config)
    analyzer.begin_segment(VideoFrame(_subtitle_scene(0), 0))
    record = analyzer.analyze(VideoFrame(_subtitle_scene(1), 500))

    assert record.scene_change is not None
    assert record.scene_area is not None and record.scene_area < 0.35
    assert record.hard_cut is False


def test_subtitle_only_changes_stay_in_one_segment(tmp_path: Path) -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {"enabled": False},
            "flow": {"enabled": False},
            "global_change": {"absolute_threshold": 0.02, "adaptive": False},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    pipeline = VideoPipeline(
        config,
        operation_id="subtitle",
        source="screen://0",
        output_root=tmp_path,
    )
    completed = _feed(
        pipeline,
        [VideoFrame(_subtitle_scene(index % 4), index * 500) for index in range(20)],
    )
    completed.extend(pipeline.finish())
    assert len(completed) == 1
    assert len(completed[0].metadata.frames) == 1


def test_visual_changes_outside_subtitle_band_stay_separate(tmp_path: Path) -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {"enabled": False},
            "flow": {"enabled": False},
            "global_change": {"absolute_threshold": 0.02, "adaptive": False},
            "frames": {"budget": 6, "min_interval_ms": 0},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    pipeline = VideoPipeline(
        config,
        operation_id="visual",
        source="screen://0",
        output_root=tmp_path,
    )
    frames = []
    for index in range(5):
        image = _subtitle_scene(index)
        # 新物体出现在字幕带上方，必须保留为独立代表帧。
        image[24:42, 20 + index * 28 : 48 + index * 28] = (240, 120, 20)
        frames.append(VideoFrame(image, index * 1_000))
    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    # 活动比例达标后可在 image_active_max_ms 处软切；跨段仍保留每个变化帧，
    # 不能把字幕带外的真实变化并进同一张代表图。
    timestamps = sorted(
        entry.timestamp_ms
        for artifact in completed
        for entry in artifact.metadata.frames
    )
    assert {0, 1_000, 2_000, 3_000, 4_000} <= set(timestamps)


def test_hard_cut_waits_for_segment_min_ms(tmp_path: Path) -> None:
    config = _config(
        "generic",
        segment={"min_ms": 3_000},
        global_change={"absolute_threshold": 0.05, "adaptive": False},
    )
    pipeline = VideoPipeline(
        config,
        operation_id="rapid",
        source="camera://0",
        output_root=tmp_path,
    )
    colors = [(30, 60, 90), (200, 30, 30)]
    completed = _feed(
        pipeline,
        [
            VideoFrame(_solid(colors[(index // 1) % 2]), index * 500)
            for index in range(14)
        ],
    )
    completed.extend(pipeline.finish())
    starts = [item.metadata.timeline.start_ms for item in completed]
    assert len(starts) >= 2
    assert all(
        later - earlier >= 3_000
        for earlier, later in zip(starts, starts[1:], strict=False)
    )


def test_offline_frame_budget_is_operation_wide(tmp_path: Path) -> None:
    config = _config(
        "generic",
        segment={"min_ms": 2_000, "max_ms": 15_000},
        frames={"budget": 6, "max_total": 4, "per_minute": 1_000},
        global_change={"absolute_threshold": 0.05, "adaptive": False},
    )
    colors = [(30, 60, 90), (200, 30, 30), (30, 160, 90), (30, 60, 220)]
    frames = [
        VideoFrame(_solid(colors[index % len(colors)]), index * 1_000)
        for index in range(8)
    ]

    def load(timestamp_ms: int) -> VideoFrame:
        return frames[timestamp_ms // 1_000]

    pipeline = OfflineVideoPipeline(
        config,
        operation_id="budget",
        source="file:///budget.mp4",
        output_root=tmp_path,
    )
    result = pipeline.run(frames, load)
    total = sum(len(item.metadata.frames) for item in result.artifacts)
    assert total <= 4


def test_offline_segments_are_contiguous(tmp_path: Path) -> None:
    config = _config(
        "generic",
        segment={"min_ms": 1_000, "max_ms": 5_000, "chunk_max_ms": 5_000},
        global_change={"absolute_threshold": 0.05, "adaptive": False},
    )
    colors = [(30, 60, 90), (200, 30, 30), (30, 160, 90), (30, 60, 220)]
    frames = [
        VideoFrame(_solid(colors[index % len(colors)]), index * 1_000)
        for index in range(6)
    ]

    def load(timestamp_ms: int) -> VideoFrame:
        return frames[timestamp_ms // 1_000]

    result = OfflineVideoPipeline(
        config,
        operation_id="contiguous",
        source="file:///contiguous.mp4",
        output_root=tmp_path,
    ).run(frames, load, duration_ms=6_000)

    assert len(result.artifacts) >= 2
    timelines = [item.metadata.timeline for item in result.artifacts]
    assert timelines[0].start_ms == 0
    assert timelines[-1].end_ms == 6_000
    for previous, following in zip(timelines, timelines[1:], strict=False):
        assert previous.end_ms == following.start_ms


def test_collage_uses_square_grid_and_caps_six_frames() -> None:
    config = _config("generic")
    for count in (3, 4, 6, 8):
        layout = plan_collage_layout(count, 16 / 9, config.options.collage)
        assert layout.frame_count <= 6
        assert layout.columns * layout.rows <= 6
        ratio = layout.canvas_width / layout.canvas_height
        assert max(ratio, 1.0 / ratio) <= 1.5

    six = plan_collage_layout(6, 16 / 9, config.options.collage)
    assert six.frame_count == 6
    assert (six.columns, six.rows) == (3, 2)

    two = plan_collage_layout(2, 16 / 9, config.options.collage)
    assert (two.columns, two.rows) == (2, 1)


def _wide_subtitle_scene(variant: int = 0) -> np.ndarray:
    image = _solid((45, 50, 55))
    image[8:26, 12:90] = (190, 190, 190)
    image[45:90, 6:154] = (235, 235, 235)
    for x in range(10 + variant, 150, 8):
        image[47:88, x : x + 5] = (15, 15, 15)
    return image


def test_wide_two_line_subtitle_is_not_a_hard_cut() -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {"enabled": False},
            "flow": {"enabled": False},
            "global_change": {"absolute_threshold": 0.02, "adaptive": False},
        },
    )
    analyzer = FrameAnalyzer(config)
    analyzer.begin_segment(VideoFrame(_wide_subtitle_scene(0), 0))
    record = analyzer.analyze(VideoFrame(_wide_subtitle_scene(1), 500))

    assert record.scene_area is not None and record.scene_area >= 0.35
    assert record.hard_cut is False


def test_tesseract_missing_chinese_language_is_explicit(monkeypatch) -> None:
    class FakePytesseract:
        @staticmethod
        def get_languages(config=""):
            return ["eng"]

        @staticmethod
        def image_to_string(*_args, **_kwargs):
            raise AssertionError("缺少语言包时不应调用识别")

    monkeypatch.setitem(__import__("sys").modules, "pytesseract", FakePytesseract)
    with pytest.raises(RuntimeError, match="chi_sim"):
        TesseractOcr(("chi_sim", "eng")).recognize(_solid((0, 0, 0)))


def test_offline_second_pass_uses_single_frame_iterator(tmp_path: Path) -> None:
    config = _config("generic", analysis_fps=1, frames={"budget": 4})
    frames = [
        VideoFrame(_solid((index * 30, 50, 80)), index * 1_000)
        for index in range(8)
    ]

    def fail_load(_timestamp: int) -> VideoFrame:
        raise AssertionError("单次第二遍不应回退到逐时间戳 load_frame")

    pipeline = OfflineVideoPipeline(
        config,
        operation_id="iterator",
        source="file:///iterator.mp4",
        output_root=tmp_path,
    )
    result = pipeline.run(frames, fail_load, iter_frames=lambda: iter(frames))
    assert result.artifacts


def test_settle_cut_waits_for_quiet_window(tmp_path: Path) -> None:
    config = resolve_config(
        "screen",
        {
            "flow": {"enabled": False},
            "segment": {"settle_ms": 800, "min_ms": 0},
        },
    )
    pipeline = VideoPipeline(
        config,
        operation_id="watchA",
        source="screen://0",
        output_root=tmp_path,
    )
    pipeline.push(VideoFrame(_ui_scene(), 0))
    state = pipeline._state
    assert state is not None
    state.has_change = True
    state.last_change_ms = 0

    quiet = AnalysisRecord(timestamp_ms=900)
    assert not _settle_cut_due(config.options, state, quiet, 500)
    assert _settle_cut_due(config.options, state, quiet, 900)


def test_typewriter_option_controls_text_settle() -> None:
    enabled = resolve_config(
        "screen",
        {"segment": {"typewriter": True}, "flow": {"enabled": False}},
    )
    disabled = resolve_config(
        "screen",
        {"segment": {"typewriter": False}, "flow": {"enabled": False}},
    )
    text_only = AnalysisRecord(timestamp_ms=500, text_change=0.8)

    assert _record_resets_settle(text_only, enabled.options)
    assert not _record_resets_settle(text_only, disabled.options)


def _three_activity_rounds() -> list[VideoFrame]:
    frames: list[VideoFrame] = []
    for _round in range(3):
        for index in range(10):
            frames.append(VideoFrame(_moving_panel(index + 1), len(frames) * 500))
        for _index in range(10):
            frames.append(VideoFrame(_moving_panel(0), len(frames) * 500))
    return frames


def test_mixed_three_activity_rounds_cut_on_start_and_end(tmp_path: Path) -> None:
    config = _config(
        "generic",
        output={"mode": "mixed", "mixed_min_activity_ratio": 0.20},
        segment={"min_ms": 0, "max_ms": 120_000},
    )
    pipeline = VideoPipeline(
        config, operation_id="rounds", source="camera://0", output_root=tmp_path
    )
    completed = _feed(pipeline, _three_activity_rounds())
    completed.extend(pipeline.finish())

    kinds = [artifact.metadata.media_kind for artifact in completed]
    assert kinds.count("video") == 3
    assert kinds.count("image") >= 3
    for artifact in completed:
        metadata = artifact.metadata
        assert metadata.version == 3
        assert metadata.video is None and metadata.audio is None
        assert metadata.frames  # poster/代表帧在媒体生成前仍然保留
        assert not (artifact.directory / "clip.mp4").exists()
        assert not (artifact.directory / "audio.wav").exists()


def test_default_image_mode_soft_sustained_activity_but_not_static(tmp_path: Path) -> None:
    config = resolve_config(
        "generic",
        {
            "ocr": {"enabled": False},
            "flow": {"enabled": False},
            "segment": {"min_ms": 0, "max_ms": 120_000},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    moving = VideoPipeline(
        config, operation_id="moving", source="camera://0", output_root=tmp_path / "moving"
    )
    completed = _feed(moving, _frame_sequence(lambda index: _moving_panel(index % 12), 22))
    completed.extend(moving.finish())
    assert len(completed) >= 3
    assert all(artifact.metadata.media_kind == "image" for artifact in completed)
    assert all(artifact.metadata.video is None for artifact in completed)

    static = VideoPipeline(
        config, operation_id="static", source="camera://0", output_root=tmp_path / "static"
    )
    static_completed = _feed(static, _frame_sequence(lambda _index: _moving_panel(0), 22))
    static_completed.extend(static.finish())
    assert len(static_completed) == 1
    assert static_completed[0].metadata.timeline.end_ms == 10_500


def test_mixed_subtitles_never_cut_or_become_video(tmp_path: Path) -> None:
    config = _config(
        "screen",
        output={
            "mode": "mixed",
            "mixed_min_duration_ms": 0,
            "mixed_min_activity_ratio": 0.0,
        },
        segment={"min_ms": 0, "settle_ms": 0},
    )
    pipeline = VideoPipeline(
        config, operation_id="subtitle-mixed", source="screen://0", output_root=tmp_path
    )
    completed = _feed(
        pipeline,
        [VideoFrame(_subtitle_scene(index % 4), index * 500) for index in range(20)],
    )
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert completed[0].metadata.media_kind == "image"
    assert len(completed[0].metadata.frames) == 1


def test_mixed_small_mouse_activity_is_filtered(tmp_path: Path) -> None:
    config = _config(
        "generic",
        output={"mode": "mixed", "mixed_min_duration_ms": 0},
        segment={"min_ms": 0},
    )
    frames = []
    for index in range(20):
        slide = _ui_scene()
        x = 12 + (index % 5) * 6
        slide[42:46, x : x + 4] = (255, 255, 255)
        frames.append(VideoFrame(slide, index * 500))
    pipeline = VideoPipeline(
        config, operation_id="pointer", source="screen://0", output_root=tmp_path
    )
    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert completed[0].metadata.media_kind == "image"


def test_typewriter_retains_complete_stable_text_frame(tmp_path: Path) -> None:
    class ProgressiveOcr:
        def __init__(self) -> None:
            self.text = ""

        def recognize(self, _image: np.ndarray) -> str:
            self.text += "A"
            return self.text

    config = _config("screen", ocr={"enabled": True, "max_per_segment": 9})
    ocr = ProgressiveOcr()
    pipeline = VideoPipeline(
        config,
        operation_id="typewriter",
        source="screen://0",
        output_root=tmp_path,
        ocr=ocr,
    )
    completed = _feed(
        pipeline,
        [VideoFrame(_subtitle_scene(index), index * 500) for index in range(8)],
    )
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert len(completed[0].metadata.frames) == 1
    assert completed[0].metadata.frames[0].timestamp_ms == 3_500
    assert completed[0].metadata.contact_sheet is None


def test_wide_subtitle_configuration_merges_without_visualizing_text(tmp_path: Path) -> None:
    config = _config(
        "screen",
        output={"mode": "mixed", "mixed_min_duration_ms": 0},
        segment={"min_ms": 0, "settle_ms": 0, "typewriter": False},
        frames={"subtitle_band": 0.55},
    )
    pipeline = VideoPipeline(
        config, operation_id="wide-subtitles", source="screen://0", output_root=tmp_path
    )
    completed = _feed(
        pipeline,
        [VideoFrame(_wide_subtitle_scene(index % 4), index * 500) for index in range(12)],
    )
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert completed[0].metadata.media_kind == "image"
    assert len(completed[0].metadata.frames) == 1


def _visual_records(
    start_ms: int, count: int, active: set[int], *, step_ms: int = 250
) -> list[AnalysisRecord]:
    return [
        AnalysisRecord(
            timestamp_ms=start_ms + index * step_ms,
            visual_change=0.5 if index in active else 0.0,
            visual_area=0.3 if index in active else 0.0,
        )
        for index in range(count)
    ]


def _synthetic_state(records: list[AnalysisRecord], start_ms: int) -> _SegmentState:
    step_ms = 250
    return _SegmentState(
        segment_id=f"seg-{start_ms:010d}",
        start_ms=start_ms,
        end_ms=start_ms + len(records) * step_ms,
        start_wall_ms=None,
        end_wall_ms=None,
        pts_start_ms=None,
        pts_end_ms=None,
        records=records,
    )


def test_offline_frame_budget_requires_sustained_activity(tmp_path: Path) -> None:
    config = _config(
        "generic",
        frames={"budget": 6, "per_minute": 60, "max_total": 32},
    )
    pipeline = OfflineVideoPipeline(
        config,
        operation_id="budget-gate",
        source="file:///synthetic.mp4",
        output_root=tmp_path,
    )
    # 静态段里只有一次转场/挥手；其余帧完全静止。
    transient = _synthetic_state(_visual_records(0, 40, {20}), 0)
    # 持续活动段：绝大多数帧都有真实画面变化。
    sustained = _synthetic_state(_visual_records(10_000, 40, set(range(40))), 10_000)

    budgets = pipeline._allocate_frame_budgets([transient, sustained])

    assert budgets[id(transient)] == 1
    assert budgets[id(sustained)] > 1
    assert budgets[id(sustained)] <= min(
        config.options.frames.budget, config.options.collage.max_frames
    )
    assert sum(budgets.values()) <= config.options.frames.max_total


def test_image_soft_cut_counts_intermittent_activity_across_long_silence(
    tmp_path: Path,
) -> None:
    config = resolve_config(
        "generic",
        {
            "ocr": {"enabled": False},
            "flow": {"enabled": False},
            "analysis_fps": 2,
            "segment": {
                "min_ms": 0,
                "max_ms": 120_000,
                "cut_on_activity_start": False,
            },
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    # 每两帧才移动一次，活动之间的静音约 1s，远长于旧的 800ms 复位窗口。
    frames = [
        VideoFrame(_moving_panel(index // 2 + 1), index * 1_000) for index in range(22)
    ]
    pipeline = VideoPipeline(
        config, operation_id="intermittent", source="camera://0", output_root=tmp_path
    )

    completed = _feed(pipeline, frames)
    assert completed, "累计活动帧比例达标后，长静音间歇也应软切"
    assert completed[0].metadata.media_kind == "image"
    assert completed[0].metadata.timeline.start_ms == 0
    assert completed[0].metadata.timeline.end_ms < frames[-1].timestamp_ms

    completed.extend(pipeline.finish())
    assert completed[0].metadata.timeline.end_ms <= completed[1].metadata.timeline.start_ms


def test_image_static_activity_ratio_does_not_soft_cut() -> None:
    config = _config(
        "generic",
        output={"image_active_max_ms": 3_000},
        segment={"min_ms": 0, "max_ms": 120_000},
    )
    # 20 帧里只有 1 帧活动：比例远低于 mixed_min_activity_ratio，长静态不按活动软切。
    state = _synthetic_state(_visual_records(0, 20, {10}), 0)
    state.has_change = True
    state.analysis_frames = 20
    state.visual_activity_frames = 1

    quiet = AnalysisRecord(timestamp_ms=10_000)

    assert not _soft_cut_due(
        config.options, state, quiet, 10_000, audio_quiet=True
    )
    # 同样时长下持续活动比例达标时仍应软切。
    state.visual_activity_frames = 8
    assert _soft_cut_due(config.options, state, quiet, 10_000, audio_quiet=True)


def _panel_subtitle_scene(step: int, caption: int) -> np.ndarray:
    image = _moving_panel(step)
    # 字幕在底部字幕带内变化，不参与画面活动；活动块在字幕带外移动。
    image[78:86, 10:150] = (210, 210, 210)
    for x in range(14 + (caption % 4) * 5, 140, 11):
        image[79:85, x : x + 4] = (15, 15, 15)
    return image


def test_mixed_activity_start_cuts_with_positive_settle(tmp_path: Path) -> None:
    config = _config(
        "generic",
        output={"mode": "mixed", "mixed_min_duration_ms": 0},
        segment={"min_ms": 0, "max_ms": 120_000, "settle_ms": 800},
    )
    frames = []
    for index in range(18):
        step = 0 if index < 8 else index - 7
        frames.append(VideoFrame(_panel_subtitle_scene(step, index), index * 500))
    pipeline = VideoPipeline(
        config, operation_id="settle-start", source="camera://0", output_root=tmp_path
    )

    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    kinds = [artifact.metadata.media_kind for artifact in completed]
    assert kinds[0] == "image"
    assert "video" in kinds
    video = next(artifact for artifact in completed if artifact.metadata.media_kind == "video")
    assert video.metadata.timeline.start_ms >= completed[0].metadata.timeline.end_ms
    assert video.metadata.timeline.start_ms > 0


def test_offline_soft_cut_at_min_ms_keeps_bounded_segment(tmp_path: Path) -> None:
    config = _config(
        "generic",
        analysis_fps=2,
        output={"image_active_max_ms": 3_000},
        segment={
            "min_ms": 3_000,
            "max_ms": 120_000,
            "settle_ms": 0,
            "cut_on_activity_start": False,
        },
    )
    frames = [
        VideoFrame(_moving_panel(index % 12 + 1), index * 500) for index in range(20)
    ]
    pipeline = OfflineVideoPipeline(
        config,
        operation_id="soft-min",
        source="file:///synthetic.mp4",
        output_root=tmp_path,
    )

    result = pipeline.run(
        frames,
        lambda timestamp_ms: frames[timestamp_ms // 500],
        iter_frames=lambda: iter(frames),
        duration_ms=frames[-1].timestamp_ms,
    )

    boundaries = [
        (artifact.metadata.timeline.start_ms, artifact.metadata.timeline.end_ms)
        for artifact in result.artifacts
    ]
    # soft-cut 在 touch 触发帧前 close，先归一化边界后该段正好等于 min_ms，
    # 不应被当作短碎片并入后续段。
    assert boundaries[0] == (0, 3_000)
    assert len(boundaries) >= 2
    assert all(
        end - start >= config.options.segment.min_ms for start, end in boundaries
    )


class _IncrementingOcr:
    """每帧返回更长的文本，模拟持续变化的字幕/打字机。"""

    def __init__(self) -> None:
        self.text = ""

    def recognize(self, _image: np.ndarray) -> str:
        self.text += "A"
        return self.text


def test_mixed_dynamic_static_dynamic_splits_bounded_videos(tmp_path: Path) -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {"enabled": True, "min_change": 0.0, "max_per_segment": 64},
            "flow": {"enabled": False},
            "output": {
                "mode": "mixed",
                "mixed_min_duration_ms": 0,
                "mixed_min_activity_ratio": 0.2,
                "image_active_max_ms": 3_000,
            },
            "segment": {"min_ms": 0, "max_ms": 120_000, "settle_ms": 800},
            "frames": {"budget": 6, "min_interval_ms": 0},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    frames: list[VideoFrame] = []
    caption = 0

    def add(step: int) -> None:
        nonlocal caption
        frames.append(
            VideoFrame(_panel_subtitle_scene(step, caption), len(frames) * 500)
        )
        caption += 1

    for _ in range(8):
        add(0)  # 静态/字幕
    for step in range(1, 13):
        add(step)  # 持续动态
    for _ in range(12):
        add(12)  # 长静态（字幕仍在变，阻断 activity-end）
    for step in range(13, 25):
        add(step)  # 再次持续动态

    pipeline = VideoPipeline(
        config,
        operation_id="mixed-rounds",
        source="screen://0",
        output_root=tmp_path,
        ocr=_IncrementingOcr(),
    )
    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    kinds = [artifact.metadata.media_kind for artifact in completed]
    assert kinds[0] == "image"
    assert kinds.count("video") >= 3
    static_index = kinds.index("image", 1)
    assert "video" in kinds[:static_index]
    assert "video" in kinds[static_index + 1 :]

    step_ms = 500
    for artifact in completed:
        start = artifact.metadata.timeline.start_ms
        end = artifact.metadata.timeline.end_ms
        if artifact.metadata.media_kind == "video":
            # 持续动态被 image_active_max_ms 有界拆段，不再并成一整段长 video。
            assert end - start <= config.options.output.image_active_max_ms + step_ms

    image_durations = [
        artifact.metadata.timeline.end_ms - artifact.metadata.timeline.start_ms
        for artifact in completed
        if artifact.metadata.media_kind == "image"
    ]
    # 低活动静态段不按 image_active_max_ms 切碎。
    assert max(image_durations) > config.options.output.image_active_max_ms


class _ChangingSubtitleOcr:
    """定长但每帧变化的文本，保证 typewriter settle 不被静默耗尽。"""

    def __init__(self) -> None:
        self.calls = 0

    def recognize(self, _image: np.ndarray) -> str:
        self.calls += 1
        return f"{self.calls % 10_000:04d}"


def test_realtime_static_transient_keeps_single_frame(tmp_path: Path) -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {"enabled": True, "min_change": 0.0, "max_per_segment": 64},
            "flow": {"enabled": False},
            "output": {"image_active_max_ms": 120_000},
            "segment": {
                "min_ms": 0,
                "max_ms": 120_000,
                "settle_ms": 800,
                "cut_on_activity_start": False,
            },
            "frames": {"budget": 6, "min_interval_ms": 0},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    def frame(index: int) -> np.ndarray:
        image = _moving_panel(1 if index >= 5 else 0)
        # 字幕持续变化但只在字幕带内；它不能让静默段被视觉瞬变切开。
        image[68:80, 18:142] = (235, 235, 235)
        for x in range(24 + index, 132, 9):
            image[69:79, x : x + 4] = (20, 20, 20)
        return image

    frames = [VideoFrame(frame(index), index * 500) for index in range(20)]
    pipeline = VideoPipeline(
        config,
        operation_id="static-transient",
        source="screen://0",
        output_root=tmp_path,
        ocr=_ChangingSubtitleOcr(),
    )

    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert len(completed[0].metadata.frames) == 1


def test_realtime_sustained_activity_keeps_multiple_frames(tmp_path: Path) -> None:
    config = _config(
        "generic",
        analysis_fps=2,
        segment={
            "min_ms": 0,
            "max_ms": 120_000,
            "settle_ms": 0,
            "cut_on_activity_start": False,
        },
    )
    frames = [
        VideoFrame(_moving_panel(index % 12 + 1), index * 500) for index in range(20)
    ]
    pipeline = VideoPipeline(
        config, operation_id="sustained", source="camera://0", output_root=tmp_path
    )

    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())

    assert len(completed) == 1
    assert len(completed[0].metadata.frames) > 1
    assert len(completed[0].metadata.frames) <= config.options.frames.budget


class _BrokenOcr:
    """模拟本机没有 tesseract：OCR 引擎存在但每次调用都失败。"""

    def recognize(self, _image: np.ndarray) -> str:
        raise RuntimeError("tesseract missing")


def _typewriter_scene(sentence: int, typed: int) -> np.ndarray:
    """同一背景，底部字幕带逐步出现第 sentence 句的前 typed 段文字。"""

    image = _solid((45, 50, 55))
    image[8:26, 12:90] = (190, 190, 190)
    for index in range(typed):
        x = 8 + sentence * 12 + index * 22
        image[72:84, x : x + 14] = (235, 235, 235)
    return image


def _typewriter_frames() -> list[VideoFrame]:
    frames: list[VideoFrame] = []
    for sentence in range(6):
        for typed in (1, 2, 3):
            frames.append(
                VideoFrame(_typewriter_scene(sentence, typed), len(frames) * 500)
            )
        frames.append(
            VideoFrame(_typewriter_scene(sentence, 3), len(frames) * 500)
        )
    return frames


def _typewriter_config(*, ocr_enabled: bool):
    return resolve_config(
        "screen",
        {
            "ocr": {"enabled": ocr_enabled, "max_per_segment": 64},
            "flow": {"enabled": False},
            "output": {"image_active_max_ms": 120_000},
            "segment": {
                "min_ms": 0,
                "max_ms": 120_000,
                "settle_ms": 800,
                "cut_on_activity_start": False,
            },
            "frames": {"budget": 9, "min_interval_ms": 0},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )


def _run_typewriter(config, frames, tmp_path: Path, *, offline: bool) -> list:
    if offline:
        result = OfflineVideoPipeline(
            config,
            operation_id="typewriter-offline",
            source="file:///synthetic.mp4",
            output_root=tmp_path,
            ocr=_BrokenOcr() if config.options.ocr.enabled else None,
        ).run(
            frames,
            lambda timestamp_ms: frames[timestamp_ms // 500],
            iter_frames=lambda: iter(frames),
            duration_ms=frames[-1].timestamp_ms,
        )
        return list(result.artifacts)
    pipeline = VideoPipeline(
        config,
        operation_id="typewriter-realtime",
        source="screen://0",
        output_root=tmp_path,
        ocr=_BrokenOcr() if config.options.ocr.enabled else None,
    )
    completed = _feed(pipeline, frames)
    completed.extend(pipeline.finish())
    return completed


@pytest.mark.parametrize("offline", [False, True])
def test_typewriter_without_ocr_engine_keeps_single_image(
    tmp_path: Path, offline: bool
) -> None:
    config = _typewriter_config(ocr_enabled=True)
    frames = _typewriter_frames()

    artifacts = _run_typewriter(config, frames, tmp_path, offline=offline)

    assert len(artifacts) == 1
    assert artifacts[0].metadata.media_kind == "image"
    # OCR 不可用时不能靠六张重复图伪造文字状态。
    assert len(artifacts[0].metadata.frames) == 1
    assert artifacts[0].metadata.ocr == ()
    assert "ocr_failed" in artifacts[0].metadata.degraded


@pytest.mark.parametrize("offline", [False, True])
def test_typewriter_explicit_state_frames_keeps_six_images(
    tmp_path: Path, offline: bool
) -> None:
    config = resolve_config(
        "screen",
        {
            "ocr": {
                "enabled": True,
                "max_per_segment": 64,
                "text_states": "frames",
                "keep_state_frames": True,
            },
            "flow": {"enabled": False},
            "output": {"image_active_max_ms": 120_000},
            "segment": {
                "min_ms": 0,
                "max_ms": 120_000,
                "settle_ms": 800,
                "cut_on_activity_start": False,
            },
            "frames": {"budget": 9, "min_interval_ms": 0},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )
    artifacts = _run_typewriter(config, _typewriter_frames(), tmp_path, offline=offline)

    assert len(artifacts) == 1
    entries = artifacts[0].metadata.frames
    assert len(entries) == 6
    expected = [((sentence * 4) + 3) * 500 for sentence in range(6)]
    assert [entry.timestamp_ms for entry in entries] == expected
    assert all("subtitle_stable" in entry.reasons for entry in entries)


@pytest.mark.parametrize("offline", [False, True])
def test_typewriter_ocr_disabled_does_not_keep_extra_frames(
    tmp_path: Path, offline: bool
) -> None:
    config = _typewriter_config(ocr_enabled=False)

    artifacts = _run_typewriter(config, _typewriter_frames(), tmp_path, offline=offline)

    assert len(artifacts) == 1
    assert artifacts[0].metadata.media_kind == "image"
    assert len(artifacts[0].metadata.frames) == 1


class _MiddleTextOcr:
    """中置字幕模拟：返回中心文字行框和可区分文本。"""

    def __init__(self, texts: tuple[str, ...]) -> None:
        self.texts = texts
        self.calls = 0

    def recognize_regions(self, image: np.ndarray) -> tuple[OcrLine, ...]:
        self.calls += 1
        white = (
            (image[:, :, 0] > 180)
            & (image[:, :, 1] > 180)
            & (image[:, :, 2] > 180)
        ).any(axis=0)
        if not white.any():
            # 底部带裁图里没有中置文字条：返回空，触发 auto 回退整帧。
            return ()
        groups = int(np.count_nonzero(white & ~np.r_[False, white[:-1]]))
        index = (groups - 1) % len(self.texts)
        mask = (
            (image[:, :, 0] > 180)
            & (image[:, :, 1] > 180)
            & (image[:, :, 2] > 180)
        )
        ys, xs = np.where(mask)
        bbox = (
            int(xs.min()),
            int(ys.min()),
            int(xs.max() - xs.min() + 1),
            int(ys.max() - ys.min() + 1),
        )
        return (
            OcrLine(
                text=self.texts[index],
                bbox=bbox,
                confidence=0.95,
                location="画面中部",
            ),
        )


def _middle_text_scene(text_index: int, *, role_shift: int = 0) -> np.ndarray:
    image = _solid((42, 48, 54))
    # 中置文字：只变文字框内部，背景和角色不动。
    for index in range(text_index + 1):
        image[30:44, 44 + index * 16 : 52 + index * 16] = (230, 230, 230)
    # 角色在文字框外移动，必须仍然被当作真实视觉活动。
    image[14:34, 96 + role_shift : 132 + role_shift] = (210, 120, 90)
    return image


def _middle_text_config(*, mode: str = "image") -> Any:
    return resolve_config(
        "screen",
        {
            "ocr": {
                "enabled": True,
                "max_per_segment": 32,
                "text_states": "timeline",
                "keep_state_frames": False,
            },
            "flow": {"enabled": False},
            "output": {
                "mode": mode,
                "image_active_max_ms": 120_000,
                "mixed_min_duration_ms": 0,
                "mixed_min_activity_ratio": 0.2,
            },
            "segment": {
                "min_ms": 0,
                "max_ms": 120_000,
                "settle_ms": 800,
                "cut_on_activity_start": False,
            },
            "frames": {"budget": 9, "min_interval_ms": 0},
            "collage": {"max_pixels": 300_000, "target_cell_width": 220},
        },
    )


@pytest.mark.parametrize("offline", [False, True])
def test_middle_text_changes_produce_one_image_and_ocr_states(
    tmp_path: Path, offline: bool
) -> None:
    config = _middle_text_config()
    ocr = _MiddleTextOcr(("alpha", "beta", "gamma"))
    frames = [
        VideoFrame(_middle_text_scene(index // 4), index * 500)
        for index in range(12)
    ]
    if offline:
        result = OfflineVideoPipeline(
            config,
            operation_id="middle-offline",
            source="file:///synthetic.mp4",
            output_root=tmp_path,
            ocr=ocr,
        ).run(
            frames,
            lambda timestamp_ms: frames[timestamp_ms // 500],
            iter_frames=lambda: iter(frames),
            duration_ms=frames[-1].timestamp_ms,
        )
        artifacts = list(result.artifacts)
    else:
        pipeline = VideoPipeline(
            config,
            operation_id="middle-realtime",
            source="screen://0",
            output_root=tmp_path,
            ocr=ocr,
        )
        artifacts = _feed(pipeline, frames)
        artifacts.extend(pipeline.finish())

    assert len(artifacts) == 1
    assert artifacts[0].metadata.media_kind == "image"
    # 中置文字变化不切段、不复制图片；文字进入 OCR 时间轴。
    assert len(artifacts[0].metadata.frames) == 1
    texts = [state.text for state in artifacts[0].metadata.ocr]
    assert {"alpha", "beta", "gamma"} <= set(texts)
    summary = (tmp_path / artifacts[0].segment_id / "summary.md").read_text(
        encoding="utf-8"
    )
    assert "alpha" in summary and "gamma" in summary


def test_middle_text_ocr_is_throttled_to_text_settle(tmp_path: Path) -> None:
    """10 秒内文字状态只按稳定点识别，不能逐帧整帧 OCR。"""

    config = _middle_text_config()
    ocr = _MiddleTextOcr(("alpha", "beta", "gamma"))
    frames = [
        VideoFrame(_middle_text_scene(index // 4), index * 500)
        for index in range(20)
    ]
    pipeline = VideoPipeline(
        config,
        operation_id="middle-throttled",
        source="screen://0",
        output_root=tmp_path,
        ocr=ocr,
    )
    artifacts = _feed(pipeline, frames)
    artifacts.extend(pipeline.finish())

    assert len(artifacts) == 1
    assert artifacts[0].metadata.media_kind == "image"
    # 布局探测最多一次（底部带 + 整帧回退），其余按稳定点内容识别。
    assert ocr.calls <= 10, ocr.calls
    assert pipeline.stats.called("ocr") <= 10
    texts = [state.text for state in artifacts[0].metadata.ocr]
    assert {"alpha", "beta", "gamma"} <= set(texts)


def test_middle_text_mask_keeps_role_motion_visible(tmp_path: Path) -> None:
    config = _middle_text_config(mode="mixed")
    ocr = _MiddleTextOcr(("alpha",))
    frames = [
        VideoFrame(_middle_text_scene(0, role_shift=index * 6), index * 500)
        for index in range(12)
    ]
    pipeline = VideoPipeline(
        config,
        operation_id="middle-role",
        source="screen://0",
        output_root=tmp_path,
        ocr=ocr,
    )
    artifacts = _feed(pipeline, frames)
    artifacts.extend(pipeline.finish())

    assert artifacts
    # 文字框外角色移动仍是视觉活动；mixed 必须输出视频段。
    assert any(item.metadata.media_kind == "video" for item in artifacts)

