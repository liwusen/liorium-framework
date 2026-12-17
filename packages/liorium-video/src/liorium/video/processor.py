"""``VIDEO`` Processor：所有重捕获 / 分析都在受管子进程里完成。

进程边界（计划 §6/§10）：

- 只接收操作 payload（源串、resolved config 快照、本操作 staging 根），返回 segment
  **相对路径 + 元数据**，绝不跨进程传图片 / 音频 bytes；
- 只写本操作的 staging 路径（``output_root``），不 import / 不嵌套启动
  ``ProcessorManager``；
- 实时走 ``invoke_stream``：先发 ``ready``（Source 已打开），之后每个 item 是一个
  已完成 segment 或窗口切换事件；帧 / 音频块边界检查 ``cancel``；
- 离线走 ``invoke``：一次完成，返回全部 segment 与 audio 槽位文件。

ASR 音频：pipeline 只登记 ``AsrSlot`` 时间区间；Processor 把对应 PCM 写成
``<staging>/audio/<segment_id>-<index>.wav``，由主进程的 Realm 读取并调用 speech 栈。
"""

from __future__ import annotations

import time
import wave
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from liorium.processor import Processor, ProcessorContext, register_processor

from .audio_vad import VadChunker, vad_options
from .config import HostPolicy, ResolvedConfig, resolve_config
from .media_io import (
    MediaArtifact,
    MediaIOError,
    OfflineMediaIO,
    RealtimeMediaRecorder,
)
from .models import AsrSlot, AudioEntry, SegmentMetadata, VideoEntry
from .pipeline import (
    AudioBlock,
    OfflineVideoPipeline,
    SegmentArtifact,
    VideoFrame,
    VideoPipeline,
)
from .sources import (
    FFmpegFileSource,
    RealtimeSource,
    SourceError,
    SourceSpec,
    open_file_source,
    open_realtime_source,
    parse_source,
)

#: 实时 segment ASR 音频最多保留多久；超过则早期槽位没有音频（显式 asr_missing）。
MAX_AUDIO_HISTORY_MS = 300_000
#: 音频临时文件目录名（位于 operation staging 根内）。
AUDIO_DIRNAME = "audio"


class VideoProcessorError(RuntimeError):
    """VIDEO processor 的 payload / 状态错误。"""


def start_config(config: ResolvedConfig) -> dict[str, Any]:
    """实例启动配置：只放指纹与 profile；运行参数走 ``InvokeOp.data``。"""

    return {"profile": config.profile, "fingerprint": config.fingerprint}


def _resolved_from_snapshot(snapshot: Mapping[str, Any]) -> ResolvedConfig:
    if not isinstance(snapshot, Mapping):
        raise VideoProcessorError("payload.config 必须是 resolved 配置快照")
    profile = str(snapshot.get("profile") or "")
    options = snapshot.get("options")
    policy_raw = snapshot.get("policy")
    if not isinstance(options, Mapping) or not isinstance(policy_raw, Mapping):
        raise VideoProcessorError("payload.config 缺少 options / policy")
    try:
        policy = HostPolicy.model_validate(dict(policy_raw))
    except Exception as exc:  # noqa: BLE001 - pydantic 异常类型不固定
        raise VideoProcessorError(f"payload.config.policy 非法: {exc}") from None
    try:
        return resolve_config(profile, dict(options), policy=policy)
    except Exception as exc:  # noqa: BLE001
        raise VideoProcessorError(f"payload.config 非法: {exc}") from None


def _require_payload(data: Any, *keys: str) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise VideoProcessorError("VIDEO payload 必须是对象")
    payload = dict(data)
    missing = [key for key in keys if key not in payload]
    if missing:
        raise VideoProcessorError(f"VIDEO payload 缺少字段: {', '.join(missing)}")
    return payload


def _safe_staging_path(output_root: Path, relative: str) -> Path:
    candidate = (output_root / relative).resolve(strict=False)
    if not candidate.is_relative_to(output_root):
        raise VideoProcessorError(f"staging 路径越界: {relative}")
    return candidate


