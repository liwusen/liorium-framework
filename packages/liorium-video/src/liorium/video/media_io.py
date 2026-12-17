"""独立媒体 I/O：离线帧准确切片与不可 seek 源的实时落盘。

本模块只返回纯数据元信息，不认识 VFS / SegmentStore。离线源由 FFmpeg 解码；
实时源只消费采集时收到的 ``VideoFrame`` / ``AudioBlock``，先写入有上限的私有
spool，导出时才编码，绝不回头读取原源。
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .pipeline import AudioBlock, VideoFrame
from .sources import KILL_GRACE_SECONDS, SourceError, find_ffmpeg, find_ffprobe

SAMPLE_RATE = 16_000
SAMPLE_BYTES = 2
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MAX_VIDEO_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_AUDIO_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_EXPORT_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_FRAMES = 200_000
DEFAULT_MAX_GAPS = 1_024
_IO_CHUNK_BYTES = 64 * 1024


class MediaIOError(SourceError):
    """结构化媒体领域错误；失败时不会留下看似成功的空产物。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "media_io_failed",
        operation: str = "",
        command: list[str] | tuple[str, ...] = (),
        returncode: int | None = None,
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.operation = operation
        self.command = tuple(str(part) for part in command)
        self.returncode = returncode
        self.stderr = stderr

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "operation": self.operation,
            "command": list(self.command),
            "returncode": self.returncode,
            "stderr": self.stderr,
            "message": str(self),
        }


@dataclass(frozen=True, slots=True)
class AudioGap:
    """绝对操作时间轴上的音频缺口；导出的 WAV 在这些区间补零。"""

    start_ms: int
    end_ms: int

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, int]:
        return {"start_ms": self.start_ms, "end_ms": self.end_ms}


@dataclass(frozen=True, slots=True)
class MediaArtifact:
    """可直接映射到 MediaEntry 的标量元信息；``uri`` 是已关闭的本地文件路径。"""

    uri: str
    kind: str
    start_ms: int
    end_ms: int
    duration_ms: int
    codec: str
    size_bytes: int
    has_audio: bool
    format: str = ""
    width: int = 0
    height: int = 0
    audio_codec: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    gaps: tuple[AudioGap, ...] = ()
    truncated: bool = False
    gaps_truncated: bool = False
    complete: bool = True

    @property
    def path(self) -> Path:
        return Path(self.uri)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "kind": self.kind,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "codec": self.codec,
            "size_bytes": self.size_bytes,
            "has_audio": self.has_audio,
            "format": self.format,
            "width": self.width,
            "height": self.height,
            "audio_codec": self.audio_codec,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "gaps": [gap.to_dict() for gap in self.gaps],
            "truncated": self.truncated,
            "gaps_truncated": self.gaps_truncated,
            "complete": self.complete,
        }


@dataclass(frozen=True, slots=True)
class CaptureStats:
    frames_received: int
    frames_written: int
    dropped_frames: int
    audio_blocks: int
    audio_samples: int
    audio_bytes: int
    video_bytes: int
    end_ms: int
    gaps: tuple[AudioGap, ...]
    truncated: bool
    gaps_truncated: bool


def _cancelled(cancel: Any) -> bool:
    return cancel is not None and bool(getattr(cancel, "is_set", lambda: False)())


def _check_cancel(cancel: Any, operation: str) -> None:
    if _cancelled(cancel):
        raise MediaIOError("媒体操作已取消", code="cancelled", operation=operation)


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=KILL_GRACE_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _run_command(
    command: list[str],
    *,
    operation: str,
    timeout_s: float,
    cancel: Any = None,
) -> subprocess.CompletedProcess[bytes]:
    _check_cancel(cancel, operation)
    try:
        process = subprocess.Popen(  # noqa: S603 - 参数数组，不经 shell
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    except OSError as exc:
        raise MediaIOError(
            f"无法启动媒体工具: {exc}",
            code="process_start_failed",
            operation=operation,
            command=command,
        ) from None
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if _cancelled(cancel):
                    _stop_process(process)
                    raise MediaIOError(
                        "媒体操作已取消", code="cancelled", operation=operation, command=command
                    ) from None
                if time.monotonic() >= deadline:
                    _stop_process(process)
                    raise MediaIOError(
                        f"媒体操作超时（{timeout_s:g}s）",
                        code="timeout",
                        operation=operation,
                        command=command,
                    ) from None
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-4000:]
            raise MediaIOError(
                f"媒体工具失败（code={process.returncode}）: {detail[-400:]}",
                code="process_failed",
                operation=operation,
                command=command,
                returncode=process.returncode,
                stderr=detail,
            )
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        if process.poll() is None:  # 仅异常路径；正常 communicate 已等待退出
            _stop_process(process)


def _tools(ffmpeg: str | None, ffprobe: str | None) -> tuple[str, str]:
    try:
        return ffmpeg or find_ffmpeg(), ffprobe or find_ffprobe()
    except SourceError as exc:
        raise MediaIOError(str(exc), code="tool_unavailable", operation="locate_tools") from None


