"""VIDEO Processor：流式 ready/segment、取消、离线两遍 + ASR 音频切片。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from liorium.video import processor as processor_module
from liorium.video.config import HostPolicy, resolve_config
from liorium.video.media_io import MediaArtifact, MediaIOError
from liorium.video.pipeline import AudioBlock, OfflineVideoPipeline, VideoFrame
from liorium.video.processor import (
    AudioHistory,
    VideoProcessor,
    _VideoProgressReporter,
    _plan_offline_asr,
    start_config,
)
from video_helpers import FakeRealtimeSource, ffmpeg_available, make_short_video

requires_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


class FakeCtx:
    config: dict[str, Any] = {}

    def __init__(self) -> None:
        self.logs: list[tuple[str, str]] = []

    def log(self, message: Any, level: str = "INFO") -> None:
        self.logs.append((str(level), str(message)))


class FakeMediaRecorder:
    def __init__(self, *, fail_audio: bool = False, audio_size_bytes: int | None = None) -> None:
        self.fail_audio = fail_audio
        self.audio_size_bytes = audio_size_bytes
        self.frames: list[VideoFrame] = []
        self.audio: list[AudioBlock] = []
        self.audio_exports: list[tuple[Path, int, int | None]] = []
        self.video_exports: list[tuple[Path, int, int]] = []
        self.cancelled = False
        self.closed = False

    def add_frame(self, frame: VideoFrame) -> None:
        self.frames.append(frame)

    def add_audio(self, block: AudioBlock) -> None:
        self.audio.append(block)

    def _artifact(self, path: Path, kind: str, start_ms: int, end_ms: int) -> MediaArtifact:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake-media")
        size = self.audio_size_bytes if kind == "audio" and self.audio_size_bytes is not None else path.stat().st_size
        return MediaArtifact(
            uri=str(path),
            kind=kind,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=max(0, end_ms - start_ms),
            codec="pcm_s16le" if kind == "audio" else "h264",
            size_bytes=size,
            has_audio=bool(self.audio),
            format="wav" if kind == "audio" else "mp4",
            width=0 if kind == "audio" else 64,
            height=0 if kind == "audio" else 48,
            audio_codec="aac" if kind == "video" and self.audio else None,
            sample_rate=16_000 if kind == "audio" else None,
            channels=1 if kind == "audio" else None,
        )

    def export_audio(self, path: Path, *, start_ms: int = 0, end_ms: int | None = None, cancel: Any = None) -> MediaArtifact:
        self.audio_exports.append((path, start_ms, end_ms))
        if self.fail_audio:
            raise MediaIOError("synthetic audio failure", code="process_failed", operation="audio")
        actual_end = end_ms
        if actual_end is None:
            actual_end = max(
                [int(block.end_ms or block.start_ms) for block in self.audio]
                + [frame.timestamp_ms + 500 for frame in self.frames]
                + [0]
            )
        return self._artifact(path, "audio", start_ms, actual_end)

    def export_video(self, path: Path, *, start_ms: int, end_ms: int, cancel: Any = None) -> MediaArtifact:
        self.video_exports.append((path, start_ms, end_ms))
        return self._artifact(path, "video", start_ms, end_ms)

    def cancel(self) -> None:
        self.cancelled = True

    def close(self) -> None:
        self.closed = True


def screen_payload(config: Any, output_root: Path, *, operation_id: str = "w-test") -> dict[str, Any]:
    return {
        "mode": "watch",
        "operation_id": operation_id,
        "source": {
            "scheme": "screen",
            "kind": "screen",
            "normalized": "screen://0",
            "raw": "screen://0",
            "path": None,
            "index": 0,
            "root_pid": None,
        },
        "source_kind": "screen",
        "config": config.snapshot(),
        "output_root": str(output_root),
    }


def file_payload(config: Any, media: Path, output_root: Path) -> dict[str, Any]:
    return {
        "mode": "process",
        "operation_id": "p-test",
        "source": {
            "scheme": "file",
            "kind": "file",
            "normalized": "file://" + media.as_posix().casefold(),
            "raw": str(media),
            "path": str(media),
            "index": None,
            "root_pid": None,
        },
        "source_kind": "file",
        "config": config.snapshot(),
        "output_root": str(output_root),
    }


def _drain(generator: Any) -> list[Any]:
    items: list[Any] = []
    while True:
        try:
            items.append(next(generator))
        except StopIteration:
            return items


def test_start_config_and_setup_fingerprint_are_install_only() -> None:
    fast = resolve_config("screen", {"analysis_fps": 2})
    slow = resolve_config("generic", {"analysis_fps": 8, "retention": {"seconds": 600}})
    assert start_config(fast)["profile"] == "screen"
    assert start_config(fast)["fingerprint"] == fast.fingerprint
    assert start_config(fast)["fingerprint"] != start_config(slow)["fingerprint"]

    processor = VideoProcessor()
    assert processor.setup_fingerprint({"profile": "screen"}) == processor.setup_fingerprint(
        {"profile": "generic", "analysis_fps": 9}
    )


def test_realtime_stream_ready_then_segments(monkeypatch, tmp_path) -> None:
    frames = [
        VideoFrame(image=np.full((48, 64, 3), index * 30, dtype=np.uint8), timestamp_ms=index * 500)
        for index in range(6)
    ]
    tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(8_000) / 16_000)).astype(
        np.float32
    )
    audio = [
        AudioBlock(samples=tone, start_ms=index * 500, sample_rate=16_000)
        for index in range(6)
    ]
    source = FakeRealtimeSource(frames=frames, audio=audio)
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    config = resolve_config(
        "screen",
        {"asr": {"enabled": True}, "analysis_fps": 2, "segment": {"chunk_max_ms": 2_000}},
    )
    processor = VideoProcessor()
    items = _drain(
        processor.invoke_stream(FakeCtx(), screen_payload(config, tmp_path / "staging"), None)
    )
    kinds = [item["kind"] for item in items]
    assert kinds[0] == "ready"
    assert "segment" in kinds
    segments = [item for item in items if item["kind"] == "segment"]
    for segment in segments:
        timeline = segment["metadata"]["timeline"]
        assert segment["audio"], "启用 ASR 时每个 segment 都应有落盘音频槽位"
        for entry in segment["audio"]:
            assert timeline["start_ms"] <= entry["start_ms"] < entry["end_ms"] <= timeline["end_ms"]
        # 只返回路径 + 元数据，不跨进程传 bytes。
        json.dumps(segment)
    assert source.closed is True


def test_realtime_stream_cancel_at_boundary(monkeypatch, tmp_path) -> None:
    frames = [
        VideoFrame(image=np.full((32, 32, 3), (index * 10) % 255, dtype=np.uint8), timestamp_ms=index * 500)
        for index in range(50)
    ]
    source = FakeRealtimeSource(frames=frames)
    recorder = FakeMediaRecorder()
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    monkeypatch.setattr(processor_module, "RealtimeMediaRecorder", lambda *args, **kwargs: recorder)
    config = resolve_config("generic", {"analysis_fps": 2})
    cancel = threading.Event()
    generator = VideoProcessor().invoke_stream(
        FakeCtx(), screen_payload(config, tmp_path / "staging"), cancel
    )
    ready = next(generator)
    assert ready["kind"] == "ready"
    cancel.set()
    rest = _drain(generator)
    assert rest == []
    assert source.closed is True
    assert recorder.cancelled is True
    assert recorder.closed is True
    assert recorder.audio_exports == []
    assert not (tmp_path / "staging" / "media" / "full_audio.wav").exists()


def test_realtime_media_natural_finish_exports_segments_and_operation(monkeypatch, tmp_path) -> None:
    frames = [
        VideoFrame(
            image=np.full((48, 64, 3), index * 30, dtype=np.uint8),
            timestamp_ms=index * 500,
        )
        for index in range(6)
    ]
    audio = [
        AudioBlock(
            samples=np.full(8_000, 0.01 * (index + 1), dtype=np.float32),
            start_ms=index * 500,
            sample_rate=16_000,
        )
        for index in range(6)
    ]
    source = FakeRealtimeSource(frames=frames, audio=audio)
    recorder = FakeMediaRecorder()
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    monkeypatch.setattr(processor_module, "RealtimeMediaRecorder", lambda *args, **kwargs: recorder)
    config = resolve_config(
        "generic",
        {
            "asr": {"enabled": True},
            "analysis_fps": 2,
            "segment": {"chunk_max_ms": 2_000},
            "output": {
                "mode": "mixed",
                "mixed_min_duration_ms": 1_000,
                "mixed_min_activity_ratio": 0.0,
            },
        },
    )
    output_root = tmp_path / "staging"

    items = _drain(
        VideoProcessor().invoke_stream(FakeCtx(), screen_payload(config, output_root), None)
    )

    assert len(recorder.frames) == len(frames)
    assert len(recorder.audio) == len(audio)
    assert recorder.closed is True and recorder.cancelled is False
    assert recorder.audio_exports[-1] == (output_root / "media" / "full_audio.wav", 0, None)
    assert (output_root / "media" / "full_audio.wav").is_file()
    segments = [item for item in items if item["kind"] == "segment"]
    assert segments
    for segment in segments:
        metadata = segment["metadata"]
        assert segment["audio"], "媒体 audio.wav 不得取代 ASR 槽位"
        assert metadata["audio"]["file"] == "audio.wav"
        assert (output_root / segment["segment_id"] / "audio.wav").is_file()
        if metadata["media_kind"] == "video":
            assert metadata["video"]["file"] == "clip.mp4"
            assert metadata["video"]["duration_ms"] > 0
            assert (output_root / segment["segment_id"] / "clip.mp4").is_file()
    assert recorder.video_exports


def test_realtime_media_failure_degrades_without_losing_frames_or_asr(monkeypatch, tmp_path) -> None:
    source = FakeRealtimeSource(
        frames=[
            VideoFrame(np.full((48, 64, 3), index * 20, dtype=np.uint8), index * 500)
            for index in range(4)
        ],
        audio=[AudioBlock(np.full(8_000, 0.1, dtype=np.float32), start_ms=0)],
    )
    recorder = FakeMediaRecorder(fail_audio=True)
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    monkeypatch.setattr(processor_module, "RealtimeMediaRecorder", lambda *args, **kwargs: recorder)
    config = resolve_config(
        "generic",
        {
            "asr": {"enabled": True},
            "analysis_fps": 2,
            "segment": {"chunk_min_ms": 500, "chunk_max_ms": 1_000},
        },
    )
    output_root = tmp_path / "staging"
    ctx = FakeCtx()

    items = _drain(
        VideoProcessor().invoke_stream(ctx, screen_payload(config, output_root), None)
    )

    segments = [item for item in items if item["kind"] == "segment"]
    assert segments
    for segment in segments:
        assert segment["metadata"]["frames"]
        assert segment["audio"], "媒体导出失败不得影响 ASR audio 槽位"
        assert segment["metadata"]["audio"] is None
        assert "media_audio_missing" in segment["metadata"]["missing"]
        assert "media_audio_failed:process_failed" in segment["metadata"]["degraded"]
        assert not (output_root / segment["segment_id"] / "audio.wav").exists()
    assert not (output_root / "media" / "full_audio.wav").exists()
    assert any("完整音频缺失" in message for _, message in ctx.logs)
    assert recorder.closed is True


def test_media_entry_over_host_limit_is_missing_not_published(monkeypatch, tmp_path) -> None:
    source = FakeRealtimeSource(
        frames=[VideoFrame(np.zeros((48, 64, 3), dtype=np.uint8), index * 500) for index in range(2)],
        audio=[AudioBlock(np.full(8_000, 0.1, dtype=np.float32), start_ms=0)],
    )
    recorder = FakeMediaRecorder(audio_size_bytes=100)
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    monkeypatch.setattr(processor_module, "RealtimeMediaRecorder", lambda *args, **kwargs: recorder)
    config = resolve_config(
        "generic",
        {"analysis_fps": 2},
        policy=HostPolicy(max_audio_bytes=10),
    )
    output_root = tmp_path / "staging"

    items = _drain(
        VideoProcessor().invoke_stream(FakeCtx(), screen_payload(config, output_root), None)
    )

    segment = next(item for item in items if item["kind"] == "segment")
    assert segment["metadata"]["audio"] is None
    assert "media_audio_missing" in segment["metadata"]["missing"]
    assert "media_audio_failed:resource_limit" in segment["metadata"]["degraded"]
    assert not (output_root / segment["segment_id"] / "audio.wav").exists()
    assert not (output_root / "media" / "full_audio.wav").exists()


def test_audio_history_slice_preserves_absolute_offsets_and_gaps() -> None:
    history = AudioHistory()
    history.add(AudioBlock(np.full(1_600, 0.25, dtype=np.float32), start_ms=100))
    history.add(AudioBlock(np.full(1_600, 0.75, dtype=np.float32), start_ms=400))

    samples, sample_rate = history.slice(0, 500)

    assert sample_rate == 16_000 and samples.size == 8_000
    np.testing.assert_array_equal(samples[:1_600], 0)
    np.testing.assert_array_equal(samples[1_600:3_200], 0.25)
    np.testing.assert_array_equal(samples[3_200:6_400], 0)
    np.testing.assert_array_equal(samples[6_400:], 0.75)


def test_asr_slots_are_clipped_to_logical_segment(monkeypatch, tmp_path) -> None:
    """处理块 / 音频块跨硬切时，P4 必须把 ASR 音频裁到逻辑片段边界。"""

    frames = []
    for index in range(4):
        image = np.zeros((48, 64, 3), dtype=np.uint8)
        if index % 2:
            image[:] = 255
        frames.append(VideoFrame(image=image, timestamp_ms=index * 500))
    # 音频块比分析帧更粗：前两块跨过 500ms/1500ms 的硬切。
    audio = [
        AudioBlock(samples=np.zeros(16_000, dtype=np.float32), start_ms=0, sample_rate=16_000),
        AudioBlock(samples=np.zeros(16_000, dtype=np.float32), start_ms=1_000, sample_rate=16_000),
        AudioBlock(samples=np.zeros(8_000, dtype=np.float32), start_ms=2_000, sample_rate=16_000),
    ]
    source = FakeRealtimeSource(frames=frames, audio=audio)
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    config = resolve_config(
        "screen",
        {
            "asr": {"enabled": True},
            "analysis_fps": 2,
            "global_change": {"absolute_threshold": 0.05, "adaptive": False},
            "segment": {"chunk_min_ms": 500, "chunk_max_ms": 1_000},
        },
    )
    items = _drain(
        VideoProcessor().invoke_stream(FakeCtx(), screen_payload(config, tmp_path / "staging"), None)
    )
    segments = [item for item in items if item["kind"] == "segment"]
    assert segments
    for segment in segments:
        timeline = segment["metadata"]["timeline"]
        for slot in segment["metadata"]["asr"]:
            assert timeline["start_ms"] <= slot["start_ms"] < slot["end_ms"] <= timeline["end_ms"], (
                segment["segment_id"],
                slot,
                timeline,
            )
        for entry in segment["audio"]:
            expected = entry["end_ms"] - entry["start_ms"]
            assert abs(entry["duration_ms"] - expected) <= 2


def test_offline_asr_keeps_sentence_across_segment_boundary(tmp_path) -> None:
    from types import SimpleNamespace

    config = resolve_config(
        "generic",
        {
            "asr": {"enabled": True, "target_ms": 20_000, "max_block_ms": 20_000},
        },
    )
    artifacts = [
        SimpleNamespace(
            segment_id=f"seg-{index}",
            metadata=SimpleNamespace(
                timeline=SimpleNamespace(start_ms=index * 2_000, end_ms=(index + 1) * 2_000)
            ),
        )
        for index in range(3)
    ]
    tone = (0.2 * np.sin(2 * np.pi * 220 * np.arange(6 * 16_000) / 16_000)).astype(np.float32)

    class Source:
        def audio_blocks(self):
            yield AudioBlock(samples=tone, start_ms=0, sample_rate=16_000)

    plan = _plan_offline_asr(Source(), config, artifacts, tmp_path / "staging")
    slots = [slot for artifact in artifacts for slot in plan[artifact.segment_id][0]]
    assert slots
    boundaries = {2_000, 4_000}
    assert any(slot.start_ms < boundary < slot.end_ms for slot in slots for boundary in boundaries)
    for artifact in artifacts:
        _, audio = plan[artifact.segment_id]
        for entry in audio:
            assert entry["duration_ms"] == entry["end_ms"] - entry["start_ms"]


@requires_ffmpeg
def test_offline_ffmpeg_end_to_end_with_audio_slots(tmp_path) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.5)
    config = resolve_config(
        "generic",
        {
            "asr": {"enabled": True},
            "analysis_fps": 2,
            "ocr": {"enabled": False},
            "output": {
                "mode": "mixed",
                "mixed_min_duration_ms": 1_000,
                "mixed_min_activity_ratio": 0.0,
            },
        },
    )
    output_root = tmp_path / "staging"
    ctx = FakeCtx()
    result = asyncio.run(
        asyncio.to_thread(
            VideoProcessor().invoke,
            ctx,
            file_payload(config, media, output_root),
        )
    )
    assert result["kind"] == "process"
    assert any("视频处理开始" in message for _, message in ctx.logs)
    assert any("视频处理完成" in message for _, message in ctx.logs)
    assert result["analysis_frames"] >= 2
    segments = result["segments"]
    assert segments
    for segment in segments:
        timeline = segment["metadata"]["timeline"]
        for slot in segment["metadata"]["asr"]:
            # 离线 ASR 按全时间轴 VAD 分句，句子允许跨 segment 边界。
            assert slot["start_ms"] < timeline["end_ms"]
            assert slot["end_ms"] > timeline["start_ms"]
        for entry in segment["audio"]:
            wav_path = output_root / entry["file"]
            assert wav_path.is_file()
            with wave.open(str(wav_path), "rb") as handle:
                frames = handle.getnframes()
                rate = handle.getframerate()
            assert rate == 16_000
            assert abs(frames * 1000 / rate - entry["duration_ms"]) <= 2
        media_audio = segment["metadata"]["audio"]
        assert media_audio is not None
        assert media_audio["file"] == "audio.wav"
        assert media_audio["sample_rate"] == 16_000
        assert media_audio["channels"] == 1
        assert media_audio["duration_ms"] > 0
        assert media_audio["size_bytes"] > 0
        assert (output_root / segment["segment_id"] / media_audio["file"]).is_file()
        if segment["metadata"]["media_kind"] == "video":
            video = segment["metadata"]["video"]
            assert video is not None and video["file"] == "clip.mp4"
            assert video["codec"] == "h264" and video["has_audio"] is True
            assert video["duration_ms"] > 0 and video["size_bytes"] > 0
            assert (output_root / segment["segment_id"] / video["file"]).is_file()
        # 图片 / 音频只以文件形式存在，payload 本身可 JSON 序列化。
        json.dumps(segment)
    assert any(segment["metadata"]["media_kind"] == "video" for segment in segments)
    assert (output_root / "media" / "full_audio.wav").is_file()
    assert (output_root / segments[0]["segment_id"] / "contact_sheet.webp").is_file()


@requires_ffmpeg
def test_offline_without_audio_keeps_video_and_never_fakes_wav(tmp_path) -> None:
    source = make_short_video(tmp_path / "with-audio.mp4", duration_s=1.5)
    silent = tmp_path / "silent.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-an",
            "-c:v",
            "copy",
            str(silent),
        ],
        check=True,
        capture_output=True,
    )
    config = resolve_config(
        "generic",
        {
            "analysis_fps": 2,
            "ocr": {"enabled": False},
            "output": {
                "mode": "mixed",
                "mixed_min_duration_ms": 500,
                "mixed_min_activity_ratio": 0.0,
            },
        },
    )
    output_root = tmp_path / "staging"

    result = VideoProcessor().invoke(FakeCtx(), file_payload(config, silent, output_root))

    assert result["segments"]
    assert not (output_root / "media" / "full_audio.wav").exists()
    assert any(segment["metadata"]["media_kind"] == "video" for segment in result["segments"])
    for segment in result["segments"]:
        metadata = segment["metadata"]
        assert metadata["audio"] is None
        assert "media_audio_missing" in metadata["missing"]
        assert "audio_unavailable" in metadata["missing"]
        assert not (output_root / segment["segment_id"] / "audio.wav").exists()
        if metadata["media_kind"] == "video":
            assert metadata["video"]["has_audio"] is False
            assert (output_root / segment["segment_id"] / "clip.mp4").is_file()


def test_worker_import_does_not_pull_manager_or_native_modules() -> None:
    import os
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[3]
    paths = [str(pkg / "src") for pkg in sorted((repo / "packages").glob("*")) if (pkg / "src").is_dir()]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([*paths, env.get("PYTHONPATH", "")]).strip(os.pathsep)
    code = (
        "import sys, liorium.video.processor\n"
        "bad = [m for m in ('liorium.processor.manager', 'cv2', 'winrt', 'comtypes', "
        "'pytesseract') if m in sys.modules]\n"
        "print(','.join(bad))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert completed.stdout.strip() == "", f"worker 不该 import: {completed.stdout.strip()}"


def test_progress_reporter_logs_percent_fps_and_realtime() -> None:
    ctx = FakeCtx()
    now = [0.0]
    reporter = _VideoProgressReporter(
        ctx, duration_ms=10_000, analysis_fps=2, clock=lambda: now[0]
    )
    now[0] = 1.0
    reporter.update(1_000)
    now[0] = 2.0
    reporter.update(4_000)
    now[0] = 3.0
    reporter.finish()

    messages = [message for _, message in ctx.logs]
    assert any("视频处理进度" in item and "10.0%" in item for item in messages)
    assert any("视频处理进度" in item and "40.0%" in item for item in messages)
    assert all("帧/秒" in item and "x 实时" in item for item in messages)
    assert "视频处理完成" in messages[-1]


def test_offline_vad_slots_are_not_per_audio_block(tmp_path: Path) -> None:
    config = resolve_config(
        "generic",
        {"asr": {"enabled": True, "provider": "whisper"}},
    )
    frames = [
        VideoFrame(
            np.zeros((90, 160, 3), dtype=np.uint8),
            index * 500,
        )
        for index in range(24)
    ]
    pipeline = OfflineVideoPipeline(
        config,
        operation_id="vad",
        source="file:///vad.mp4",
        output_root=tmp_path / "staging",
    )
    result = pipeline.run(
        frames,
        lambda timestamp: frames[min(timestamp // 500, len(frames) - 1)],
        plan_asr=False,
    )
    assert len(result.artifacts) == 1

    sample_rate = 16_000
    tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(sample_rate // 2) / sample_rate)).astype(
        np.float32
    )

    class Source:
        def audio_blocks(self):
            for index in range(24):
                yield AudioBlock(
                    samples=tone,
                    start_ms=index * 500,
                    sample_rate=sample_rate,
                )

    plan = _plan_offline_asr(
        Source(), config, result.artifacts, tmp_path / "staging"
    )
    slots, audio = plan[result.artifacts[0].segment_id]
    assert len(slots) == 1
    assert slots[0].duration_ms >= 10_000
    assert audio and (tmp_path / "staging" / audio[0]["file"]).is_file()
