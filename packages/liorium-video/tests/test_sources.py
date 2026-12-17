"""视频源：FFmpeg（真实可执行文件）、Camera（fake / 缺依赖）、Screen（fake）。"""

from __future__ import annotations

import http.server
import threading

import numpy as np
import pytest
from liorium.video.sources import (
    CameraSource,
    FFmpegFileSource,
    FFmpegRealtimeSource,
    ProbeResult,
    SourceError,
    SourceUnavailableError,
    parse_source,
    probe_media,
)
from video_helpers import ffmpeg_available, make_short_video

requires_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


def test_parse_source_file(tmp_path) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"not really video")
    spec = parse_source(str(media))
    assert spec.kind == "file"
    assert spec.is_file
    assert spec.normalized.startswith("file://")
    assert spec.path == str(media.resolve())

    with pytest.raises(SourceError):
        parse_source(str(tmp_path / "missing.mp4"))


def test_parse_camera_screen_and_stream() -> None:
    camera = parse_source("camera://2")
    assert camera.kind == "camera" and camera.index == 2
    screen = parse_source("screen://1")
    assert screen.kind == "screen" and screen.index == 1
    process = parse_source("screen://process/4321")
    assert process.kind == "screen_process" and process.root_pid == 4321
    stream = parse_source("rtsp://example.invalid/live")
    assert stream.kind == "stream" and stream.scheme == "rtsp"


@pytest.mark.parametrize(
    "uri",
    ["camera://", "camera://abc", "screen://", "screen://process/0", "screen://abc", "nope"],
)
def test_parse_source_rejects_bad_forms(uri: str) -> None:
    with pytest.raises(SourceError):
        parse_source(uri)


@requires_ffmpeg
def test_ffmpeg_file_source_probe_analysis_and_audio(tmp_path) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.5)
    spec = parse_source(str(media))
    source = FFmpegFileSource(spec)
    info = source.probe()
    assert source.info.seekable is True
    assert info.width == 160 and info.height == 120
    assert source.info.audio is True
    assert source.info.duration_ms and source.info.duration_ms > 500

    fps = source.analysis_fps(4)
    frames = list(source.analysis_frames(fps=fps))
    assert len(frames) >= 2
    assert frames[0].image.shape == (120, 160, 3)
    assert frames[0].image.dtype == np.uint8
    assert [frame.timestamp_ms for frame in frames] == sorted(
        frame.timestamp_ms for frame in frames
    )

    reloaded = source.load_frame(frames[1].timestamp_ms)
    assert reloaded is not None and reloaded.image.shape == (120, 160, 3)

    blocks = list(source.audio_blocks(chunk_ms=300))
    assert blocks
    assert blocks[0].sample_rate == 16_000
    assert blocks[0].samples.dtype == np.float32
    assert sum(block.samples.size for block in blocks) > 0
    source.close()


@requires_ffmpeg
def test_ffmpeg_file_audio_rebases_nonzero_source_pts(tmp_path) -> None:
    import subprocess

    media = make_short_video(tmp_path / "base.mp4", duration_s=1.2)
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
            str(media),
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
    source = FFmpegFileSource(parse_source(str(shifted)))
    blocks = list(source.audio_blocks(chunk_ms=300))
    assert blocks[0].start_ms == 0
    assert sum(block.samples.size for block in blocks) < 24_000
    assert all(block.start_ms >= 0 for block in blocks)
    source.close()


@requires_ffmpeg
def test_ffmpeg_realtime_source_yields_frames_and_audio(tmp_path) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.0)
    spec = parse_source(str(media))
    source = FFmpegRealtimeSource(spec, analysis_fps=4)
    source.open()
    try:
        items = []
        generator = source.items()
        for _ in range(40):
            try:
                items.append(next(generator))
            except StopIteration:
                break
        frames = [item.frame for item in items if item.frame is not None]
        audio = [item.audio for item in items if item.audio is not None]
        assert frames and frames[0].image.shape == (120, 160, 3)
        assert audio
    finally:
        source.close()


@requires_ffmpeg
def test_ffmpeg_realtime_source_natural_eof_is_clean(tmp_path) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.0, faststart=True)
    source = FFmpegRealtimeSource(parse_source(str(media)), analysis_fps=4)
    source.open()
    try:
        # 自然 EOF 必须正常 StopIteration，不能把正常退出伪装成解码错误。
        items = list(source.items())
    finally:
        source.close()
    assert any(item.frame is not None for item in items)
    assert any(item.audio is not None for item in items)