def _probe(
    path: Path, ffprobe: str, *, timeout_s: float, cancel: Any = None
) -> dict[str, Any]:
    command = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
    ]
    completed = _run_command(command, operation="probe", timeout_s=timeout_s, cancel=cancel)
    try:
        return json.loads(completed.stdout.decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError:
        raise MediaIOError("ffprobe 返回非法 JSON", code="probe_failed", operation="probe") from None


def _duration_ms(probe: dict[str, Any]) -> int:
    candidates = [(probe.get("format") or {}).get("duration")]
    candidates.extend(stream.get("duration") for stream in probe.get("streams") or [])
    for value in candidates:
        if value not in (None, "N/A"):
            try:
                return max(0, int(round(float(value) * 1000)))
            except (TypeError, ValueError):
                continue
    return 0


def _source_duration_ms(probe: dict[str, Any]) -> int:
    """源的操作时长；非零 start_time 不计入内容时长。"""

    fmt = probe.get("format") or {}
    try:
        duration = float(fmt.get("duration"))
        start = float(fmt.get("start_time") or 0)
        return max(0, int(round((duration - start) * 1000)))
    except (TypeError, ValueError):
        return _duration_ms(probe)


def _clip_gaps(
    gaps: tuple[AudioGap, ...], start_ms: int, end_ms: int
) -> tuple[AudioGap, ...]:
    return tuple(
        AudioGap(max(start_ms, gap.start_ms), min(end_ms, gap.end_ms))
        for gap in gaps
        if min(end_ms, gap.end_ms) > max(start_ms, gap.start_ms)
    )


def _probe_audio_gaps(
    path: Path,
    ffprobe: str,
    probe: dict[str, Any],
    *,
    timeout_s: float,
    cancel: Any,
) -> tuple[tuple[AudioGap, ...], bool]:
    """流式读取解码音频帧 PTS；只保留有上限的 gap，不缓存整份帧 JSON。"""

    command = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_frames",
        "-show_entries",
        "frame=pts_time,nb_samples,sample_rate",
        "-of",
        "csv=p=0",
        str(path),
    ]
    _check_cancel(cancel, "probe_audio_gaps")
    try:
        process = subprocess.Popen(  # noqa: S603 - 参数数组，不经 shell
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    except OSError as exc:
        raise MediaIOError(
            f"无法启动 ffprobe: {exc}", code="process_start_failed", operation="probe_audio_gaps"
        ) from None
    gaps: list[AudioGap] = []
    errors: list[BaseException] = []
    stderr_chunks: list[bytes] = []
    origin = 0.0
    try:
        origin = float((probe.get("format") or {}).get("start_time") or 0)
    except (TypeError, ValueError):
        pass
    total_ms = _source_duration_ms(probe)
    audio_stream = next(
        (item for item in probe.get("streams") or [] if item.get("codec_type") == "audio"), {}
    )
    decoded_rate = float(audio_stream.get("sample_rate") or SAMPLE_RATE)

    def add_gap(start_s: float, end_s: float) -> None:
        start_ms = max(0, int(round(start_s * 1000)))
        end_ms = max(start_ms, int(round(end_s * 1000)))
        if end_ms > start_ms and len(gaps) < DEFAULT_MAX_GAPS:
            gaps.append(AudioGap(start_ms, end_ms))

    def parse_packets() -> None:
        previous_end = 0.0
        stream = process.stdout
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                parts = raw.decode("ascii", errors="replace").strip().split(",")
                try:
                    pts = float(parts[0]) - origin
                    rate = float(parts[2]) if len(parts) > 2 and parts[2] else decoded_rate
                    duration = float(parts[1]) / rate
                except (ValueError, IndexError, ZeroDivisionError):
                    continue
                threshold = max(0.05, duration * 2)
                if pts - previous_end > threshold:
                    add_gap(previous_end, pts)
                previous_end = max(previous_end, pts + max(0.0, duration))
            if total_ms and total_ms / 1000 - previous_end > 0.05:
                add_gap(previous_end, total_ms / 1000)
        except (OSError, ValueError) as exc:
            if process.poll() is None:
                errors.append(exc)

    def drain_stderr() -> None:
        stream = process.stderr
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(1024)
                if not chunk:
                    return
                if sum(map(len, stderr_chunks)) < 4096:
                    stderr_chunks.append(chunk)
        except (OSError, ValueError):
            pass

    parser = threading.Thread(target=parse_packets, name="media-audio-gap-probe", daemon=True)
    stderr_reader = threading.Thread(target=drain_stderr, name="media-ffprobe-stderr", daemon=True)
    parser.start()
    stderr_reader.start()
    deadline = time.monotonic() + timeout_s
    try:
        while process.poll() is None:
            if _cancelled(cancel):
                _stop_process(process)
                raise MediaIOError("媒体操作已取消", code="cancelled", operation="probe_audio_gaps")
            if time.monotonic() >= deadline:
                _stop_process(process)
                raise MediaIOError(
                    "音频时间轴探测超时", code="timeout", operation="probe_audio_gaps", command=command
                )
            time.sleep(0.05)
        process.wait()
        parser.join(timeout=KILL_GRACE_SECONDS)
        stderr_reader.join(timeout=KILL_GRACE_SECONDS)
        if process.returncode != 0:
            detail = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()[-4000:]
            raise MediaIOError(
                f"音频时间轴探测失败: {detail[-400:]}",
                code="process_failed",
                operation="probe_audio_gaps",
                command=command,
                returncode=process.returncode,
                stderr=detail,
            )
        if errors:
            raise MediaIOError("读取音频时间轴失败", code="probe_failed", operation="probe_audio_gaps")
        truncated = total_ms > 0 and bool(gaps) and len(gaps) >= DEFAULT_MAX_GAPS
        return tuple(gaps), truncated
    finally:
        if process.poll() is None:
            _stop_process(process)
        parser.join(timeout=KILL_GRACE_SECONDS)
        stderr_reader.join(timeout=KILL_GRACE_SECONDS)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _artifact(
    path: Path,
    probe: dict[str, Any],
    *,
    kind: str,
    start_ms: int,
    end_ms: int,
    gaps: tuple[AudioGap, ...] = (),
    truncated: bool = False,
    gaps_truncated: bool = False,
) -> MediaArtifact:
    streams = probe.get("streams") or []
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if kind == "video" and video is None:
        raise MediaIOError("编码结果没有视频流", code="empty_media", operation="probe")
    if kind == "audio" and audio is None:
        raise MediaIOError("编码结果没有音频流", code="empty_media", operation="probe")
    duration = _duration_ms(probe)
    if duration <= 0:
        raise MediaIOError("编码结果时长为零", code="empty_media", operation="probe")
    primary = video if kind == "video" else audio
    fmt = str((probe.get("format") or {}).get("format_name") or "")
    return MediaArtifact(
        uri=str(path),
        kind=kind,
        start_ms=int(start_ms),
        end_ms=int(end_ms),
        duration_ms=duration,
        codec=str((primary or {}).get("codec_name") or ""),
        size_bytes=int((probe.get("format") or {}).get("size") or path.stat().st_size),
        has_audio=audio is not None,
        format="mp4" if "mp4" in fmt else "wav" if "wav" in fmt else fmt,
        width=int((video or {}).get("width") or 0),
        height=int((video or {}).get("height") or 0),
        audio_codec=str(audio.get("codec_name")) if audio is not None else None,
        sample_rate=int(audio.get("sample_rate") or 0) or None if audio is not None else None,
        channels=int(audio.get("channels") or 0) or None if audio is not None else None,
        gaps=gaps,
        truncated=truncated,
        gaps_truncated=gaps_truncated,
        complete=not gaps and not truncated and not gaps_truncated,
    )


def _temp_output(output: Path) -> Path:
    return output.with_name(f".{output.stem}.{uuid.uuid4().hex}.tmp{output.suffix}")


def _validate_range(start_ms: int, end_ms: int | None) -> None:
    if start_ms < 0 or (end_ms is not None and end_ms <= start_ms):
        raise MediaIOError("媒体区间必须满足 0 <= start_ms < end_ms", code="invalid_range")


def _replace_output(temp: Path, output: Path) -> None:
    try:
        os.replace(temp, output)
    except OSError as exc:
        raise MediaIOError(f"无法发布媒体文件: {exc}", code="publish_failed", operation="publish") from None


class OfflineMediaIO:
    """可 seek 有限文件的音频提取和帧准确 MP4 切片。"""

    def __init__(
        self,
        source: str | os.PathLike[str],
        *,
        ffmpeg: str | None = None,
        ffprobe: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output_bytes: int = DEFAULT_MAX_EXPORT_BYTES,
    ) -> None:
        try:
            self.source = Path(source).expanduser().resolve(strict=True)
        except OSError as exc:
            raise MediaIOError(f"离线媒体不存在: {exc}", code="source_unavailable") from None
        if not self.source.is_file():
            raise MediaIOError("离线媒体不是普通文件", code="source_unavailable")
        if timeout_s <= 0 or max_output_bytes <= 0:
            raise MediaIOError("timeout_s / max_output_bytes 必须 > 0", code="invalid_input")
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe
        self.timeout_s = float(timeout_s)
        self.max_output_bytes = int(max_output_bytes)
        self._source_probe: dict[str, Any] | None = None
        self._audio_gaps: tuple[AudioGap, ...] | None = None
        self._audio_gaps_truncated = False

    def _probe_source(self, cancel: Any = None) -> dict[str, Any]:
        if self._source_probe is None:
            _, ffprobe = _tools(self._ffmpeg, self._ffprobe)
            probe = _probe(self.source, ffprobe, timeout_s=self.timeout_s, cancel=cancel)
            if not any(item.get("codec_type") == "video" for item in probe.get("streams") or []):
                raise MediaIOError("离线媒体没有视频流", code="video_unavailable")
            self._source_probe = probe
        return self._source_probe

    def _source_audio_gaps(self, cancel: Any) -> tuple[tuple[AudioGap, ...], bool]:
        if self._audio_gaps is None:
            _, ffprobe = _tools(self._ffmpeg, self._ffprobe)
            probe = self._probe_source(cancel)
            self._audio_gaps, self._audio_gaps_truncated = _probe_audio_gaps(
                self.source, ffprobe, probe, timeout_s=self.timeout_s, cancel=cancel
            )
        return self._audio_gaps, self._audio_gaps_truncated

    def _prepare(self, output_path: str | os.PathLike[str]) -> tuple[Path, Path]:
        output = Path(output_path).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        if output == self.source:
            raise MediaIOError("输出不能覆盖输入源", code="invalid_output")
        return output, _temp_output(output)

    def export_audio(
        self,
        output_path: str | os.PathLike[str],
        *,
        start_ms: int = 0,
        end_ms: int | None = None,
        cancel: Any = None,
    ) -> MediaArtifact:
        """提取完整或区间 16 kHz mono PCM WAV；无源音轨时显式失败。"""

        _validate_range(start_ms, end_ms)
        probe = self._probe_source(cancel)
        if not any(item.get("codec_type") == "audio" for item in probe.get("streams") or []):
            raise MediaIOError("源没有音轨，不生成伪造静音", code="audio_unavailable", operation="audio")
        source_duration = _source_duration_ms(probe)
        if source_duration and start_ms >= source_duration:
            raise MediaIOError("音频区间超出源时长", code="invalid_range", operation="audio")
        if end_ms is not None and source_duration and end_ms > source_duration + 20:
            raise MediaIOError("音频区间超出源时长", code="invalid_range", operation="audio")
        actual_end = end_ms if end_ms is not None else source_duration
        all_gaps, gaps_truncated = self._source_audio_gaps(cancel)
        gaps = _clip_gaps(all_gaps, start_ms, actual_end) if actual_end else ()
        output, temp = self._prepare(output_path)
        ffmpeg, ffprobe = _tools(self._ffmpeg, self._ffprobe)
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(self.source)]
        if start_ms:
            command += ["-ss", f"{start_ms / 1000:.6f}"]
        if actual_end:
            command += ["-t", f"{(actual_end - start_ms) / 1000:.6f}"]
        audio_filter = "aresample=16000:async=1:first_pts=0,asetpts=PTS-STARTPTS"
        if actual_end:
            audio_filter += f",apad=whole_dur={(actual_end - start_ms) / 1000:.6f}"
        command += [
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            audio_filter,
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            "-fs",
            str(self.max_output_bytes),
            "-f",
            "wav",
            str(temp),
        ]
        try:
            _run_command(command, operation="audio", timeout_s=self.timeout_s, cancel=cancel)
            result_probe = _probe(temp, ffprobe, timeout_s=self.timeout_s, cancel=cancel)
            artifact = _artifact(
                output,
                result_probe,
                kind="audio",
                start_ms=start_ms,
                end_ms=actual_end or start_ms + _duration_ms(result_probe),
                gaps=gaps,
                gaps_truncated=gaps_truncated,
            )
            _check_cancel(cancel, "audio")
            _replace_output(temp, output)
            return artifact
        except Exception:
            temp.unlink(missing_ok=True)
            raise

    def export_video(
        self,
        output_path: str | os.PathLike[str],
        *,
        start_ms: int,
        end_ms: int,
        cancel: Any = None,
    ) -> MediaArtifact:
        """按操作时间轴导出 H.264 MP4；有源音轨时附带 16 kHz mono AAC。"""

        _validate_range(start_ms, end_ms)
        probe = self._probe_source(cancel)
        source_duration = _source_duration_ms(probe)
        if source_duration and (start_ms >= source_duration or end_ms > source_duration + 20):
            raise MediaIOError("视频区间超出源时长", code="invalid_range", operation="video")
        has_audio = any(item.get("codec_type") == "audio" for item in probe.get("streams") or [])
        all_gaps, gaps_truncated = self._source_audio_gaps(cancel) if has_audio else ((), False)
        gaps = _clip_gaps(all_gaps, start_ms, end_ms)
        output, temp = self._prepare(output_path)
        ffmpeg, ffprobe = _tools(self._ffmpeg, self._ffprobe)
        duration = (end_ms - start_ms) / 1000
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(self.source),
            "-ss",
            f"{start_ms / 1000:.6f}",
            "-t",
            f"{duration:.6f}",
            "-map",
            "0:v:0",
        ]
        if has_audio:
            command += ["-map", "0:a:0"]
        else:
            command += ["-an"]
        command += [
            "-vf",
            "setpts=PTS-STARTPTS,pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-fps_mode",
            "cfr",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            "1000",
        ]
        if has_audio:
            command += [
                "-af",
                f"aresample=16000:async=1:first_pts=0,asetpts=PTS-STARTPTS,apad=whole_dur={duration:.6f}",
                "-c:a",
                "aac",
                "-ar",
                "16000",
                "-ac",
                "1",
            ]
        command += [
            "-movflags",
            "+faststart",
            "-fs",
            str(self.max_output_bytes),
            "-f",
            "mp4",
            str(temp),
        ]
        try:
            _run_command(command, operation="video", timeout_s=self.timeout_s, cancel=cancel)
            result_probe = _probe(temp, ffprobe, timeout_s=self.timeout_s, cancel=cancel)
            artifact = _artifact(
                output,
                result_probe,
                kind="video",
                start_ms=start_ms,
                end_ms=end_ms,
                gaps=gaps,
                gaps_truncated=gaps_truncated,
            )
            _check_cancel(cancel, "video")
            _replace_output(temp, output)
            return artifact
        except Exception:
            temp.unlink(missing_ok=True)
            raise


