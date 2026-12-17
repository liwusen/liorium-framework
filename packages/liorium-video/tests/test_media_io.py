"""离线 / 实时媒体 I/O：只用秒级合成媒体验证，不读取任何 videoBench 答案。"""

from __future__ import annotations

import json
import subprocess
import threading
import wave
from pathlib import Path

import numpy as np
import pytest
import liorium.video.media_io as media_io_module
from liorium.video.media_io import MediaIOError, OfflineMediaIO, RealtimeMediaRecorder
from liorium.video.pipeline import AudioBlock
from video_helpers import ffmpeg_available, make_short_video, synthetic_frames

requires_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


def _probe(path: Path) -> dict:
    completed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return json.loads(completed.stdout)


def _streams(path: Path, kind: str) -> list[dict]:
    return [stream for stream in _probe(path)["streams"] if stream["codec_type"] == kind]


def _decode_ok(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-f", "null", "-"],
        check=True,
        capture_output=True,
        timeout=10,
    )


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as stream:
        assert stream.getnchannels() == 1
        assert stream.getsampwidth() == 2
        rate = stream.getframerate()
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").copy()
    return samples, rate


def _first_rgb(path: Path, width: int, height: int) -> np.ndarray:
    completed = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )
    return np.frombuffer(completed.stdout, dtype=np.uint8).reshape(height, width, 3)


@requires_ffmpeg
def test_offline_full_and_range_wav_are_sample_aligned(tmp_path) -> None:
    source = make_short_video(tmp_path / "source.mp4", duration_s=1.25)
    media = OfflineMediaIO(source)

    full = media.export_audio(tmp_path / "full.wav")
    part = media.export_audio(tmp_path / "part.wav", start_ms=250, end_ms=750)

    full_samples, full_rate = _read_wav(full.path)
    part_samples, part_rate = _read_wav(part.path)
    assert full_rate == part_rate == 16_000
    assert part.duration_ms == 500
    assert part_samples.size == 8_000
    assert full_samples.size >= 20_000
    np.testing.assert_allclose(part_samples, full_samples[4_000:12_000], atol=2)
    assert full.codec == part.codec == "pcm_s16le"
    assert full.has_audio and part.has_audio
    assert part.size_bytes == part.path.stat().st_size
    assert part.start_ms == 250 and part.end_ms == 750


@requires_ffmpeg
def test_offline_clip_has_decodable_h264_aac_first_frame_and_duration(tmp_path) -> None:
    source = make_short_video(tmp_path / "source.mp4", duration_s=1.2)
    artifact = OfflineMediaIO(source).export_video(
        tmp_path / "clip.mp4", start_ms=200, end_ms=700
    )

    assert artifact.codec == "h264"
    assert artifact.audio_codec == "aac"
    assert artifact.has_audio
    assert artifact.duration_ms == 500
    assert artifact.complete
    video = _streams(artifact.path, "video")[0]
    audio = _streams(artifact.path, "audio")[0]
    assert video["codec_name"] == "h264"
    assert audio["codec_name"] == "aac"
    assert audio["sample_rate"] == "16000" and audio["channels"] == 1
    first = _first_rgb(artifact.path, 160, 120)
    assert first.shape == (120, 160, 3)
    assert np.std(first.astype(np.float32)) > 5
    _decode_ok(artifact.path)


@requires_ffmpeg
def test_offline_nonzero_source_pts_is_rebased_for_audio_and_video(tmp_path) -> None:
    source = make_short_video(tmp_path / "base.mp4", duration_s=1.2)
    shifted = tmp_path / "shifted.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-copyts",
            "-i",
            str(source),
            "-vf",
            "setpts=PTS+2/TB",
            "-af",
            "asetpts=PTS+2/TB",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(shifted),
        ],
        check=True,
        capture_output=True,
    )
    assert float(_probe(shifted)["format"]["start_time"]) > 1
    media = OfflineMediaIO(shifted)
    audio = media.export_audio(tmp_path / "rebased.wav")
    clip = media.export_video(tmp_path / "rebased.mp4", start_ms=200, end_ms=700)
    samples, _ = _read_wav(audio.path)
    assert samples.size < 24_000  # 不把源 PTS 的两秒偏移变成前置静音
    assert clip.duration_ms == 500
    assert all(float(stream["start_time"]) == 0 for stream in _probe(clip.path)["streams"])


