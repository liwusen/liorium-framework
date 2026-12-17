"""视频源：FFmpeg 受管子进程、OpenCV 摄像头、Windows 屏幕/进程树。

设计约束（计划 §11）：

- Source 只输出内部 ``VideoFrame`` / ``AudioBlock`` 与元数据；不理解 VFS、Agent 或
  分段策略。
- FFmpeg 一律走**受管子进程**：父进程只读管道，进程在 ``close()`` 时 terminate→kill，
  不留下孤儿。
- 本地有限文件走离线 ``FFmpegFileSource``（可 seek，两遍处理）；网络流只走实时。
- CameraSource 音频不可用时**明确标记**（``audio_reason``），不伪造系统声音。
- Windows 屏幕/进程树捕获在 ``windows_screen``；非 Windows 明确抛
  :class:`UnsupportedPlatformError`，不降级成全屏截图。
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import numpy as np

from .pipeline import AudioBlock, VideoFrame

#: FFmpeg 子进程从 terminate 到 kill 的宽限（秒）。
KILL_GRACE_SECONDS = 2.0
#: 音频块长度（毫秒）；16 kHz 单声道 s16le。
AUDIO_CHUNK_MS = 500
#: 实时源内部有界队列的硬上限（帧 / 音频共享）；不跟宿主策略混用。
SOURCE_QUEUE_MAX = 8
#: 摄像头连续读失败多少次后终止（不无限重试）。
CAMERA_MAX_FAILURES = 30

_SCHEME_RE = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<rest>.*)$", re.DOTALL)
_PROCESS_SCREEN_RE = re.compile(r"^process/(?P<pid>\d+)$")


class SourceError(RuntimeError):
    """视频源通用错误（打开失败、解码中断、参数非法）。"""


class SourceUnavailableError(SourceError):
    """源不可用：依赖 / 可执行文件 / 设备缺失。"""


class SourceClosedError(SourceError):
    """源已经关闭，不能继续读。"""


class UnsupportedPlatformError(SourceError):
    """当前平台不支持该源（例如非 Windows 的 screen://process）。"""


class CaptureUnavailableError(SourceUnavailableError):
    """平台支持但原生捕获能力不可用（未安装 WGC / WASAPI 适配层）。"""


class AudioUnavailableError(SourceUnavailableError):
    """音频采集不可用；调用方应记录原因，而不是假装无声是正常。"""


# ---------------------------------------------------------------------------
# 源描述与探测
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """标准化后的源。``normalized`` 用于同一 Agent 的同源去重。"""

    scheme: str
    kind: str
    """``file`` / ``camera`` / ``screen`` / ``screen_process`` / ``stream``。"""
    normalized: str
    raw: str
    path: str | None = None
    index: int | None = None
    root_pid: int | None = None

    @property
    def is_file(self) -> bool:
        return self.kind == "file"

    @property
    def is_realtime(self) -> bool:
        return self.kind != "file"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.scheme,
            "kind": self.kind,
            "normalized": self.normalized,
            "path": self.path,
            "index": self.index,
            "root_pid": self.root_pid,
        }


@dataclass(frozen=True, slots=True)
class SourceInfo:
    uri: str
    kind: str
    width: int = 0
    height: int = 0
    fps: float | None = None
    duration_ms: int | None = None
    seekable: bool = False
    audio: bool = False
    audio_reason: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "kind": self.kind,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "duration_ms": self.duration_ms,
            "seekable": self.seekable,
            "audio": self.audio,
            "audio_reason": self.audio_reason,
            "metadata": dict(self.metadata),
        }


@dataclass(slots=True)
class SourceItem:
    """实时源的一项：帧或音频块；``event`` 用于窗口切换等状态事件。"""

    frame: VideoFrame | None = None
    audio: AudioBlock | None = None
    event: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)