class AudioHistory:
    """按时间切片保留最近音频块（只存内存样本，落盘后即由 Realm 删除）。"""

    def __init__(self, *, max_ms: int = MAX_AUDIO_HISTORY_MS) -> None:
        self.max_ms = max(1_000, int(max_ms))
        self._blocks: deque[AudioBlock] = deque()
        self._end_ms = 0

    def add(self, block: AudioBlock) -> None:
        self._blocks.append(block)
        self._end_ms = max(self._end_ms, int(block.end_ms or block.start_ms))
        self._trim()

    def _trim(self) -> None:
        horizon = self._end_ms - self.max_ms
        while len(self._blocks) > 1 and int(self._blocks[0].end_ms or 0) < horizon:
            self._blocks.popleft()

    def slice(self, start_ms: int, end_ms: int) -> tuple[np.ndarray, int]:
        start = max(0, int(start_ms))
        end = max(start, int(end_ms))
        blocks = [
            block
            for block in self._blocks
            if int(block.end_ms or block.start_ms) > start
            and int(block.start_ms) < end
        ]
        if not blocks or end <= start:
            return np.zeros(0, dtype=np.float32), 16_000
        sample_rate = int(blocks[0].sample_rate or 16_000)
        output = np.zeros(
            int(round((end - start) * sample_rate / 1000.0)), dtype=np.float32
        )
        for block in blocks:
            block_start = int(block.start_ms)
            block_end = int(block.end_ms or block_start)
            overlap_start = max(start, block_start)
            overlap_end = min(end, block_end)
            source_rate = int(block.sample_rate or sample_rate)
            source_offset = int(
                round((overlap_start - block_start) * source_rate / 1000.0)
            )
            target_offset = int(
                round((overlap_start - start) * sample_rate / 1000.0)
            )
            length = min(
                int(round((overlap_end - overlap_start) * source_rate / 1000.0)),
                np.asarray(block.samples).size - source_offset,
                output.size - target_offset,
            )
            if length <= 0:
                continue
            samples = np.asarray(block.samples)
            output[target_offset : target_offset + length] = samples[
                source_offset : source_offset + length
            ]
        return output, sample_rate

    def clear_before(self, timestamp_ms: int) -> None:
        while self._blocks and int(self._blocks[0].end_ms or 0) <= timestamp_ms:
            self._blocks.popleft()


def _write_wav(path: Path, samples: np.ndarray, sample_rate: int) -> int:
    """把 float32 mono 写成 16-bit PCM WAV；返回字节数。"""

    mono = np.asarray(samples, dtype=np.float32).reshape(-1)
    pcm = np.clip(mono, -1.0, 1.0)
    payload = (pcm * 32767.0).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(int(sample_rate))
        handle.writeframes(payload.tobytes())
    return path.stat().st_size


def _clip_slots(artifact: SegmentArtifact) -> tuple[AsrSlot, ...]:
    """把音频槽位裁到**逻辑片段**边界。

    pipeline 的槽位来自处理块 / 音频块，可能跨过硬切；P4 负责在落盘前按 segment
    timeline 裁切，保证 ASR 文本与片段时间范围一致。
    """

    timeline = artifact.metadata.timeline
    clipped: list[AsrSlot] = []
    for slot in artifact.metadata.asr:
        if not isinstance(slot, AsrSlot):
            continue
        start = max(int(slot.start_ms), int(timeline.start_ms))
        end = min(int(slot.end_ms), int(timeline.end_ms))
        if end <= start:
            continue
        clipped.append(
            AsrSlot(
                index=slot.index,
                start_ms=start,
                end_ms=end,
                status=slot.status,
                provider=slot.provider,
                language=slot.language,
                text=slot.text,
                segments=slot.segments,
                version=slot.version,
                error=slot.error,
            )
        )
    return tuple(clipped)