@requires_ffmpeg
def test_offline_audio_timestamp_gap_is_zero_filled_and_reported(tmp_path) -> None:
    source = make_short_video(tmp_path / "base.mp4", duration_s=1.0)
    delayed = tmp_path / "delayed-audio.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-copyts",
            "-i",
            str(source),
            "-vf",
            "setpts=PTS-STARTPTS",
            "-af",
            "asetpts=PTS+0.25/TB",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(delayed),
        ],
        check=True,
        capture_output=True,
    )
    media = OfflineMediaIO(delayed)
    artifact = media.export_audio(tmp_path / "gap.wav", start_ms=0, end_ms=750)
    assert artifact.gaps and not artifact.complete
    assert 180 <= artifact.gaps[0].end_ms <= 300
    samples, _ = _read_wav(artifact.path)
    leading = int(round(artifact.gaps[0].end_ms * 16))
    assert np.all(samples[: max(0, leading - 32)] == 0)
    assert np.any(samples[leading + 160 : leading + 320] != 0)
    clip = media.export_video(tmp_path / "gap.mp4", start_ms=0, end_ms=750)
    assert clip.gaps == artifact.gaps and not clip.complete


@requires_ffmpeg
def test_offline_no_audio_is_explicit_and_video_still_exports(tmp_path) -> None:
    source = tmp_path / "silent.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x48:rate=4:duration=0.75",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    media = OfflineMediaIO(source)
    with pytest.raises(MediaIOError) as error:
        media.export_audio(tmp_path / "fake.wav")
    assert error.value.code == "audio_unavailable"
    assert not (tmp_path / "fake.wav").exists()

    clip = media.export_video(tmp_path / "silent-clip.mp4", start_ms=0, end_ms=500)
    assert not clip.has_audio
    assert clip.audio_codec is None
    assert clip.complete
    assert not _streams(clip.path, "audio")
    _decode_ok(clip.path)


@requires_ffmpeg
def test_offline_ffmpeg_failure_is_structured_and_leaves_no_output(tmp_path) -> None:
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a movie")
    with pytest.raises(MediaIOError) as error:
        OfflineMediaIO(bad).export_audio(tmp_path / "bad.wav")
    assert error.value.code in {"process_failed", "video_unavailable"}
    assert error.value.to_dict()["message"]
    assert not (tmp_path / "bad.wav").exists()


@requires_ffmpeg
def test_realtime_audio_preserves_first_offset_gaps_and_segment_samples(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4)
    recorder.add_audio(
        AudioBlock(np.full(1_600, 0.1, dtype=np.float32), start_ms=100, sample_rate=16_000)
    )
    recorder.add_audio(
        AudioBlock(np.full(3_200, 0.2, dtype=np.float32), start_ms=400, sample_rate=16_000)
    )

    artifact = recorder.export_audio(tmp_path / "range.wav", start_ms=0, end_ms=700)
    samples, rate = _read_wav(artifact.path)
    assert rate == 16_000 and samples.size == 11_200
    assert [(gap.start_ms, gap.end_ms) for gap in artifact.gaps] == [(0, 100), (200, 400), (600, 700)]
    assert not artifact.complete
    assert np.all(samples[:1_600] == 0)
    assert np.all(samples[3_200:6_400] == 0)
    assert np.all(samples[9_600:11_200] == 0)
    assert np.median(samples[1_600:3_200]) == pytest.approx(3_277, abs=2)
    assert np.median(samples[6_400:9_600]) == pytest.approx(6_553, abs=2)
    recorder.close()


@requires_ffmpeg
def test_realtime_full_audio_and_arbitrary_segment_do_not_need_source_seek(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=2)
    for index in range(3):
        recorder.add_audio(
            AudioBlock(
                np.full(8_000, 0.01 * (index + 1), dtype=np.float32),
                start_ms=index * 500,
            )
        )
    full = recorder.export_audio(tmp_path / "operation.wav")
    segment = recorder.export_audio(tmp_path / "segment.wav", start_ms=500, end_ms=1_000)
    assert full.end_ms == 1_500 and full.duration_ms == 1_500 and full.complete
    assert segment.duration_ms == 500 and segment.complete
    full_samples, _ = _read_wav(full.path)
    segment_samples, _ = _read_wav(segment.path)
    np.testing.assert_array_equal(segment_samples, full_samples[8_000:16_000])
    recorder.close()


@requires_ffmpeg
def test_realtime_dynamic_mp4_is_real_decodable_video_with_audio(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4)
    frames = synthetic_frames(4, step_ms=250)
    for index, frame in enumerate(frames):
        frame.image[:] = (20 + index * 10, 40, 60)
        recorder.add_frame(frame)
        recorder.add_audio(
            AudioBlock(
                np.full(4_000, 0.01 * (index + 1), dtype=np.float32),
                start_ms=index * 250,
            )
        )

    artifact = recorder.export_video(tmp_path / "dynamic.mp4", start_ms=0, end_ms=1_000)
    assert artifact.codec == "h264" and artifact.audio_codec == "aac"
    assert artifact.duration_ms == 1_000
    assert artifact.has_audio and artifact.complete
    assert artifact.width == 64 and artifact.height == 48
    assert _streams(artifact.path, "video")[0]["codec_name"] == "h264"
    assert _streams(artifact.path, "audio")[0]["codec_name"] == "aac"
    first = _first_rgb(artifact.path, 64, 48)
    np.testing.assert_allclose(first.mean(axis=(0, 1)), (20, 40, 60), atol=3)
    _decode_ok(artifact.path)
    recorder.close()