def parse_source(uri: str) -> SourceSpec:
    """解析 ``file://`` / ``camera://N`` / ``screen://N`` / ``screen://process/<pid>`` 等。

    裸路径（存在的本地文件）按 ``file`` 处理；其余带 scheme 的串交给 FFmpeg 网络流。
    非法参数整次拒绝，不猜。
    """

    raw = str(uri or "").strip()
    if not raw:
        raise SourceError("source 不能为空")
    match = _SCHEME_RE.match(raw)
    if not match:
        path = Path(raw).expanduser()
        if not path.exists():
            raise SourceError(f"source 不存在或不是带 scheme 的 URL: {raw!r}")
        return _file_spec(raw, path)
    scheme = match.group("scheme").lower()
    rest = match.group("rest")

    if scheme == "file":
        path = _path_from_file_uri(raw, rest)
        return _file_spec(raw, path)
    if scheme == "camera":
        index_text = rest.strip().strip("/")
        if not index_text:
            raise SourceError("camera:// 需要设备序号，例如 camera://0")
        try:
            index = int(index_text)
        except ValueError:
            raise SourceError(f"camera:// 序号必须是整数: {rest!r}") from None
        if index < 0:
            raise SourceError("camera:// 序号不能为负")
        return SourceSpec(
            scheme="camera",
            kind="camera",
            normalized=f"camera://{index}",
            raw=raw,
            index=index,
        )
    if scheme == "screen":
        target = rest.strip().strip("/")
        if not target:
            raise SourceError("screen:// 需要显示器序号或 process/<pid>")
        process = _PROCESS_SCREEN_RE.match(target)
        if process:
            pid = int(process.group("pid"))
            if pid <= 0:
                raise SourceError("screen://process/<pid> 的 pid 必须 > 0")
            return SourceSpec(
                scheme="screen",
                kind="screen_process",
                normalized=f"screen://process/{pid}",
                raw=raw,
                root_pid=pid,
            )
        try:
            index = int(target)
        except ValueError:
            raise SourceError(
                f"screen:// 只接受显示器序号或 process/<pid>: {target!r}"
            ) from None
        if index < 0:
            raise SourceError("screen:// 显示器序号不能为负")
        return SourceSpec(
            scheme="screen",
            kind="screen",
            normalized=f"screen://{index}",
            raw=raw,
            index=index,
        )
    # 其余 scheme（rtsp/rtmp/http/...）原样交给 FFmpeg；由宿主 allowed_schemes 把关。
    return SourceSpec(
        scheme=scheme,
        kind="stream",
        normalized=raw if "://" in raw else f"{scheme}://{rest}",
        raw=raw,
    )


def _file_spec(raw: str, path: Path) -> SourceSpec:
    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError as exc:
        raise SourceUnavailableError(f"文件源不可用: {path}: {exc}") from None
    if not resolved.is_file():
        raise SourceUnavailableError(f"文件源不是普通文件: {resolved}")
    text = resolved.as_posix()
    return SourceSpec(
        scheme="file",
        kind="file",
        normalized=f"file://{text.casefold()}",
        raw=raw,
        path=str(resolved),
    )


def _path_from_file_uri(raw: str, rest: str) -> Path:
    parsed = urlparse(raw)
    path_text = unquote(parsed.path) if parsed.path else unquote(rest)
    # Windows: file:///D:/x → /D:/x；去掉前导斜杠。
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", path_text):
        path_text = path_text[1:]
    if not path_text:
        raise SourceError(f"file:// 缺少路径: {raw!r}")
    return Path(path_text)


# ---------------------------------------------------------------------------
# FFmpeg / ffprobe
# ---------------------------------------------------------------------------


def find_ffmpeg() -> str:
    """定位 ffmpeg 可执行文件；``LIORIUM_FFMPEG`` 优先。"""

    override = os.environ.get("LIORIUM_FFMPEG", "").strip()
    if override:
        path = shutil.which(override) or override
        if Path(path).exists():
            return path
        raise SourceUnavailableError(f"LIORIUM_FFMPEG 指向的 ffmpeg 不存在: {override}")
    found = shutil.which("ffmpeg")
    if not found:
        raise SourceUnavailableError(
            "找不到 ffmpeg：请安装 FFmpeg 或设置 LIORIUM_FFMPEG 指向可执行文件"
        )
    return found


def find_ffprobe() -> str:
    override = os.environ.get("LIORIUM_FFPROBE", "").strip()
    if override:
        path = shutil.which(override) or override
        if Path(path).exists():
            return path
        raise SourceUnavailableError(f"LIORIUM_FFPROBE 指向的 ffprobe 不存在: {override}")
    found = shutil.which("ffprobe")
    if not found:
        raise SourceUnavailableError(
            "找不到 ffprobe：请安装 FFmpeg 或设置 LIORIUM_FFPROBE 指向可执行文件"
        )
    return found