def _metadata_with_slots(metadata: Any, slots: Sequence[AsrSlot]) -> Any:
    from .models import SegmentMetadata  # noqa: PLC0415 - 与 models 保持同一构造路径

    data = metadata.to_dict()
    data["asr"] = [slot.to_dict() for slot in slots]
    if slots:
        data["missing"] = [
            item for item in data.get("missing") or () if item != "asr_no_audio"
        ]
    return SegmentMetadata.from_dict(data)


def _metadata_with_source_info(metadata: Any, info: Any) -> Any:
    """把源侧的明确缺失（例如摄像头没有音频）写进 segment metadata。"""

    from .models import SegmentMetadata  # noqa: PLC0415

    reason = getattr(info, "audio_reason", None)
    if getattr(info, "audio", True) or not reason:
        return metadata
    data = metadata.to_dict()
    missing = list(data.get("missing") or ())
    marker = f"audio_unavailable:{reason}"
    if marker not in missing:
        missing.append(marker)
    data["missing"] = missing
    return SegmentMetadata.from_dict(data)


def _append_marker(values: list[str], marker: str) -> None:
    if marker not in values:
        values.append(marker)


def _export_media(
    media: Any,
    kind: str,
    target: Path,
    *,
    start_ms: int,
    end_ms: int | None,
    cancel: Any,
    max_bytes: int,
) -> MediaArtifact:
    exporter = media.export_audio if kind == "audio" else media.export_video
    artifact = exporter(
        target,
        start_ms=int(start_ms),
        end_ms=end_ms,
        cancel=cancel,
    )
    if int(artifact.size_bytes) > int(max_bytes):
        target.unlink(missing_ok=True)
        raise MediaIOError(
            f"{kind} 媒体超过 HostPolicy 上限（{artifact.size_bytes} > {max_bytes}）",
            code="resource_limit",
            operation=kind,
        )
    return artifact


def _media_failure_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)


