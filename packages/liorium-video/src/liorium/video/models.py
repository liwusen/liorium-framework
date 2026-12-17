"""视频领域模型：时间轴、segment metadata、ASR 槽位、声学结果与清单。

约束（计划 §9/§12）：

- 模型只保存文件**相对路径**与标量，不保存图片 / 音频 bytes；
- metadata 是磁盘上的唯一真相源，VFS 每次读取才读文件；
- 所有模型提供 ``to_dict()`` / ``from_dict()``，可直接写入 JSON。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any, Literal

VIDEO_METADATA_VERSION = 3


def _as_dict(value: Any) -> Any:
    """递归把 dataclass / tuple 转成 JSON 友好的值。"""

    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _as_dict(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_as_dict(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _as_dict(item) for key, item in value.items()}
    return value



@dataclass(slots=True)
class Timeline:
    """每操作单调毫秒时间轴；另存 wall-clock 与原始 PTS。"""

    start_ms: int
    end_ms: int
    wall_clock_start_ms: int | None = None
    wall_clock_end_ms: int | None = None
    pts_start_ms: int | None = None
    pts_end_ms: int | None = None

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Timeline:
        return cls(
            start_ms=int(data.get("start_ms", 0)),
            end_ms=int(data.get("end_ms", 0)),
            wall_clock_start_ms=data.get("wall_clock_start_ms"),
            wall_clock_end_ms=data.get("wall_clock_end_ms"),
            pts_start_ms=data.get("pts_start_ms"),
            pts_end_ms=data.get("pts_end_ms"),
        )


@dataclass(slots=True)
class FrameEntry:
    """一个已发布代表帧；``file`` 是相对 segment 目录的 posix 路径。"""

    timestamp_ms: int
    file: str
    width: int
    height: int
    wall_clock_ms: int | None = None
    pts_ms: int | None = None
    score: float = 0.0
    reasons: tuple[str, ...] = ()
    quality: float | None = None
    full_resolution: str | None = None
    """未压缩原图的 segment 相对路径；旧 metadata 为 None。"""
    full_resolution_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FrameEntry:
        return cls(
            timestamp_ms=int(data["timestamp_ms"]),
            file=str(data["file"]),
            width=int(data.get("width", 0)),
            height=int(data.get("height", 0)),
            wall_clock_ms=data.get("wall_clock_ms"),
            pts_ms=data.get("pts_ms"),
            score=float(data.get("score", 0.0)),
            reasons=tuple(str(item) for item in data.get("reasons") or ()),
            quality=data.get("quality"),
            full_resolution=data.get("full_resolution"),
            full_resolution_bytes=int(data.get("full_resolution_bytes", 0)),
        )


@dataclass(slots=True)
class ImageEntry:
    file: str
    width: int
    height: int
    format: str = "webp"
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImageEntry:
        return cls(
            file=str(data["file"]),
            width=int(data.get("width", 0)),
            height=int(data.get("height", 0)),
            format=str(data.get("format", "webp")),
            size_bytes=int(data.get("size_bytes", 0)),
        )


@dataclass(slots=True)
class VideoEntry:
    """已生成的 H.264/MP4 clip；``file`` 是相对 segment 目录的路径。"""

    file: str
    width: int = 0
    height: int = 0
    duration_ms: int = 0
    format: str = "mp4"
    codec: str = "h264"
    size_bytes: int = 0
    has_audio: bool = True

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VideoEntry:
        return cls(
            file=str(data["file"]),
            width=int(data.get("width", 0)),
            height=int(data.get("height", 0)),
            duration_ms=int(data.get("duration_ms", 0)),
            format=str(data.get("format", "mp4")),
            codec=str(data.get("codec", "h264")),
            size_bytes=int(data.get("size_bytes", 0)),
            has_audio=bool(data.get("has_audio", True)),
        )


@dataclass(slots=True)
class AudioEntry:
    """独立 WAV 音轨；图片段与视频段均可由 Processor 回填。"""

    file: str
    duration_ms: int = 0
    sample_rate: int = 16_000
    channels: int = 1
    format: str = "wav"
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AudioEntry:
        return cls(
            file=str(data["file"]),
            duration_ms=int(data.get("duration_ms", 0)),
            sample_rate=int(data.get("sample_rate", 16_000)),
            channels=int(data.get("channels", 1)),
            format=str(data.get("format", "wav")),
            size_bytes=int(data.get("size_bytes", 0)),
        )


@dataclass(slots=True)
class OcrLine:
    """一次 OCR 识别出的一行文字及其原图像素框。"""

    text: str
    bbox: tuple[int, int, int, int]
    confidence: float | None = None
    location: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OcrLine:
        bbox = tuple(int(value) for value in data.get("bbox") or (0, 0, 0, 0))
        if len(bbox) != 4:
            raise ValueError("OcrLine.bbox 必须包含 4 个整数")
        return cls(
            text=str(data.get("text", "")),
            bbox=bbox,  # type: ignore[arg-type]
            confidence=data.get("confidence"),
            location=str(data.get("location", "")),
        )


@dataclass(slots=True)
class OcrTextState:
    """一个文字区域在一段时间内的完整文本状态；同一区域可有多个状态。"""

    region_id: str
    start_ms: int
    end_ms: int
    text: str
    bbox: tuple[int, int, int, int]
    confidence: float | None = None
    location: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OcrTextState:
        bbox = tuple(int(value) for value in data.get("bbox") or (0, 0, 0, 0))
        if len(bbox) != 4:
            raise ValueError("OcrTextState.bbox 必须包含 4 个整数")
        return cls(
            region_id=str(data.get("region_id", "")),
            start_ms=int(data.get("start_ms", 0)),
            end_ms=int(data.get("end_ms", 0)),
            text=str(data.get("text", "")),
            bbox=bbox,  # type: ignore[arg-type]
            confidence=data.get("confidence"),
            location=str(data.get("location", "")),
        )


@dataclass(slots=True)
class AsrSegment:
    """句段时间，相对整段音频块起点（Realm 合并时再加块起点）。"""

    start_ms: int
    end_ms: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AsrSegment:
        return cls(
            start_ms=int(data.get("start_ms", 0)),
            end_ms=int(data.get("end_ms", 0)),
            text=str(data.get("text", "")),
        )


@dataclass(slots=True)
class AsrSlot:
    """一段待转写音频的槽位；pipeline 只登记，Realm 负责调度与回填。"""

    index: int
    start_ms: int
    end_ms: int
    status: str = "pending"
    provider: str | None = None
    language: str | None = None
    text: str | None = None
    segments: tuple[AsrSegment, ...] = ()
    version: int = 0
    error: str | None = None

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AsrSlot:
        return cls(
            index=int(data.get("index", 0)),
            start_ms=int(data.get("start_ms", 0)),
            end_ms=int(data.get("end_ms", 0)),
            status=str(data.get("status", "pending")),
            provider=data.get("provider"),
            language=data.get("language"),
            text=data.get("text"),
            segments=tuple(AsrSegment.from_dict(item) for item in data.get("segments") or ()),
            version=int(data.get("version", 0)),
            error=data.get("error"),
        )


@dataclass(slots=True)
class AcousticEvent:
    """只描述声音现象，不做“音乐/掌声/爆炸”等语义猜测。"""

    kind: str
    start_ms: int
    end_ms: int
    measure: str = ""
    value: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AcousticEvent:
        return cls(
            kind=str(data["kind"]),
            start_ms=int(data.get("start_ms", 0)),
            end_ms=int(data.get("end_ms", 0)),
            measure=str(data.get("measure", "")),
            value=float(data.get("value", 0.0)),
        )


@dataclass(slots=True)
class AcousticsSummary:
    enabled: bool = False
    sample_rate: int = 16_000
    channels: int = 1
    duration_ms: int = 0
    speech_ms: int = 0
    silence_ms: int = 0
    speech_ratio: float = 0.0
    silence_ratio: float = 0.0
    rms_dbfs: float | None = None
    peak_dbfs: float | None = None
    dynamic_range_db: float | None = None
    spectral_centroid_hz: float | None = None
    spectral_flux: float | None = None
    onset_count: int = 0
    events: tuple[AcousticEvent, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AcousticsSummary:
        return cls(
            enabled=bool(data.get("enabled", False)),
            sample_rate=int(data.get("sample_rate", 16_000)),
            channels=int(data.get("channels", 1)),
            duration_ms=int(data.get("duration_ms", 0)),
            speech_ms=int(data.get("speech_ms", 0)),
            silence_ms=int(data.get("silence_ms", 0)),
            speech_ratio=float(data.get("speech_ratio", 0.0)),
            silence_ratio=float(data.get("silence_ratio", 0.0)),
            rms_dbfs=data.get("rms_dbfs"),
            peak_dbfs=data.get("peak_dbfs"),
            dynamic_range_db=data.get("dynamic_range_db"),
            spectral_centroid_hz=data.get("spectral_centroid_hz"),
            spectral_flux=data.get("spectral_flux"),
            onset_count=int(data.get("onset_count", 0)),
            events=tuple(AcousticEvent.from_dict(item) for item in data.get("events") or ()),
        )


@dataclass(slots=True)
class DropStats:
    dropped_frames: int = 0
    analysis_skipped: int = 0
    audio_gap_ms: int = 0
    asr_missing: int = 0
    omitted_ranges: tuple[tuple[int, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DropStats:
        return cls(
            dropped_frames=int(data.get("dropped_frames", 0)),
            analysis_skipped=int(data.get("analysis_skipped", 0)),
            audio_gap_ms=int(data.get("audio_gap_ms", 0)),
            asr_missing=int(data.get("asr_missing", 0)),
            omitted_ranges=tuple(
                (int(item[0]), int(item[1])) for item in data.get("omitted_ranges") or ()
            ),
        )


@dataclass(slots=True)
class ProcessingMeta:
    mode: str
    analysis_fps: float
    actual_analysis_fps: float
    chunks: int
    analysis_frames: int
    version: int = VIDEO_METADATA_VERSION
    pipeline_version: str = ""
    disabled_stages: tuple[str, ...] = ()
    degraded_reasons: tuple[str, ...] = ()
    ocr_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProcessingMeta:
        return cls(
            mode=str(data.get("mode", "realtime")),
            analysis_fps=float(data.get("analysis_fps", 0.0)),
            actual_analysis_fps=float(data.get("actual_analysis_fps", 0.0)),
            chunks=int(data.get("chunks", 1)),
            analysis_frames=int(data.get("analysis_frames", 0)),
            version=int(data.get("version", VIDEO_METADATA_VERSION)),
            pipeline_version=str(data.get("pipeline_version", "")),
            disabled_stages=tuple(str(item) for item in data.get("disabled_stages") or ()),
            degraded_reasons=tuple(str(item) for item in data.get("degraded_reasons") or ()),
            ocr_enabled=bool(data.get("ocr_enabled", False)),
        )


@dataclass(slots=True)
class SegmentMetadata:
    """磁盘 segment 的完整 metadata；不内联任何图片 bytes。"""

    segment_id: str
    operation_id: str
    owner_kind: str
    source: str
    profile: str
    timeline: Timeline
    config: dict[str, Any]
    processing: ProcessingMeta
    frames: tuple[FrameEntry, ...] = ()
    contact_sheet: ImageEntry | None = None
    summary: str | None = None
    asr: tuple[AsrSlot, ...] = ()
    acoustics: AcousticsSummary = field(default_factory=AcousticsSummary)
    degraded: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    drops: DropStats = field(default_factory=DropStats)
    created_at: str = ""
    expires_at: str = ""
    expires_at_ms: int = 0
    version: int = VIDEO_METADATA_VERSION
    watch_id: str | None = None
    process_id: str | None = None
    media_kind: Literal["image", "video"] = "image"
    video: VideoEntry | None = None
    audio: AudioEntry | None = None
    ocr: tuple[OcrTextState, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = _as_dict(self)
        data["frames"] = [frame.to_dict() for frame in self.frames]
        data["asr"] = [slot.to_dict() for slot in self.asr]
        data["contact_sheet"] = self.contact_sheet.to_dict() if self.contact_sheet else None
        data["acoustics"] = self.acoustics.to_dict()
        data["drops"] = self.drops.to_dict()
        data["timeline"] = self.timeline.to_dict()
        data["config"] = {str(key): value for key, value in self.config.items()}
        data["processing"] = self.processing.to_dict()
        data["video"] = self.video.to_dict() if self.video else None
        data["audio"] = self.audio.to_dict() if self.audio else None
        data["ocr"] = [item.to_dict() for item in self.ocr]
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SegmentMetadata:
        media_kind = str(data.get("media_kind", "image"))
        if media_kind not in {"image", "video"}:
            raise ValueError(f"未知 media_kind: {media_kind!r}")
        return cls(
            segment_id=str(data["segment_id"]),
            operation_id=str(data.get("operation_id", "")),
            owner_kind=str(data.get("owner_kind", "watch")),
            source=str(data.get("source", "")),
            profile=str(data.get("profile", "generic")),
            timeline=Timeline.from_dict(data.get("timeline") or {}),
            config=dict(data.get("config") or {}),
            processing=ProcessingMeta.from_dict(data.get("processing") or {}),
            media_kind=media_kind,  # type: ignore[arg-type]
            video=VideoEntry.from_dict(data["video"]) if data.get("video") else None,
            audio=AudioEntry.from_dict(data["audio"]) if data.get("audio") else None,
            ocr=tuple(OcrTextState.from_dict(item) for item in data.get("ocr") or ()),
            frames=tuple(FrameEntry.from_dict(item) for item in data.get("frames") or ()),
            contact_sheet=(
                ImageEntry.from_dict(data["contact_sheet"])
                if data.get("contact_sheet")
                else None
            ),
            summary=data.get("summary"),
            asr=tuple(AsrSlot.from_dict(item) for item in data.get("asr") or ()),
            acoustics=AcousticsSummary.from_dict(data.get("acoustics") or {}),
            degraded=tuple(str(item) for item in data.get("degraded") or ()),
            missing=tuple(str(item) for item in data.get("missing") or ()),
            drops=DropStats.from_dict(data.get("drops") or {}),
            created_at=str(data.get("created_at", "")),
            expires_at=str(data.get("expires_at", "")),
            expires_at_ms=int(data.get("expires_at_ms", 0)),
            version=int(data.get("version", VIDEO_METADATA_VERSION)),
            watch_id=data.get("watch_id"),
            process_id=data.get("process_id"),
        )


@dataclass(slots=True)
class SegmentRef:
    """manifest 中的一条轻量引用；只保存媒体 URI，不内联 bytes。"""

    segment_id: str
    start_ms: int
    end_ms: int
    metadata_uri: str
    contact_sheet_uri: str | None = None
    summary_uri: str | None = None
    frames: tuple[str, ...] = ()
    full_resolution: tuple[str, ...] = ()
    media_kind: Literal["image", "video"] = "image"
    video_uri: str | None = None
    audio_uri: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SegmentRef:
        media_kind = str(data.get("media_kind", "image"))
        if media_kind not in {"image", "video"}:
            raise ValueError(f"未知 media_kind: {media_kind!r}")
        return cls(
            segment_id=str(data["segment_id"]),
            start_ms=int(data.get("start_ms", 0)),
            end_ms=int(data.get("end_ms", 0)),
            metadata_uri=str(data.get("metadata_uri", "")),
            media_kind=media_kind,  # type: ignore[arg-type]
            contact_sheet_uri=data.get("contact_sheet_uri"),
            summary_uri=data.get("summary_uri"),
            video_uri=data.get("video_uri"),
            audio_uri=data.get("audio_uri"),
            frames=tuple(str(item) for item in data.get("frames") or ()),
            full_resolution=tuple(str(item) for item in data.get("full_resolution") or ()),
        )


@dataclass(slots=True)
class ProcessManifest:
    process_id: str
    source: str
    profile: str
    segments: tuple[SegmentRef, ...] = ()
    summary_uri: str | None = None
    created_at: str = ""
    expires_at: str = ""
    degraded: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    full_audio_uri: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProcessManifest:
        return cls(
            process_id=str(data.get("process_id", "")),
            source=str(data.get("source", "")),
            profile=str(data.get("profile", "generic")),
            segments=tuple(SegmentRef.from_dict(item) for item in data.get("segments") or ()),
            summary_uri=data.get("summary_uri"),
            full_audio_uri=data.get("full_audio_uri"),
            created_at=str(data.get("created_at", "")),
            expires_at=str(data.get("expires_at", "")),
            degraded=tuple(str(item) for item in data.get("degraded") or ()),
            missing=tuple(str(item) for item in data.get("missing") or ()),
        )


@dataclass(slots=True)
class ProcessResult:
    """离线 ``process`` 的返回值：只返回清单地址，不触发任何 Agent 事件。"""

    process_id: str
    manifest_uri: str
    manifest: ProcessManifest
    segment_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass(slots=True)
class WatchStatus:
    """实时 watch 状态；高频进度只放这里，不写 system prompt。"""

    watch_id: str
    state: str
    source: str
    profile: str
    config_fingerprint: str
    created_at: str = ""
    updated_at: str = ""
    segment_count: int = 0
    last_segment_id: str | None = None
    queue_depth: int = 0
    asr_status: str = "idle"
    degraded_reasons: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass(slots=True)
class AudioBlockRef:
    """一段音频块的元数据；音频 bytes 只存在于临时文件。"""

    index: int
    start_ms: int
    end_ms: int
    sample_rate: int = 16_000
    channels: int = 1
    gap_before_ms: int = 0

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


__all__ = [
    "VIDEO_METADATA_VERSION",
    "AcousticEvent",
    "AcousticsSummary",
    "AudioEntry",
    "AsrSegment",
    "AsrSlot",
    "AudioBlockRef",
    "DropStats",
    "FrameEntry",
    "ImageEntry",
    "ProcessManifest",
    "ProcessResult",
    "ProcessingMeta",
    "SegmentMetadata",
    "SegmentRef",
    "Timeline",
    "VideoEntry",
    "WatchStatus",
]