@dataclass(frozen=True, slots=True)
class ProbeResult:
    width: int
    height: int
    fps: float | None
    duration_ms: int | None
    has_video: bool
    has_audio: bool
    format_name: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


def probe_media(target: str, *, timeout: float = 20.0) -> ProbeResult:
    """用 ffprobe 读流信息；失败抛 :class:`SourceUnavailableError`。"""

    ffprobe = find_ffprobe()
    command = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        "-i",
        target,
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceUnavailableError(f"ffprobe 执行失败: {exc}") from None
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise SourceUnavailableError(f"ffprobe 无法读取 {target!r}: {detail[:400]}")
    try:
        data = json.loads(completed.stdout.decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError as exc:
        raise SourceUnavailableError(f"ffprobe 输出不是 JSON: {exc}") from None
    streams = data.get("streams") or []
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if video is None:
        raise SourceUnavailableError(f"{target!r} 没有视频流")
    fps = _parse_rate(video.get("avg_frame_rate") or video.get("r_frame_rate"))
    duration = video.get("duration") or (data.get("format") or {}).get("duration")
    duration_ms: int | None = None
    if duration not in (None, "N/A"):
        try:
            duration_ms = max(0, int(float(duration) * 1000))
        except (TypeError, ValueError):
            duration_ms = None
    return ProbeResult(
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=fps,
        duration_ms=duration_ms,
        has_video=True,
        has_audio=audio is not None,
        format_name=str((data.get("format") or {}).get("format_name") or ""),
        raw=data,
    )


def _parse_rate(value: Any) -> float | None:
    if not value or value == "N/A":
        return None
    text = str(value)
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            denominator = float(den)
            return float(num) / denominator if denominator else None
        except ValueError:
            return None
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 受管子进程 / 读取线程
# ---------------------------------------------------------------------------


class ManagedProcess:
    """一个 ffmpeg 子进程：stdout 管道 + terminate→kill 收尾。"""

    def __init__(self, command: list[str], *, stderr_limit: int = 4096) -> None:
        self.command = list(command)
        try:
            self.process = subprocess.Popen(  # noqa: S603 - 命令由本模块构造
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as exc:
            raise SourceUnavailableError(f"启动 ffmpeg 失败: {exc}") from None
        self._stderr_chunks: list[bytes] = []
        self._stderr_limit = stderr_limit
        self._closed = False
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="video-ffmpeg-stderr", daemon=True
        )
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        stream = self.process.stderr
        if stream is None:
            return
        total = 0
        try:
            while True:
                chunk = stream.read(1024)
                if not chunk:
                    break
                if total < self._stderr_limit:
                    total += len(chunk)
                    self._stderr_chunks.append(chunk)
                # 超过上限仍然继续读：不能让 ffmpeg 因为 stderr 管道写满而卡死。
        except (OSError, ValueError):
            pass

    def read_exact(self, size: int) -> bytes:
        """从 stdout 读满 ``size`` 字节；EOF 返回已读部分。"""

        stream = self.process.stdout
        if stream is None:
            return b""
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            try:
                chunk = stream.read(remaining)
            except (OSError, ValueError) as exc:
                raise SourceClosedError(f"读取 ffmpeg 输出失败: {exc}") from None
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    @property
    def stderr_text(self) -> str:
        return b"".join(self._stderr_chunks).decode("utf-8", errors="replace").strip()

    def wait_exit(self, timeout: float) -> int | None:
        """等进程真正退出后返回码；stdout 的 EOF 早于进程被回收。"""

        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        return self.process.poll()

    def check_alive(self) -> None:
        code = self.process.poll()
        if code is not None and code != 0 and not self._closed:
            detail = self.stderr_text[-400:]
            raise SourceError(f"ffmpeg 提前退出（code={code}）: {detail}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        process = self.process
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=KILL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:  # pragma: no cover - 极端
                    pass
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class _End:
    __slots__ = ()


_END = _End()


class _Failure:
    __slots__ = ("error",)

    def __init__(self, error: BaseException) -> None:
        self.error = error


class RealtimeSource:
    """实时源公共接口（FFmpeg 流 / Camera / Screen）。"""

    info: SourceInfo

    def open(self) -> None:
        raise NotImplementedError

    def items(self, cancel: Any = None) -> Iterator[SourceItem]:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> RealtimeSource:
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class _Pump(threading.Thread):
    """从一个管道按固定块长读数据，投进共享队列。"""

    def __init__(
        self,
        *,
        name: str,
        read: Callable[[], bytes],
        make_item: Callable[[bytes, int], SourceItem | None],
        queue_: queue.Queue[Any],
        ended: Callable[[], None],
        chunk_size: int,
        after_put: Callable[[Any], None] | None = None,
    ) -> None:
        super().__init__(name=name, daemon=True)
        self._read = read
        self._make_item = make_item
        self._queue = queue_
        self._ended = ended
        self._chunk_size = chunk_size
        self._after_put = after_put
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        try:
            while not self._cancelled.is_set():
                payload = self._read()
                if not payload:
                    return
                item = self._make_item(payload, self._chunk_size)
                if item is not None and self._put(item) and self._after_put is not None:
                    self._after_put(item)
        except BaseException as exc:  # noqa: BLE001 - 错误必须回到消费者
            if not self._cancelled.is_set():
                self._put(_Failure(exc))
        finally:
            self._ended()

    def _put(self, item: Any) -> bool:
        while not self._cancelled.is_set():
            try:
                self._queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False


class FFmpegRealtimeSource(RealtimeSource):
    """FFmpeg 实时源：视频 / 音频各一个受管子进程，共享有界队列。"""

    def __init__(
        self,
        spec: SourceSpec,
        *,
        analysis_fps: float,
        probe: ProbeResult | None = None,
        ffmpeg: str | None = None,
        queue_max: int = SOURCE_QUEUE_MAX,
    ) -> None:
        self.spec = spec
        self.analysis_fps = float(analysis_fps)
        self._probe = probe
        self._ffmpeg = ffmpeg
        self._queue_max = max(2, int(queue_max))
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=self._queue_max)
        self._video: ManagedProcess | None = None
        self._audio: ManagedProcess | None = None
        self._pumps: list[_Pump] = []
        self._pending = 0
        self._failed = False
        self._end_lock = threading.Lock()
        self._pace = threading.Condition()
        self._video_clock_ms = 0
        self._audio_clock_ms = 0
        self._audio_target_ms = 0
        self._audio_expected_samples = 0
        self._audio_chunk_index = 0
        self._audio_done = False
        self._video_done = False
        self._opened = False
        self._closed = False
        self.info = SourceInfo(uri=spec.normalized, kind=spec.kind)

    def open(self) -> None:
        if self._opened:
            return
        if self.spec.kind not in {"stream", "file"}:
            raise SourceError(f"FFmpegRealtimeSource 不接受 {self.spec.kind}")
        target = self.spec.path or self.spec.raw
        probe = self._probe or probe_media(target)
        ffmpeg = self._ffmpeg or find_ffmpeg()
        duration = probe.duration_ms if self.spec.kind == "file" else None
        self.info = SourceInfo(
            uri=self.spec.normalized,
            kind=self.spec.kind,
            width=probe.width,
            height=probe.height,
            fps=probe.fps,
            duration_ms=duration,
            seekable=False,
            audio=probe.has_audio,
            audio_reason=None if probe.has_audio else "no_audio_stream",
            metadata={"format": probe.format_name},
        )
        fps = min(probe.fps or self.analysis_fps, self.analysis_fps)
        if fps <= 0:
            fps = self.analysis_fps if self.analysis_fps > 0 else 4.0
        self._video_fps = fps
        self._frame_bytes = max(1, probe.width) * max(1, probe.height) * 3
        video_command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-xerror",
            "-i",
            target,
            "-an",
            "-vf",
            f"fps={fps:g},setpts=PTS-STARTPTS",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        self._video = ManagedProcess(video_command)
        self._pending = 1
        self._pumps.append(
            _Pump(
                name="video-frames",
                read=lambda: self._video.read_exact(self._frame_bytes) if self._video else b"",
                make_item=self._make_frame,
                queue_=self._queue,
                ended=lambda: self._end_one(self._video) if self._video else None,
                chunk_size=self._frame_bytes,
            )
        )
        if probe.has_audio:
            audio_command = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-xerror",
                "-i",
                target,
                "-vn",
                "-af",
                "aresample=16000:async=1:first_pts=0,asetpts=PTS-STARTPTS",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "s16le",
                "pipe:1",
            ]
            self._audio = ManagedProcess(audio_command)
            self._pending += 1
            self._pumps.append(
                _Pump(
                    name="video-audio",
                    read=lambda: (
                        self._audio.read_exact(self._next_audio_chunk_size())
                        if self._audio
                        else b""
                    ),
                    make_item=self._make_audio,
                    queue_=self._queue,
                    ended=lambda: self._end_one(self._audio) if self._audio else None,
                    chunk_size=16000 * 2 * AUDIO_CHUNK_MS // 1000,
                    after_put=self._publish_audio_clock,
                )
            )
        self._audio_samples_seen = 0
        self._video_index = 0
        self._opened = True
        for pump in self._pumps:
            pump.start()

    def _make_frame(self, payload: bytes, chunk_size: int) -> SourceItem | None:
        needed = self._frame_bytes
        if len(payload) < needed:
            return None
        image = np.frombuffer(payload[:needed], dtype=np.uint8).reshape(
            self.info.height, self.info.width, 3
        )
        timestamp = int(round(self._video_index * 1000 / self._video_fps))
        self._video_index += 1
        # 音频块按帧边界切分并排在对应帧之前入队：pipeline 以“当前片段”接收
        # 音频，若音频凭解码更快跑到前面的若干秒，会把上一段的 end 拖到未来。
        with self._pace:
            self._video_clock_ms = timestamp
            self._pace.notify_all()
            while (
                not self._closed
                and self._audio is not None
                and not self._audio_done
                and self._audio_clock_ms < timestamp
            ):
                self._pace.wait(0.1)
        return SourceItem(
            frame=VideoFrame(
                image=image.copy(),
                timestamp_ms=timestamp,
                wall_clock_ms=int(time.time() * 1000),
            )
        )

    def _next_audio_chunk_size(self) -> int:
        """按视频帧边界切音频，使每块结束时间恰好等于下一帧的 timestamp。"""

        index = self._audio_chunk_index
        rate = 16_000
        start = int(round(index * rate / self._video_fps))
        end = int(round((index + 1) * rate / self._video_fps))
        self._audio_chunk_index += 1
        self._audio_expected_samples = max(0, end - start)
        self._audio_target_ms = int(round((index + 1) * 1000 / self._video_fps))
        return max(2, (end - start) * 2)

    def _make_audio(self, payload: bytes, chunk_size: int) -> SourceItem | None:
        if not payload:
            return None
        # raw s16le 不携带 PTS；用实际样本数推进，避免逐块取整造成长期漂移。
        samples = np.frombuffer(payload[: len(payload) - len(payload) % 2], dtype=np.int16)
        if samples.size == 0:
            return None
        start = int(round(self._audio_samples_seen * 1000 / 16_000))
        self._audio_samples_seen += samples.size
        target = (
            self._audio_target_ms
            if samples.size >= self._audio_expected_samples
            else int(round(self._audio_samples_seen * 1000 / 16_000))
        )
        # 音频不得跑到视频时间之前；对应帧把 clock 推到 target 后，本块才入队。
        with self._pace:
            while not self._closed and not self._video_done and self._video_clock_ms < target:
                self._pace.wait(0.1)
        block = AudioBlock(samples=samples, start_ms=start, sample_rate=16_000)
        return SourceItem(audio=block)

    def _publish_audio_clock(self, item: SourceItem) -> None:
        if item.audio is None:
            return
        with self._pace:
            self._audio_clock_ms = max(self._audio_clock_ms, self._audio_target_ms)
            self._pace.notify_all()

    def _end_one(self, process: ManagedProcess) -> None:
        with self._pace:
            if process is self._audio:
                self._audio_done = True
            else:
                self._video_done = True
            self._pace.notify_all()
        with self._end_lock:
            if self._pending <= 0:
                return
            self._pending -= 1
            self._report_exit(process)
            if self._pending == 0 and not self._failed:
                self._put_sentinel()

    def _report_exit(self, process: ManagedProcess) -> None:
        """stdout EOF 后等进程真正退出，非零码必须是显式错误。

        EOF 只会先于进程回收发生；此时 ``poll()`` 往往还是 ``None``，
        以前会把解码失败当成自然结束（下游只看到“没有有效帧”）。
        """

        if self._closed or self._failed:
            return
        code = process.wait_exit(KILL_GRACE_SECONDS)
        if code in (None, 0):
            return
        detail = process.stderr_text[-400:]
        self._failed = True
        self._put_item(_Failure(SourceError(f"ffmpeg 解码中断（code={code}）: {detail}")))

    def _put_item(self, item: Any) -> None:
        while not self._closed:
            try:
                self._queue.put(item, timeout=0.1)
                return
            except queue.Full:
                continue

    def _put_sentinel(self) -> None:
        while True:
            try:
                self._queue.put(_END, timeout=0.1)
                return
            except queue.Full:
                if self._closed:
                    return

    def items(self, cancel: Any = None) -> Iterator[SourceItem]:
        if not self._opened:
            raise SourceClosedError("源尚未 open()")
        while not self._closed:
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                return
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                for process in (self._video, self._audio):
                    if process is not None:
                        process.check_alive()
                continue
            if item is _END:
                return
            if isinstance(item, _Failure):
                raise item.error
            if isinstance(item, SourceItem):
                yield item

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._pace:
            self._video_done = True
            self._audio_done = True
            self._pace.notify_all()
        for pump in self._pumps:
            pump.cancel()
        for process in (self._video, self._audio):
            if process is not None:
                process.close()
        for pump in self._pumps:
            pump.join(timeout=KILL_GRACE_SECONDS)
        self._pumps.clear()