class RealtimeMediaRecorder:
    """采集期 spool + 独立导出；内存固定，磁盘与单次导出均有硬上限。

    原始帧为 RGB24，音频为绝对时间轴补零后的 s16le。达到上限后继续统计输入，
    但产物的 ``truncated`` / ``complete`` 会明确反映缺失，不假装完整。
    """

    def __init__(
        self,
        work_dir: str | os.PathLike[str],
        *,
        analysis_fps: float,
        ffmpeg: str | None = None,
        ffprobe: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_video_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
        max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
        max_export_bytes: int = DEFAULT_MAX_EXPORT_BYTES,
        max_frames: int = DEFAULT_MAX_FRAMES,
        max_gaps: int = DEFAULT_MAX_GAPS,
    ) -> None:
        if analysis_fps <= 0:
            raise MediaIOError("analysis_fps 必须 > 0", code="invalid_input")
        if min(max_video_bytes, max_audio_bytes, max_export_bytes, max_frames, max_gaps) <= 0:
            raise MediaIOError("媒体资源上限必须 > 0", code="invalid_input")
        if timeout_s <= 0:
            raise MediaIOError("timeout_s 必须 > 0", code="invalid_input")
        root = Path(work_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        self._root = root / f".media-recorder-{uuid.uuid4().hex}"
        self._root.mkdir()
        self.analysis_fps = float(analysis_fps)
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe
        self.timeout_s = float(timeout_s)
        self.max_video_bytes = int(max_video_bytes)
        self.max_audio_bytes = int(max_audio_bytes)
        self.max_export_bytes = int(max_export_bytes)
        self.max_frames = int(max_frames)
        self.max_gaps = int(max_gaps)
        self._video_path = self._root / "frames.rgb"
        self._index_path = self._root / "frames.idx"
        self._audio_path = self._root / "audio.pcm"
        self._video_path.touch()
        self._index_path.touch()
        self._audio_path.touch()
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._closed = False
        self._frame_shape: tuple[int, int] | None = None
        self._frame_size = 0
        self._frames_received = 0
        self._frames_written = 0
        self._dropped_frames = 0
        self._last_frame_timestamp = -1
        self._last_frame_end = 0
        self._first_dropped_frame: int | None = None
        self._last_dropped_frame: int | None = None
        self._audio_blocks = 0
        self._real_audio_samples = 0
        self._audio_samples = 0
        self._last_audio_end = 0
        self._audio_truncated_at: int | None = None
        self._gaps: list[AudioGap] = []
        self._gaps_truncated = False

    def _check_open(self) -> None:
        if self._closed:
            raise MediaIOError("录制器已关闭", code="closed")
        _check_cancel(self._cancel, "capture")

    @staticmethod
    def _ms_to_samples(value_ms: int) -> int:
        return int(round(value_ms * SAMPLE_RATE / 1000))

    def _samples_to_ms(self, value: int) -> int:
        return int(round(value * 1000 / SAMPLE_RATE))

    def _operation_end(self) -> int:
        return max(self._last_frame_end, self._last_audio_end)

    def _add_gap(self, start_ms: int, end_ms: int) -> None:
        if end_ms <= start_ms:
            return
        if self._gaps and self._gaps[-1].end_ms == start_ms:
            previous = self._gaps[-1]
            self._gaps[-1] = AudioGap(previous.start_ms, end_ms)
            return
        if len(self._gaps) >= self.max_gaps:
            self._gaps_truncated = True
            return
        self._gaps.append(AudioGap(start_ms, end_ms))

    @staticmethod
    def _write_zeros(stream: Any, byte_count: int, cancel: Any) -> None:
        zeros = bytes(min(_IO_CHUNK_BYTES, byte_count))
        remaining = byte_count
        while remaining:
            _check_cancel(cancel, "capture")
            chunk = zeros[: min(len(zeros), remaining)]
            stream.write(chunk)
            remaining -= len(chunk)

    def add_audio(self, block: AudioBlock) -> None:
        """记录一块 16 kHz 音频；首块偏移和块间缺口按绝对时间轴补零。"""

        with self._lock:
            self._check_open()
            if block.sample_rate != SAMPLE_RATE:
                raise MediaIOError("实时 AudioBlock 必须为 16 kHz", code="invalid_input", operation="capture")
            samples = np.asarray(block.samples)
            if samples.ndim != 1:
                raise MediaIOError("实时 AudioBlock 必须为 mono", code="invalid_input", operation="capture")
            if samples.size == 0:
                return
            start_sample = self._ms_to_samples(int(block.start_ms))
            if start_sample < 0:
                raise MediaIOError("AudioBlock.start_ms 不能为负", code="invalid_input", operation="capture")
            if start_sample < self._audio_samples - samples.size:
                raise MediaIOError("AudioBlock 时间轴不能倒退", code="invalid_input", operation="capture")
            self._audio_blocks += 1
            with self._audio_path.open("r+b") as stream:
                stream.seek(0, os.SEEK_END)
                if start_sample > self._audio_samples:
                    gap_samples = start_sample - self._audio_samples
                    allowed = min(gap_samples * SAMPLE_BYTES, max(0, self.max_audio_bytes - self._audio_samples * SAMPLE_BYTES))
                    self._write_zeros(stream, allowed, self._cancel)
                    written = allowed // SAMPLE_BYTES
                    self._add_gap(self._samples_to_ms(self._audio_samples), self._samples_to_ms(self._audio_samples + written))
                    self._audio_samples += written
                    if written < gap_samples:
                        self._audio_truncated_at = self._samples_to_ms(self._audio_samples)
                        self._last_audio_end = max(self._last_audio_end, int(block.end_ms or block.start_ms))
                        return
                overlap = max(0, self._audio_samples - start_sample)
                remaining = samples[overlap:]
                offset = 0
                while offset < remaining.size:
                    if self._audio_samples * SAMPLE_BYTES >= self.max_audio_bytes:
                        self._audio_truncated_at = self._samples_to_ms(self._audio_samples)
                        break
                    _check_cancel(self._cancel, "capture")
                    count = min(_IO_CHUNK_BYTES // SAMPLE_BYTES, remaining.size - offset)
                    count = min(count, (self.max_audio_bytes - self._audio_samples * SAMPLE_BYTES) // SAMPLE_BYTES)
                    if count <= 0:
                        self._audio_truncated_at = self._samples_to_ms(self._audio_samples)
                        break
                    pcm = np.rint(np.clip(remaining[offset : offset + count], -1.0, 1.0) * 32767).astype("<i2")
                    stream.write(memoryview(pcm))
                    self._audio_samples += count
                    self._real_audio_samples += count
                    offset += count
            self._last_audio_end = max(
                self._last_audio_end,
                int(block.start_ms) + self._samples_to_ms(samples.size),
            )

    def add_frame(self, frame: VideoFrame) -> None:
        """记录一张采集帧；帧形状必须固定，时间戳必须严格递增。"""

        with self._lock:
            self._check_open()
            image = np.asarray(frame.image)
            if image.ndim != 3 or image.shape[2] != 3 or image.dtype != np.uint8:
                raise MediaIOError("VideoFrame.image 必须为 RGB uint8", code="invalid_input", operation="capture")
            height, width = int(image.shape[0]), int(image.shape[1])
            if min(height, width) <= 0:
                raise MediaIOError("VideoFrame 尺寸不能为空", code="invalid_input", operation="capture")
            shape = (height, width)
            if self._frame_shape is None:
                self._frame_shape = shape
                self._frame_size = height * width * 3
            elif shape != self._frame_shape:
                raise MediaIOError("实时录制期间帧尺寸不能变化", code="invalid_input", operation="capture")
            timestamp = int(frame.timestamp_ms)
            if timestamp < 0 or timestamp <= self._last_frame_timestamp:
                raise MediaIOError("VideoFrame.timestamp_ms 必须非负且严格递增", code="invalid_input", operation="capture")
            self._frames_received += 1
            self._last_frame_timestamp = timestamp
            self._last_frame_end = max(self._last_frame_end, timestamp + int(round(1000 / self.analysis_fps)))
            allowed = (
                self._frames_written < self.max_frames
                and self._frames_written * self._frame_size <= self.max_video_bytes - self._frame_size
            )
            if not allowed:
                self._dropped_frames += 1
                if self._first_dropped_frame is None:
                    self._first_dropped_frame = timestamp
                self._last_dropped_frame = timestamp
                return
            contiguous = np.ascontiguousarray(image)
            with self._video_path.open("ab") as video, self._index_path.open("ab") as index:
                video.write(memoryview(contiguous))
                index.write(struct.pack("<q", timestamp))
            self._frames_written += 1

    def _timestamp_at(self, index: int, stream: Any) -> int:
        stream.seek(index * 8)
        data = stream.read(8)
        if len(data) != 8:
            raise MediaIOError("帧索引损坏", code="spool_corrupt", operation="video")
        return int(struct.unpack("<q", data)[0])

    def _lower_bound(self, timestamp_ms: int) -> int:
        with self._index_path.open("rb") as stream:
            low, high = 0, self._frames_written
            while low < high:
                middle = (low + high) // 2
                if self._timestamp_at(middle, stream) < timestamp_ms:
                    low = middle + 1
                else:
                    high = middle
            return low

    def _range_gaps(self, start_ms: int, end_ms: int, raw_end_ms: int) -> tuple[AudioGap, ...]:
        gaps: list[AudioGap] = []
        for gap in self._gaps:
            start, end = max(start_ms, gap.start_ms), min(end_ms, gap.end_ms)
            if end > start:
                gaps.append(AudioGap(start, end))
        if raw_end_ms < end_ms:
            gaps.append(AudioGap(max(start_ms, raw_end_ms), end_ms))
        return tuple(gaps)

    def _materialize_audio(self, path: Path, start_ms: int, end_ms: int, cancel: Any) -> None:
        start_sample = self._ms_to_samples(start_ms)
        end_sample = self._ms_to_samples(end_ms)
        total_bytes = (end_sample - start_sample) * SAMPLE_BYTES
        if total_bytes > self.max_export_bytes:
            raise MediaIOError("音频导出超过 max_export_bytes", code="resource_limit", operation="audio")
        with self._audio_path.open("rb") as source, path.open("wb") as target:
            available_start = min(start_sample, self._audio_samples)
            available_end = min(end_sample, self._audio_samples)
            if available_end > available_start:
                source.seek(available_start * SAMPLE_BYTES)
                remaining = (available_end - available_start) * SAMPLE_BYTES
                while remaining:
                    _check_cancel(cancel, "audio")
                    chunk = source.read(min(_IO_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise MediaIOError("音频 spool 提前结束", code="spool_corrupt", operation="audio")
                    target.write(chunk)
                    remaining -= len(chunk)
            self._write_zeros(target, total_bytes - max(0, available_end - available_start) * SAMPLE_BYTES, cancel)

    def _combine_cancel(self, cancel: Any) -> Any:
        recorder = self

        class CombinedCancel:
            def is_set(self) -> bool:
                return recorder._cancel.is_set() or _cancelled(cancel)

        return CombinedCancel()

    def _export_audio_locked(
        self,
        output_path: str | os.PathLike[str],
        *,
        start_ms: int,
        end_ms: int | None,
        cancel: Any,
    ) -> MediaArtifact:
        _validate_range(start_ms, end_ms)
        if self._real_audio_samples <= 0:
            raise MediaIOError("采集期间没有音轨，不生成伪造静音", code="audio_unavailable", operation="audio")
        actual_end = self._operation_end() if end_ms is None else end_ms
        if actual_end <= start_ms:
            raise MediaIOError("录制时间轴为空", code="empty_media", operation="audio")
        combined = self._combine_cancel(cancel)
        output = Path(output_path).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        temp = _temp_output(output)
        raw = self._root / f"audio-{uuid.uuid4().hex}.pcm"
        ffmpeg, ffprobe = _tools(self._ffmpeg, self._ffprobe)
        raw_end = self._samples_to_ms(self._audio_samples)
        gaps = self._range_gaps(start_ms, actual_end, raw_end)
        truncated = self._audio_truncated_at is not None and actual_end > self._audio_truncated_at
        try:
            self._materialize_audio(raw, start_ms, actual_end, combined)
            command = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-f",
                "s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-i",
                str(raw),
                "-c:a",
                "pcm_s16le",
                "-fs",
                str(self.max_export_bytes),
                "-f",
                "wav",
                str(temp),
            ]
            _run_command(command, operation="audio", timeout_s=self.timeout_s, cancel=combined)
            probe = _probe(temp, ffprobe, timeout_s=self.timeout_s, cancel=combined)
            artifact = _artifact(
                output,
                probe,
                kind="audio",
                start_ms=start_ms,
                end_ms=actual_end,
                gaps=gaps,
                truncated=truncated,
                gaps_truncated=self._gaps_truncated,
            )
            _check_cancel(combined, "audio")
            _replace_output(temp, output)
            return artifact
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        finally:
            raw.unlink(missing_ok=True)

    def export_audio(
        self,
        output_path: str | os.PathLike[str],
        *,
        start_ms: int = 0,
        end_ms: int | None = None,
        cancel: Any = None,
    ) -> MediaArtifact:
        """导出任意已采集区间的 WAV；省略 end_ms 时导出完整操作音频。"""

        with self._lock:
            self._check_open()
            return self._export_audio_locked(output_path, start_ms=start_ms, end_ms=end_ms, cancel=cancel)

    def _materialize_video(self, path: Path, start_ms: int, end_ms: int, cancel: Any) -> int:
        first_candidate = self._lower_bound(start_ms)
        first = first_candidate if first_candidate < self._frames_written and self._timestamp_at_file(first_candidate) == start_ms else max(0, first_candidate - 1)
        stop = self._lower_bound(end_ms)
        if first >= self._frames_written or (first == stop and self._timestamp_at_file(first) >= end_ms):
            raise MediaIOError("区间没有已采集视频帧", code="empty_media", operation="video")
        count = max(1, stop - first)
        byte_count = count * self._frame_size
        if byte_count > self.max_export_bytes:
            raise MediaIOError("视频导出超过 max_export_bytes", code="resource_limit", operation="video")
        with self._video_path.open("rb") as source, path.open("wb") as target:
            source.seek(first * self._frame_size)
            remaining = byte_count
            while remaining:
                _check_cancel(cancel, "video")
                chunk = source.read(min(_IO_CHUNK_BYTES, remaining))
                if not chunk:
                    raise MediaIOError("视频 spool 提前结束", code="spool_corrupt", operation="video")
                target.write(chunk)
                remaining -= len(chunk)
        return count

    def _timestamp_at_file(self, index: int) -> int:
        with self._index_path.open("rb") as stream:
            return self._timestamp_at(index, stream)

    def export_video(
        self,
        output_path: str | os.PathLike[str],
        *,
        start_ms: int,
        end_ms: int,
        cancel: Any = None,
    ) -> MediaArtifact:
        """从采集 spool 导出真实 H.264 MP4，而不是对原不可 seek 源二次读取。"""

        with self._lock:
            self._check_open()
            _validate_range(start_ms, end_ms)
            if self._frame_shape is None or self._frames_written == 0:
                raise MediaIOError("没有已采集视频帧", code="empty_media", operation="video")
            combined = self._combine_cancel(cancel)
            output = Path(output_path).expanduser().resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            temp = _temp_output(output)
            raw = self._root / f"video-{uuid.uuid4().hex}.rgb"
            audio_path = self._root / f"mux-{uuid.uuid4().hex}.wav"
            audio_artifact: MediaArtifact | None = None
            ffmpeg, ffprobe = _tools(self._ffmpeg, self._ffprobe)
            height, width = self._frame_shape
            duration = (end_ms - start_ms) / 1000
            video_truncated = (
                self._first_dropped_frame is not None
                and self._last_dropped_frame is not None
                and end_ms > self._first_dropped_frame
                and start_ms <= self._last_dropped_frame
            )
            try:
                self._materialize_video(raw, start_ms, end_ms, combined)
                if self._real_audio_samples > 0:
                    audio_artifact = self._export_audio_locked(
                        audio_path, start_ms=start_ms, end_ms=end_ms, cancel=combined
                    )
                command = [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-y",
                    "-f",
                    "rawvideo",
                    "-pixel_format",
                    "rgb24",
                    "-video_size",
                    f"{width}x{height}",
                    "-framerate",
                    f"{self.analysis_fps:g}",
                    "-i",
                    str(raw),
                ]
                if audio_artifact is not None:
                    command += ["-i", str(audio_path)]
                command += ["-map", "0:v:0"]
                if audio_artifact is not None:
                    command += ["-map", "1:a:0"]
                else:
                    command += ["-an"]
                command += [
                    "-vf",
                    f"setpts=N/({self.analysis_fps:g}*TB),tpad=stop_mode=clone:stop_duration={duration:.6f},pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-t",
                    f"{duration:.6f}",
                    "-fps_mode",
                    "cfr",
                    "-r",
                    f"{self.analysis_fps:g}",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-pix_fmt",
                    "yuv420p",
                    "-video_track_timescale",
                    "1000",
                ]
                if audio_artifact is not None:
                    command += ["-c:a", "aac", "-ar", "16000", "-ac", "1"]
                command += [
                    "-movflags",
                    "+faststart",
                    "-fs",
                    str(self.max_export_bytes),
                    "-f",
                    "mp4",
                    str(temp),
                ]
                _run_command(command, operation="video", timeout_s=self.timeout_s, cancel=combined)
                probe = _probe(temp, ffprobe, timeout_s=self.timeout_s, cancel=combined)
                gaps = audio_artifact.gaps if audio_artifact is not None else ()
                truncated = video_truncated or bool(audio_artifact and audio_artifact.truncated)
                artifact = _artifact(
                    output,
                    probe,
                    kind="video",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    gaps=gaps,
                    truncated=truncated,
                    gaps_truncated=self._gaps_truncated,
                )
                _check_cancel(combined, "video")
                _replace_output(temp, output)
                return artifact
            except Exception:
                temp.unlink(missing_ok=True)
                raise
            finally:
                raw.unlink(missing_ok=True)
                audio_path.unlink(missing_ok=True)

    def stats(self) -> CaptureStats:
        with self._lock:
            return CaptureStats(
                frames_received=self._frames_received,
                frames_written=self._frames_written,
                dropped_frames=self._dropped_frames,
                audio_blocks=self._audio_blocks,
                audio_samples=self._real_audio_samples,
                audio_bytes=self._audio_samples * SAMPLE_BYTES,
                video_bytes=self._frames_written * self._frame_size,
                end_ms=self._operation_end(),
                gaps=tuple(self._gaps),
                truncated=self._dropped_frames > 0 or self._audio_truncated_at is not None or self._gaps_truncated,
                gaps_truncated=self._gaps_truncated,
            )

    def cancel(self) -> None:
        """取消采集和正在运行的 FFmpeg；等待方收到 ``code='cancelled'``。"""

        self._cancel.set()

    def close(self) -> None:
        """等待当前导出收尾并删除私有 spool；不会留下打开的 Windows 句柄。"""

        self.cancel()
        with self._lock:
            if self._closed:
                return
            try:
                shutil.rmtree(self._root)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise MediaIOError(f"清理媒体 spool 失败: {exc}", code="cleanup_failed", operation="close") from None
            self._closed = True

    def __enter__(self) -> RealtimeMediaRecorder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


__all__ = [
    "DEFAULT_MAX_AUDIO_BYTES",
    "DEFAULT_MAX_EXPORT_BYTES",
    "DEFAULT_MAX_FRAMES",
    "DEFAULT_MAX_GAPS",
    "DEFAULT_MAX_VIDEO_BYTES",
    "DEFAULT_TIMEOUT_S",
    "SAMPLE_RATE",
    "AudioGap",
    "CaptureStats",
    "MediaArtifact",
    "MediaIOError",
    "OfflineMediaIO",
    "RealtimeMediaRecorder",
]