def _metadata_with_media(
    metadata: SegmentMetadata,
    artifact: SegmentArtifact,
    media: Any,
    config: ResolvedConfig,
    output_root: Path,
    *,
    cancel: Any = None,
    media_error: BaseException | None = None,
) -> SegmentMetadata:
    """在 segment 发布前导出独立媒体；失败只影响媒体，不丢弃图片与 ASR。"""

    data = metadata.to_dict()
    data["audio"] = None
    data["video"] = None
    missing = list(data.get("missing") or ())
    degraded = list(data.get("degraded") or ())
    kinds = ("audio", "video") if metadata.media_kind == "video" else ("audio",)
    for kind in kinds:
        filename = "audio.wav" if kind == "audio" else "clip.mp4"
        target = _safe_staging_path(output_root, f"{artifact.segment_id}/{filename}")
        try:
            if media_error is not None:
                raise media_error
            if media is None:
                raise MediaIOError("媒体 I/O 不可用", code="media_unavailable", operation=kind)
            exported = _export_media(
                media,
                kind,
                target,
                start_ms=int(metadata.timeline.start_ms),
                end_ms=int(metadata.timeline.end_ms),
                cancel=cancel,
                max_bytes=(
                    config.policy.max_audio_bytes
                    if kind == "audio"
                    else config.policy.max_video_bytes
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 媒体失败必须降级而不是丢失 segment
            code = _media_failure_code(exc)
            _append_marker(missing, f"media_{kind}_missing")
            if code == "audio_unavailable":
                _append_marker(missing, "audio_unavailable")
            _append_marker(degraded, f"media_{kind}_failed:{code}")
            target.unlink(missing_ok=True)
            continue
        if kind == "audio":
            data["audio"] = AudioEntry(
                file=filename,
                duration_ms=int(exported.duration_ms),
                sample_rate=int(exported.sample_rate or 16_000),
                channels=int(exported.channels or 1),
                format=exported.format or "wav",
                size_bytes=int(exported.size_bytes),
            ).to_dict()
        else:
            data["video"] = VideoEntry(
                file=filename,
                width=int(exported.width),
                height=int(exported.height),
                duration_ms=int(exported.duration_ms),
                format=exported.format or "mp4",
                codec=exported.codec or "h264",
                size_bytes=int(exported.size_bytes),
                has_audio=bool(exported.has_audio),
            ).to_dict()
        if exported.gaps:
            _append_marker(missing, "audio_gap")
            for gap in exported.gaps:
                _append_marker(missing, f"audio_gap:{gap.start_ms}-{gap.end_ms}")
        if exported.gaps_truncated:
            _append_marker(degraded, f"media_{kind}_gaps_truncated")
        if exported.truncated:
            _append_marker(degraded, f"media_{kind}_truncated")
        if not exported.complete and not (
            exported.gaps or exported.gaps_truncated or exported.truncated
        ):
            _append_marker(degraded, f"media_{kind}_incomplete")
    data["missing"] = missing
    data["degraded"] = degraded
    return SegmentMetadata.from_dict(data)


def _export_operation_audio(
    ctx: ProcessorContext,
    media: Any,
    output_root: Path,
    config: ResolvedConfig,
    *,
    cancel: Any = None,
    media_error: BaseException | None = None,
) -> MediaArtifact | None:
    target = _safe_staging_path(output_root, "media/full_audio.wav")
    try:
        if media_error is not None:
            raise media_error
        if media is None:
            raise MediaIOError("媒体 I/O 不可用", code="media_unavailable", operation="audio")
        artifact = _export_media(
            media,
            "audio",
            target,
            start_ms=0,
            end_ms=None,
            cancel=cancel,
            max_bytes=config.policy.max_audio_bytes,
        )
    except Exception as exc:  # noqa: BLE001 - 完整音频是可选 operation 资产
        target.unlink(missing_ok=True)
        ctx.log(
            f"operation 完整音频缺失（{_media_failure_code(exc)}）: {exc}",
            "WARNING",
        )
        return None
    if not artifact.complete:
        ctx.log(
            "operation 完整音频已降级: "
            f"truncated={artifact.truncated}, gaps={len(artifact.gaps)}, "
            f"gaps_truncated={artifact.gaps_truncated}",
            "WARNING",
        )
    return artifact


def _materialize_asr_audio(
    output_root: Path,
    artifact: SegmentArtifact,
    history: AudioHistory,
    slots: Sequence[AsrSlot],
) -> list[dict[str, Any]]:
    """为每个已裁切 ``AsrSlot`` 写一个 WAV；返回相对 staging 根的引用列表。"""

    files: list[dict[str, Any]] = []
    for slot in slots:
        samples, sample_rate = history.slice(slot.start_ms, slot.end_ms)
        if samples.size == 0:
            continue
        relative = f"{AUDIO_DIRNAME}/{artifact.segment_id}-{slot.index:03d}.wav"
        target = _safe_staging_path(output_root, relative)
        _write_wav(target, samples, sample_rate)
        files.append(
            {
                "index": int(slot.index),
                "start_ms": int(slot.start_ms),
                "end_ms": int(slot.end_ms),
                "file": relative,
                "sample_rate": int(sample_rate),
                "duration_ms": int(round(samples.size * 1000 / max(1, sample_rate))),
            }
        )
    return files


def _plan_offline_asr(
    source: Any,
    config: ResolvedConfig,
    artifacts: Sequence[SegmentArtifact],
    output_root: Path,
) -> dict[str, tuple[list[AsrSlot], list[dict[str, Any]]]]:
    """全时间轴流式 VAD：按句子切块，再按最大重叠归到某个 segment。

    不按 segment 边界重置 VAD，也不把音频裁到 segment 首尾；这样 ASR 不会
    以“年前”“的代价”这类半句开头。每个 VAD 块只写一份 WAV，内存只保留
    当前块 PCM。返回 ``{segment_id: (slots, audio_entries)}``。
    """

    if not config.options.asr.enabled or not artifacts:
        return {}
    segments = sorted(artifacts, key=lambda item: item.metadata.timeline.start_ms)
    output: dict[str, tuple[list[AsrSlot], list[dict[str, Any]]]] = {
        artifact.segment_id: ([], []) for artifact in segments
    }
    ranges = [
        (
            artifact,
            int(artifact.metadata.timeline.start_ms),
            int(artifact.metadata.timeline.end_ms),
        )
        for artifact in segments
    ]
    chunker = VadChunker(**vad_options(config))

    def choose_segment(start_ms: int, end_ms: int) -> SegmentArtifact | None:
        best: SegmentArtifact | None = None
        best_overlap = 0
        for artifact, segment_start, segment_end in ranges:
            overlap = min(end_ms, segment_end) - max(start_ms, segment_start)
            if overlap > best_overlap:
                best = artifact
                best_overlap = overlap
        return best

    def write_chunk(chunk: Any) -> None:
        if chunk.samples is None or chunk.samples.size == 0:
            return
        segment = choose_segment(int(chunk.start_ms), int(chunk.end_ms))
        if segment is None:
            return
        slots, audio = output[segment.segment_id]
        index = len(slots)
        relative = f"{AUDIO_DIRNAME}/{segment.segment_id}-{index:03d}.wav"
        target = _safe_staging_path(output_root, relative)
        _write_wav(target, chunk.samples, 16_000)
        slots.append(
            AsrSlot(
                index=index,
                start_ms=int(chunk.start_ms),
                end_ms=int(chunk.end_ms),
                status="pending",
                provider=config.options.asr.provider,
                language=config.options.asr.language,
            )
        )
        audio.append(
            {
                "index": index,
                "start_ms": int(chunk.start_ms),
                "end_ms": int(chunk.end_ms),
                "file": relative,
                "sample_rate": 16_000,
                "duration_ms": int(chunk.duration_ms),
            }
        )

    for block in source.audio_blocks():
        for chunk in chunker.feed(block.samples, start_ms=int(block.start_ms)):
            write_chunk(chunk)
    for chunk in chunker.finish():
        write_chunk(chunk)
    return output


def _segment_payload(
    output_root: Path,
    artifact: SegmentArtifact,
    audio: list[dict[str, Any]],
    metadata: Any,
) -> dict[str, Any]:
    return {
        "kind": "segment",
        "segment_id": artifact.segment_id,
        "directory": str(artifact.directory),
        "metadata": metadata.to_dict(),
        "audio": audio,
        "mode": "realtime",
    }


class _VideoProgressReporter:
    """离线视频处理日志：按 10% 里程碑或 10 秒节流，避免逐帧刷屏。"""

    def __init__(
        self,
        ctx: ProcessorContext,
        *,
        duration_ms: int | None,
        analysis_fps: float,
        clock: Any = time.monotonic,
    ) -> None:
        self._ctx = ctx
        self._duration_ms = max(0, int(duration_ms or 0)) or None
        self._analysis_fps = max(0.1, float(analysis_fps))
        self._clock = clock
        self._started = float(clock())
        self._last_log = self._started
        self._frames = 0
        self._media_ms = 0
        self._next_percent = 10.0

    @property
    def frames(self) -> int:
        return self._frames

    def update(self, timestamp_ms: int) -> None:
        self._frames += 1
        self._media_ms = max(self._media_ms, int(timestamp_ms))
        now = float(self._clock())
        percent = self._percent()
        due = percent is not None and percent >= self._next_percent
        if due or now - self._last_log >= 10.0:
            self._log("视频处理进度", now)
            if percent is not None:
                while self._next_percent <= percent:
                    self._next_percent += 10.0

    def finish(self) -> None:
        self._log("视频处理完成", float(self._clock()))

    def _percent(self) -> float | None:
        if self._duration_ms is None:
            return None
        return min(100.0, self._media_ms * 100.0 / self._duration_ms)

    def _log(self, label: str, now: float) -> None:
        elapsed = max(0.001, now - self._started)
        media_seconds = self._media_ms / 1000.0
        percent = self._percent()
        if percent is None:
            position = f"{media_seconds:.1f}s"
        else:
            total = self._duration_ms / 1000.0 if self._duration_ms else 0.0
            position = f"{percent:.1f}% ({media_seconds:.1f}s/{total:.1f}s)"
        speed = self._frames / elapsed
        realtime = media_seconds / elapsed
        self._ctx.log(
            f"{label}: {position}, {self._frames} 帧, "
            f"{speed:.1f} 帧/秒, {realtime:.2f}x 实时",
            "INFO",
        )
        self._last_log = now


class VideoProcessor(Processor):
    """受管子进程里的视频处理。"""

    NAME = "VIDEO"
    SETUP_VERSION = "video-1"
    SETUP_TIMEOUT = 1800.0
    START_TIMEOUT = 300.0
    STOP_TIMEOUT = 30.0
    INVOKE_TIMEOUT = None
    STREAM_QUEUE_SIZE = 4
    STREAM_CANCEL_TIMEOUT = 10.0

    def __init__(self) -> None:
        self._source: RealtimeSource | FFmpegFileSource | None = None

    # -- 生命周期 -------------------------------------------------------

    def setup(self, ctx: ProcessorContext) -> None:
        # 不做下载 / 安装：FFmpeg 与原生依赖在每次操作前按需校验，失败信息更贴近源。
        ctx.log("VIDEO processor 就绪（FFmpeg / 原生能力按源惰性校验）")

    def start(self, ctx: ProcessorContext) -> None:
        ctx.log(f"VIDEO processor 启动，config={sorted(ctx.config)}")

    def stop(self, ctx: ProcessorContext) -> None:
        source, self._source = self._source, None
        if source is not None:
            try:
                source.close()
            except Exception as exc:  # noqa: BLE001 - stop 不因收尾失败抛错
                ctx.log(f"关闭视频源失败: {exc}", "WARNING")

    def setup_fingerprint(self, config: dict[str, Any]) -> str:
        # 只有安装 / 引擎版本影响 setup；每实例运行配置不进 marker。
        return f"{self.SETUP_VERSION}:python{'.'.join(map(str, _python_version()))}"

    # -- 流式（实时 watch） ---------------------------------------------

    def invoke_stream(self, ctx: ProcessorContext, data: Any, cancel: Any) -> Iterator[Any]:
        payload = _require_payload(
            data, "mode", "operation_id", "source", "config", "output_root"
        )
        if str(payload["mode"]) != "watch":
            raise VideoProcessorError(f"invoke_stream 只接受 watch，收到 {payload['mode']!r}")
        config = _resolved_from_snapshot(payload["config"])
        operation_id = _validate_operation_id(payload["operation_id"])
        output_root = Path(str(payload["output_root"]))
        output_root.mkdir(parents=True, exist_ok=True)
        spec = _coerce_spec(payload)
        if spec.is_file:
            raise SourceError("实时 watch 不接受有限文件；请用 process")
        analysis_fps = float(config.options.analysis_fps)
        source = open_realtime_source(
            spec,
            analysis_fps=analysis_fps,
            policy=config.policy,
        )
        self._source = source
        pipeline = VideoPipeline(
            config,
            operation_id=operation_id,
            source=spec.normalized,
            output_root=output_root,
            owner_kind="watch",
        )
        history = AudioHistory(max_ms=max(MAX_AUDIO_HISTORY_MS, config.options.segment.max_ms * 2))
        recorder: RealtimeMediaRecorder | None = None
        media_error: BaseException | None = None
        try:
            recorder = RealtimeMediaRecorder(
                output_root,
                analysis_fps=analysis_fps,
                max_video_bytes=config.policy.max_video_bytes,
                max_audio_bytes=config.policy.max_audio_bytes,
                max_export_bytes=max(
                    config.policy.max_video_bytes, config.policy.max_audio_bytes
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 无媒体时仍保留图片分析
            media_error = exc
            ctx.log(f"实时媒体录制器不可用: {exc}", "WARNING")
        natural_end = False

        def capture(method_name: str, item: Any) -> None:
            nonlocal media_error
            if recorder is None or media_error is not None:
                return
            try:
                getattr(recorder, method_name)(item)
            except Exception as exc:  # noqa: BLE001 - 采集失败不阻断 pipeline
                media_error = exc
                recorder.cancel()
                ctx.log(f"实时媒体采集降级: {exc}", "WARNING")

        def prepare_segment(artifact: SegmentArtifact) -> dict[str, Any]:
            slots = _clip_slots(artifact)
            audio = _materialize_asr_audio(output_root, artifact, history, slots)
            history.clear_before(artifact.metadata.timeline.end_ms)
            metadata = _metadata_with_source_info(
                _metadata_with_slots(artifact.metadata, slots), source.info
            )
            metadata = _metadata_with_media(
                metadata,
                artifact,
                recorder,
                config,
                output_root,
                cancel=cancel,
                media_error=media_error,
            )
            return _segment_payload(output_root, artifact, audio, metadata)

        try:
            yield {
                "kind": "ready",
                "operation_id": operation_id,
                "source": source.info.to_dict(),
            }
            for item in source.items(cancel):
                if _cancelled(cancel):
                    pipeline.cancel()
                    return
                if item.event:
                    yield {"kind": "event", "name": item.event, "data": dict(item.data)}
                    continue
                if item.audio is not None:
                    capture("add_audio", item.audio)
                    pipeline.push_audio(item.audio)
                    history.add(item.audio)
                    continue
                if item.frame is None:
                    continue
                capture("add_frame", item.frame)
                artifacts = pipeline.push(item.frame)
                for artifact in artifacts:
                    if _cancelled(cancel):
                        pipeline.cancel()
                        return
                    yield prepare_segment(artifact)
                    if _cancelled(cancel):
                        pipeline.cancel()
                        return
            if _cancelled(cancel):
                pipeline.cancel()
                return
            # 源自然结束：先发布最后一段，再从采集 spool 导出 operation 完整音频。
            for artifact in pipeline.finish():
                if _cancelled(cancel):
                    pipeline.cancel()
                    return
                yield prepare_segment(artifact)
            _export_operation_audio(
                ctx,
                recorder,
                output_root,
                config,
                cancel=cancel,
                media_error=media_error,
            )
            natural_end = True
        finally:
            self._source = None
            try:
                if recorder is not None:
                    if not natural_end or _cancelled(cancel):
                        recorder.cancel()
                    try:
                        recorder.close()
                    except Exception as exc:  # noqa: BLE001 - 仍须继续关闭 source
                        ctx.log(f"关闭实时媒体录制器失败: {exc}", "WARNING")
                if not natural_end:
                    _safe_staging_path(output_root, "media/full_audio.wav").unlink(
                        missing_ok=True
                    )
                    ctx.log("operation 完整音频缺失（cancelled）: watch 未自然结束", "WARNING")
            finally:
                try:
                    source.close()
                except Exception:  # noqa: BLE001 - 关闭失败不影响已产出的 item
                    pass

    # -- 离线（有限文件） -----------------------------------------------

    def invoke(self, ctx: ProcessorContext, data: Any) -> Any:
        payload = _require_payload(
            data, "mode", "operation_id", "source", "config", "output_root"
        )
        if str(payload["mode"]) != "process":
            raise VideoProcessorError(f"invoke 只接受 process，收到 {payload['mode']!r}")
        config = _resolved_from_snapshot(payload["config"])
        operation_id = _validate_operation_id(payload["operation_id"])
        output_root = Path(str(payload["output_root"]))
        output_root.mkdir(parents=True, exist_ok=True)
        spec = _coerce_spec(payload)
        if not spec.is_file:
            raise SourceError("process 只接受本地有限文件；实时源请用 watch")
        source = open_file_source(spec)
        self._source = source
        try:
            probe = source.probe()
            fps = source.analysis_fps(config.options.analysis_fps)
            duration_ms = probe.duration_ms
            total = (
                int(duration_ms * fps / 1000.0)
                if duration_ms is not None
                else None
            )
            ctx.log(
                "视频处理开始: "
                f"{duration_ms / 1000.0 if duration_ms is not None else 0:.1f}s, "
                f"分析 {fps:g} fps"
                + (f", 预计 {total} 帧" if total is not None else ""),
                "INFO",
            )
            progress = _VideoProgressReporter(
                ctx, duration_ms=duration_ms, analysis_fps=fps
            )
            media: OfflineMediaIO | None = None
            media_error: BaseException | None = None
            try:
                media = OfflineMediaIO(
                    source.path,
                    max_output_bytes=max(
                        config.policy.max_video_bytes, config.policy.max_audio_bytes
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - 媒体失败不丢弃图片分析
                media_error = exc
                ctx.log(f"离线媒体 I/O 不可用: {exc}", "WARNING")
            pipeline = OfflineVideoPipeline(
                config,
                operation_id=operation_id,
                source=spec.normalized,
                output_root=output_root,
                owner_kind="result",
            )
            def audio_blocks() -> Iterator[AudioBlock]:
                yield from source.audio_blocks()

            def analysis_frames() -> Iterator[VideoFrame]:
                for frame in source.analysis_frames(fps=fps):
                    progress.update(frame.timestamp_ms)
                    yield frame

            result = pipeline.run(
                analysis_frames(),
                source.load_frame,
                audio_blocks=audio_blocks(),
                plan_asr=False,
                iter_frames=lambda: source.analysis_frames(fps=fps),
                duration_ms=duration_ms,
            )
            progress.finish()
            asr_plan = _plan_offline_asr(source, config, result.artifacts, output_root)
            _export_operation_audio(
                ctx, media, output_root, config, media_error=media_error
            )
            segments: list[dict[str, Any]] = []
            for artifact in result.artifacts:
                slots, audio = asr_plan.get(artifact.segment_id, ([], []))
                metadata = _metadata_with_source_info(
                    _metadata_with_slots(artifact.metadata, slots), source.info
                )
                metadata = _metadata_with_media(
                    metadata,
                    artifact,
                    media,
                    config,
                    output_root,
                    media_error=media_error,
                )
                item = _segment_payload(output_root, artifact, audio, metadata)
                item["mode"] = "process"
                segments.append(item)
            return {
                "kind": "process",
                "operation_id": operation_id,
                "source": source.info.to_dict(),
                "segments": segments,
                "analysis_frames": result.analysis_frames,
                "dropped_frames": result.dropped_frames,
                "audio_gap_ms": result.audio_gap_ms,
                "stage_stats": result.stage_stats.to_dict(),
            }
        finally:
            self._source = None
            source.close()


def _python_version() -> tuple[int, int]:
    import sys  # noqa: PLC0415

    return sys.version_info.major, sys.version_info.minor


def _cancelled(cancel: Any) -> bool:
    return bool(cancel is not None and getattr(cancel, "is_set", lambda: False)())


def _validate_operation_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text or not all(ch.isalnum() or ch in "-_." for ch in text):
        raise VideoProcessorError(f"operation_id 非法: {value!r}")
    return text


def _coerce_spec(payload: Mapping[str, Any]) -> SourceSpec:
    raw = payload.get("source")
    kind = str(payload.get("source_kind") or "")
    if kind and isinstance(raw, Mapping):
        data = dict(raw)
        return SourceSpec(
            scheme=str(data.get("scheme") or ""),
            kind=str(data.get("kind") or kind),
            normalized=str(data.get("normalized") or ""),
            raw=str(data.get("raw") or data.get("normalized") or ""),
            path=data.get("path"),
            index=data.get("index"),
            root_pid=data.get("root_pid"),
        )
    return parse_source(str(raw or ""))


_REGISTERED = False


def register_video_processor() -> None:
    """按模块幂等注册 VIDEO Processor。"""

    global _REGISTERED
    if _REGISTERED:
        return
    register_processor(VideoProcessor)
    _REGISTERED = True


register_video_processor()


__all__ = [
    "AUDIO_DIRNAME",
    "MAX_AUDIO_HISTORY_MS",
    "AudioHistory",
    "VideoProcessor",
    "VideoProcessorError",
    "register_video_processor",
    "start_config",
]