class FFmpegFileSource:
    """本地有限文件：离线两遍处理源（可 seek）。"""

    def __init__(
        self,
        spec: SourceSpec,
        *,
        ffmpeg: str | None = None,
    ) -> None:
        if not spec.is_file or not spec.path:
            raise SourceError("FFmpegFileSource 只接受本地文件")
        self.spec = spec
        self.path = spec.path
        self._ffmpeg = ffmpeg
        self._probe: ProbeResult | None = None
        self._closed = False
        self.info = SourceInfo(uri=spec.normalized, kind="file")

    def probe(self) -> ProbeResult:
        if self._probe is None:
            self._probe = probe_media(self.path)
            duration = self._probe.duration_ms
            self.info = SourceInfo(
                uri=self.spec.normalized,
                kind="file",
                width=self._probe.width,
                height=self._probe.height,
                fps=self._probe.fps,
                duration_ms=duration,
                seekable=True,
                audio=self._probe.has_audio,
                audio_reason=None if self._probe.has_audio else "no_audio_stream",
                metadata={"format": self._probe.format_name},
            )
        return self._probe

    def analysis_fps(self, target_fps: float) -> float:
        probe = self.probe()
        source_fps = probe.fps or target_fps
        return max(0.1, min(float(target_fps), float(source_fps)))

    def analysis_frames(
        self, *, fps: float, cancel: Any = None
    ) -> Iterator[VideoFrame]:
        probe = self.probe()
        ffmpeg = self._ffmpeg or find_ffmpeg()
        frame_bytes = max(1, probe.width) * max(1, probe.height) * 3
        process = ManagedProcess(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                self.path,
                "-an",
                "-vf",
                f"fps={max(0.1, fps):g},setpts=PTS-STARTPTS",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ]
        )
        index = 0
        try:
            while True:
                if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                    return
                payload = process.read_exact(frame_bytes)
                if len(payload) < frame_bytes:
                    return
                image = np.frombuffer(payload, dtype=np.uint8).reshape(
                    probe.height, probe.width, 3
                )
                yield VideoFrame(
                    image=image.copy(),
                    timestamp_ms=int(round(index * 1000 / max(0.1, fps))),
                )
                index += 1
        finally:
            process.close()

    def load_frame(self, timestamp_ms: int) -> VideoFrame | None:
        """按时间点重新解码一张原分辨率帧（离线第二遍）。"""

        probe = self.probe()
        ffmpeg = self._ffmpeg or find_ffmpeg()
        frame_bytes = max(1, probe.width) * max(1, probe.height) * 3
        seconds = max(0, int(timestamp_ms)) / 1000.0
        process = ManagedProcess(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-ss",
                f"{seconds:.3f}",
                "-i",
                self.path,
                "-frames:v",
                "1",
                "-an",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ]
        )
        try:
            payload = process.read_exact(frame_bytes)
        finally:
            process.close()
        if len(payload) < frame_bytes:
            return None
        image = np.frombuffer(payload, dtype=np.uint8).reshape(
            probe.height, probe.width, 3
        )
        return VideoFrame(image=image.copy(), timestamp_ms=int(timestamp_ms))

    def audio_blocks(
        self,
        *,
        chunk_ms: int = AUDIO_CHUNK_MS,
        cancel: Any = None,
    ) -> Iterator[AudioBlock]:
        probe = self.probe()
        if not probe.has_audio:
            return
        ffmpeg = self._ffmpeg or find_ffmpeg()
        chunk_bytes = 16000 * 2 * max(50, int(chunk_ms)) // 1000
        process = ManagedProcess(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                self.path,
                "-vn",
                "-af",
                "aresample=16000:async=1:first_pts=0,asetpts=PTS-STARTPTS",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "s16le",
                "pipe:1",
            ]
        )
        samples_seen = 0
        try:
            while True:
                if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                    return
                payload = process.read_exact(chunk_bytes)
                if not payload:
                    return
                samples = np.frombuffer(payload[: len(payload) - len(payload) % 2], dtype=np.int16)
                if samples.size == 0:
                    return
                start_ms = int(round(samples_seen * 1000 / 16_000))
                samples_seen += samples.size
                block = AudioBlock(samples=samples, start_ms=start_ms, sample_rate=16_000)
                yield block
        finally:
            process.close()

    def close(self) -> None:
        self._closed = True