@requires_ffmpeg
def test_realtime_video_without_audio_never_fakes_a_track(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4)
    for frame in synthetic_frames(2, step_ms=250):
        recorder.add_frame(frame)
    artifact = recorder.export_video(tmp_path / "silent.mp4", start_ms=0, end_ms=500)
    assert not artifact.has_audio and artifact.complete
    assert not _streams(artifact.path, "audio")
    with pytest.raises(MediaIOError) as error:
        recorder.export_audio(tmp_path / "silent.wav")
    assert error.value.code == "audio_unavailable"
    recorder.close()


@requires_ffmpeg
def test_realtime_cancel_cleans_partial_output_and_private_spool(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4)
    for frame in synthetic_frames(4, step_ms=250):
        recorder.add_frame(frame)
    cancel = threading.Event()
    cancel.set()
    output = tmp_path / "cancelled.mp4"
    with pytest.raises(MediaIOError) as error:
        recorder.export_video(output, start_ms=0, end_ms=1_000, cancel=cancel)
    assert error.value.code == "cancelled"
    assert not output.exists()
    recorder.close()
    assert list(tmp_path.iterdir()) == []


@requires_ffmpeg
def test_active_cancel_waits_for_ffmpeg_and_closes_handles(tmp_path, monkeypatch) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4)
    for frame in synthetic_frames(4, step_ms=250):
        recorder.add_frame(frame)
    started = threading.Event()
    processes: list[subprocess.Popen] = []
    real_popen = media_io_module.subprocess.Popen

    def observed_popen(command, *args, **kwargs):
        process = real_popen(command, *args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(media_io_module.subprocess, "Popen", observed_popen)
    errors: list[MediaIOError] = []

    def encode() -> None:
        try:
            recorder.export_video(tmp_path / "active-cancel.mp4", start_ms=0, end_ms=1_000)
        except MediaIOError as error:
            errors.append(error)

    worker = threading.Thread(target=encode)
    worker.start()
    assert started.wait(timeout=5)
    recorder.cancel()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert errors and errors[0].code == "cancelled"
    assert all(process.poll() is not None for process in processes)
    assert not (tmp_path / "active-cancel.mp4").exists()
    recorder.close()
    assert list(tmp_path.iterdir()) == []


@requires_ffmpeg
def test_realtime_buffer_limits_and_truncation_are_explicit(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(
        tmp_path,
        analysis_fps=4,
        max_video_bytes=64 * 48 * 3,
        max_audio_bytes=160,
        max_frames=10,
    )
    frames = synthetic_frames(2, step_ms=250)
    recorder.add_frame(frames[0])
    recorder.add_frame(frames[1])
    recorder.add_audio(AudioBlock(np.full(8_000, 0.1, dtype=np.float32), start_ms=0))

    stats = recorder.stats()
    assert stats.frames_received == 2 and stats.frames_written == 1
    assert stats.dropped_frames == 1 and stats.video_bytes == 64 * 48 * 3
    assert stats.audio_bytes == 160 and stats.truncated
    artifact = recorder.export_video(tmp_path / "truncated.mp4", start_ms=0, end_ms=500)
    assert artifact.truncated and not artifact.complete
    assert any(gap.start_ms >= 5 for gap in artifact.gaps)
    _decode_ok(artifact.path)
    recorder.close()


@requires_ffmpeg
def test_realtime_export_bound_rejects_before_creating_artifact(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4, max_export_bytes=1_000)
    recorder.add_audio(AudioBlock(np.zeros(8_000, dtype=np.float32), start_ms=0))
    with pytest.raises(MediaIOError) as error:
        recorder.export_audio(tmp_path / "too-large.wav", start_ms=0, end_ms=500)
    assert error.value.code == "resource_limit"
    assert not (tmp_path / "too-large.wav").exists()
    recorder.close()


def test_recorder_rejects_invalid_capture_without_ffmpeg(tmp_path) -> None:
    recorder = RealtimeMediaRecorder(tmp_path, analysis_fps=4)
    frames = synthetic_frames(2)
    recorder.add_frame(frames[0])
    with pytest.raises(MediaIOError) as error:
        recorder.add_frame(frames[0])
    assert error.value.code == "invalid_input"
    with pytest.raises(MediaIOError):
        recorder.add_audio(AudioBlock(np.zeros(100, dtype=np.float32), sample_rate=8_000))
    recorder.close()