@requires_ffmpeg
def test_ffmpeg_realtime_source_streams_non_range_non_faststart_mp4(tmp_path) -> None:
    from test_p4_acceptance import serve_media

    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.0, faststart=False)
    data = media.read_bytes()
    # 前提：普通 MP4 的 moov 在文件尾，不能只靠顺序读取头几个块解码。
    assert data.find(b"moov") > len(data) // 2

    throttle = max(64_000.0, media.stat().st_size / 1.5)
    with serve_media(tmp_path, throttle_bps=throttle) as base:
        source = FFmpegRealtimeSource(
            parse_source(f"{base}/clip.mp4"), analysis_fps=4
        )
        source.open()
        try:
            items = list(source.items())
        finally:
            source.close()

    assert any(item.frame is not None for item in items)
    assert any(item.audio is not None for item in items)


@requires_ffmpeg
def test_ffmpeg_realtime_source_handles_multiple_audio_streams(tmp_path) -> None:
    import subprocess

    from test_p4_acceptance import serve_media

    base_media = make_short_video(tmp_path / "base.mp4", duration_s=1.0, faststart=True)
    media = tmp_path / "multi.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(base_media),
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=16000",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-t",
            "0.8",
            str(media),
        ],
        check=True,
        capture_output=True,
    )
    streams = probe_media(str(media)).raw["streams"]
    assert len([item for item in streams if item.get("codec_type") == "audio"]) == 2

    throttle = max(64_000.0, media.stat().st_size / 1.5)
    with serve_media(tmp_path, throttle_bps=throttle) as base:
        source = FFmpegRealtimeSource(
            parse_source(f"{base}/multi.mp4"), analysis_fps=4
        )
        source.open()
        try:
            items = list(source.items())
        finally:
            source.close()

    assert any(item.frame is not None for item in items)
    assert any(item.audio is not None for item in items)


class _TruncatingHandler(http.server.BaseHTTPRequestHandler):
    """声明完整 Content-Length，但只发送一半就断开（模拟提前断流）。"""

    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - 覆写签名
        return None

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
        payload = self.server.payload  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


@requires_ffmpeg
def test_ffmpeg_realtime_source_reports_truncated_stream(tmp_path) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=2.0, faststart=True)
    payload = media.read_bytes()[: media.stat().st_size // 2]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TruncatingHandler)
    server.payload = payload  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    probe = ProbeResult(
        width=160,
        height=120,
        fps=10.0,
        duration_ms=None,
        has_video=True,
        has_audio=True,
    )
    source = FFmpegRealtimeSource(
        parse_source(f"{base}/clip.mp4"), analysis_fps=4, probe=probe
    )
    source.open()
    try:
        # 提前断流必须显式失败，不能被当成自然 EOF 后由下游报“没有有效帧”。
        with pytest.raises(SourceError, match="解码中断"):
            for _ in source.items():
                pass
    finally:
        source.close()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_camera_requires_opencv_when_missing(monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "cv2", None)
    source = CameraSource(parse_source("camera://0"), analysis_fps=2)
    with pytest.raises(SourceUnavailableError, match="OpenCV"):
        source.open()


class _FakeCapture:
    def __init__(self) -> None:
        self.released = False

    def isOpened(self) -> bool:
        return True

    def read(self):
        image = np.zeros((4, 4, 3), dtype=np.uint8)
        image[..., 0] = 10  # B
        image[..., 2] = 200  # R
        return True, image

    def release(self) -> None:
        self.released = True


class _FakeCv2:
    CAP_MSMF = 1

    def VideoCapture(self, index, backend=None):
        return _FakeCapture()


def test_camera_fake_backend_converts_rgb_and_marks_missing_audio() -> None:
    source = CameraSource(
        parse_source("camera://0"), analysis_fps=2, cv2_module=_FakeCv2()
    )
    source.open()
    try:
        item = next(source.items())
        assert item.frame is not None
        assert item.frame.image[0, 0, 0] == 200  # RGB 首通道来自 BGR 的 R
        assert source.info.audio is False
        assert source.info.audio_reason == "camera_audio_not_supported"
    finally:
        source.close()


@requires_ffmpeg
def test_probe_rejects_file_without_video(tmp_path) -> None:
    path = tmp_path / "audio-only.wav"
    import subprocess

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
            "sine=frequency=440:duration=0.3",
            str(path),
        ],
        check=True,
    )
    with pytest.raises(SourceUnavailableError):
        probe_media(str(path))