class CameraSource(RealtimeSource):
    """OpenCV 摄像头源；Windows 使用 Media Foundation 后端。

    摄像头不带系统声音：``info.audio=False``、``audio_reason="camera_audio_not_supported"``，
    不伪造音轨。缺 OpenCV 时明确报错。
    """

    def __init__(
        self,
        spec: SourceSpec,
        *,
        analysis_fps: float,
        cv2_module: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if spec.kind != "camera" or spec.index is None:
            raise SourceError("CameraSource 需要 camera://N")
        self.spec = spec
        self.analysis_fps = float(analysis_fps)
        self._cv2 = cv2_module
        self._clock = clock
        self._capture: Any = None
        self._opened = False
        self._closed = False
        self.info = SourceInfo(
            uri=spec.normalized,
            kind="camera",
            audio=False,
            audio_reason="camera_audio_not_supported",
        )

    def _module(self) -> Any:
        if self._cv2 is None:
            try:
                import cv2  # noqa: PLC0415 - 可选依赖
            except ImportError as exc:
                raise SourceUnavailableError(
                    "CameraSource 需要 OpenCV：请安装 liorium-video[cv]（opencv-python-headless）"
                ) from exc
            self._cv2 = cv2
        return self._cv2

    def open(self) -> None:
        if self._opened:
            return
        cv2 = self._module()
        backend = getattr(cv2, "CAP_MSMF", None) if os.name == "nt" else None
        try:
            capture = (
                cv2.VideoCapture(self.spec.index, backend)
                if backend is not None
                else cv2.VideoCapture(self.spec.index)
            )
        except Exception as exc:  # noqa: BLE001 - OpenCV 抛什么的都有
            raise SourceUnavailableError(f"打开摄像头 {self.spec.normalized} 失败: {exc}") from None
        if not capture.isOpened():
            capture.release()
            raise SourceUnavailableError(
                f"摄像头 {self.spec.normalized} 无法打开（设备不存在或被占用）"
            )
        ok, frame = capture.read()
        if not ok or frame is None:
            capture.release()
            raise SourceUnavailableError(f"摄像头 {self.spec.normalized} 读取首帧失败")
        height, width = frame.shape[:2]
        self._capture = capture
        self.info = SourceInfo(
            uri=self.spec.normalized,
            kind="camera",
            width=int(width),
            height=int(height),
            fps=self.analysis_fps,
            seekable=False,
            audio=False,
            audio_reason="camera_audio_not_supported",
            metadata={"backend": "msmf" if backend is not None else "default"},
        )
        self._opened = True
        self._start = self._clock()
        self._first = frame

    def items(self, cancel: Any = None) -> Iterator[SourceItem]:
        if not self._opened:
            raise SourceClosedError("摄像头尚未 open()")
        interval = 1.0 / self.analysis_fps if self.analysis_fps > 0 else 0.25
        frame = self._first
        self._first = None
        index = 0
        failures = 0
        next_at = self._clock()
        while not self._closed:
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                return
            now = self._clock()
            if now < next_at:
                time.sleep(min(0.05, next_at - now))
                continue
            next_at = now + interval
            if frame is None:
                capture = self._capture
                ok, frame = capture.read()
                if not ok or frame is None:
                    failures += 1
                    if failures >= CAMERA_MAX_FAILURES:
                        raise SourceError(
                            f"摄像头 {self.spec.normalized} 连续 {failures} 次读取失败"
                        )
                    frame = None
                    continue
                failures = 0
            rgb = _bgr_to_rgb(frame)
            timestamp = int((self._clock() - self._start) * 1000)
            yield SourceItem(
                frame=VideoFrame(
                    image=rgb,
                    timestamp_ms=timestamp,
                    wall_clock_ms=int(time.time() * 1000),
                )
            )
            frame = None
            index += 1

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._capture is not None:
            try:
                self._capture.release()
            except Exception:  # noqa: BLE001 - 释放失败不影响退出
                pass
            self._capture = None


def _bgr_to_rgb(frame: Any) -> np.ndarray:
    array = np.asarray(frame)
    if array.ndim == 2:
        array = np.stack([array, array, array], axis=-1)
    if array.shape[-1] == 4:
        array = array[..., :3]
    return np.ascontiguousarray(array[..., ::-1])


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def open_realtime_source(
    spec: SourceSpec,
    *,
    analysis_fps: float,
    policy: Any = None,
    backend: Any = None,
    cv2_module: Any = None,
    clock: Callable[[], float] = time.monotonic,
) -> RealtimeSource:
    """按 spec 构造并打开实时源；文件源拒绝（watch 不处理有限文件）。"""

    if spec.kind == "file":
        raise SourceError("有限文件请用离线 process；实时 watch 不接受文件源")
    if spec.kind == "camera":
        source: RealtimeSource = CameraSource(
            spec, analysis_fps=analysis_fps, cv2_module=cv2_module, clock=clock
        )
    elif spec.kind in {"screen", "screen_process"}:
        from .windows_screen import ScreenSource  # noqa: PLC0415 - 惰性导入原生模块

        source = ScreenSource(
            spec,
            analysis_fps=analysis_fps,
            policy=policy,
            backend=backend,
            clock=clock,
        )
    else:
        source = FFmpegRealtimeSource(spec, analysis_fps=analysis_fps)
    source.open()
    return source


def open_file_source(spec: SourceSpec) -> FFmpegFileSource:
    """构造并 probe 本地文件源（离线 process 用）。"""

    source = FFmpegFileSource(spec)
    source.probe()
    return source


__all__ = [
    "AUDIO_CHUNK_MS",
    "CAMERA_MAX_FAILURES",
    "KILL_GRACE_SECONDS",
    "SOURCE_QUEUE_MAX",
    "AudioUnavailableError",
    "CameraSource",
    "CaptureUnavailableError",
    "FFmpegFileSource",
    "FFmpegRealtimeSource",
    "ManagedProcess",
    "ProbeResult",
    "RealtimeSource",
    "SourceClosedError",
    "SourceError",
    "SourceInfo",
    "SourceItem",
    "SourceSpec",
    "SourceUnavailableError",
    "UnsupportedPlatformError",
    "find_ffmpeg",
    "find_ffprobe",
    "open_file_source",
    "open_realtime_source",
    "parse_source",
    "probe_media",
]
