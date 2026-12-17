"""视频配置：宿主硬策略、Agent 算法选项、内置 Profile 与不可变 resolved 快照。

分两层（计划 §5.1）：

- :class:`HostPolicy` 由宿主配置，只描述能力、凭据与硬资源上限；
- Agent 在每个 watch/process 上提交 ``profile + options``；Agent 只能把值调到
  宿主上限以内，越界整次拒绝，绝不静默截断。

解析规则（计划 §5.1/§5.2）：内置 Profile 与显式 options 递归深合并——字典逐层
合并，数组与标量整体替换；未知字段直接拒绝。解析结果 :class:`ResolvedConfig`
不可变，并带稳定指纹供 Processor 实例配置隔离与 segment metadata 记录。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

CONFIG_VERSION = 1
"""resolved 配置快照的语义版本；字段含义变化时递增。"""

PROCESSING_VERSION = 1
"""pipeline 处理结果的语义版本；写入每个 segment 的 metadata。"""

PIPELINE_VERSION = "p3.2"
"""纯 pipeline 实现版本；用于离线/实时结果的可追溯性。"""

ProfileName = Literal["screen", "generic"]


class VideoConfigError(ValueError):
    """配置非法（未知字段、越界、Profile 不存在、跨字段矛盾）。"""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_assignment=True)


class HostPolicy(_Model):
    """宿主可控的硬上限；Agent 不能越过。"""

    allowed_schemes: tuple[str, ...] = ("file", "camera", "screen")
    allowed_asr_providers: tuple[str, ...] = (
        "funasr",
        "whisper",
        "openai",
        "mimo",
        "deepseek",
        "faustbot_cloud",
    )
    max_active_watches: int = Field(default=4, ge=1, le=64)
    max_analysis_fps: float = Field(default=16.0, gt=0, le=120)
    max_collage_pixels: int = Field(default=4_000_000, ge=64_000)
    max_frame_budget: int = Field(default=16, ge=1, le=64)
    max_queue_items: int = Field(default=64, ge=1, le=4096)
    max_retention_seconds: int = Field(default=7_200, ge=60)
    max_segments_per_operation: int = Field(default=500, ge=1)
    disk_quota_bytes: int = Field(default=2 * 1024**3, ge=1)
    #: 单个视频 clip 与单个音频文件的字节硬上限；媒体生成器必须在此之前失败。
    max_video_bytes: int = Field(default=256 * 1024**2, ge=1)
    max_audio_bytes: int = Field(default=64 * 1024**2, ge=1)
    start_timeout_s: float = Field(default=30.0, gt=0)
    cancel_timeout_s: float = Field(default=10.0, gt=0)
    #: 允许 ``screen://process/<pid>`` 观察的根 PID 闭区间；None 表示不限制（宿主自行负责）。
    allowed_process_root_pids: tuple[int, int] | None = None

    @field_validator("allowed_schemes", "allowed_asr_providers")
    @classmethod
    def _non_empty_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not item for item in value):
            raise ValueError("列表不能为空，也不能包含空字符串")
        if len(set(value)) != len(value):
            raise ValueError("列表不能包含重复项")
        return value

    @field_validator("allowed_process_root_pids")
    @classmethod
    def _pid_range(cls, value: tuple[int, int] | None) -> tuple[int, int] | None:
        if value is None:
            return None
        low, high = value
        if low < 0 or high < low:
            raise ValueError("进程根 PID 区间必须满足 0 <= low <= high")
        return value


class GlobalChangeOptions(_Model):
    """全局突变检测（缩小灰度图 + pHash + HSV 直方图）。"""

    enabled: bool = True
    absolute_threshold: float = Field(default=0.16, ge=0, le=1)
    adaptive: bool = True
    median_window: int = Field(default=31, ge=3, le=301)
    mad_k: float = Field(default=3.0, ge=0, le=20)
    #: 滞回低位比例：高位触发后，低于 ``high * hysteresis`` 才释放。
    hysteresis: float = Field(default=0.55, gt=0, le=1)
    #: 超过该值视为“确定突变”，不再为判断是否镜头运动而跑光流。
    certain_threshold: float = Field(default=0.55, ge=0, le=1)
    #: 硬切要求变化覆盖足够宽：字幕/局部 UI 变化不得触发切段。
    min_cut_area: float = Field(default=0.35, ge=0, le=1)
    min_cut_top_area: float = Field(default=0.10, ge=0, le=1)
    min_cut_regions: int = Field(default=3, ge=1, le=1000)

    @model_validator(mode="after")
    def _ordering(self) -> GlobalChangeOptions:
        if self.certain_threshold < self.absolute_threshold:
            raise ValueError("certain_threshold 不能小于 absolute_threshold")
        return self


class LocalChangeOptions(_Model):
    """局部变化（网格 SSIM / 像素差），给出变化面积与区域。"""

    enabled: bool = True
    grid_cols: int = Field(default=6, ge=1, le=32)
    grid_rows: int = Field(default=4, ge=1, le=32)
    absolute_threshold: float = Field(default=0.18, ge=0, le=1)
    adaptive: bool = True
    median_window: int = Field(default=31, ge=3, le=301)
    mad_k: float = Field(default=3.0, ge=0, le=20)
    hysteresis: float = Field(default=0.55, gt=0, le=1)


class FlowOptions(_Model):
    """可选镜头运动估计：Shi-Tomasi 角点 + Lucas-Kanade 稀疏光流。"""

    enabled: bool = False
    max_shift_px: float = Field(default=16.0, gt=0, le=256)
    min_coherence: float = Field(default=0.12, ge=0, le=1)
    max_residual: float = Field(default=0.12, ge=0, le=1)
    #: 归一化位移达到该值才被当作镜头运动（而非普通噪声/局部动作）。
    min_motion: float = Field(default=0.004, ge=0, le=1)
    #: 稀疏光流参数（仅在 flow.enabled 时生效；cv2 缺失会显式降级）。
    max_corners: int = Field(default=120, ge=8, le=1000)
    quality_level: float = Field(default=0.01, gt=0, le=1)
    min_distance: float = Field(default=7.0, gt=0, le=256)
    block_size: int = Field(default=7, ge=3, le=31)
    win_size: int = Field(default=21, ge=5, le=101)
    max_level: int = Field(default=3, ge=0, le=8)
    fb_max_error_px: float = Field(default=1.5, gt=0, le=32)
    min_inliers: int = Field(default=6, ge=3, le=1000)


class OcrOptions(_Model):
    """可选 OCR：文字状态写入 metadata/summary，字幕不参与切段。"""

    enabled: bool = False
    min_change: float = Field(default=0.02, ge=0, le=1)
    max_per_segment: int = Field(default=16, ge=1, le=64)
    languages: tuple[str, ...] = ("eng",)
    #: auto 先按 bottom_band 快扫，找不到文字时回退整帧；不把固定裁切当语义。
    layout: Literal["auto", "bottom_band", "full"] = "auto"
    #: off=只辅助选帧；timeline=只输出文字时间轴；frames/both=额外保留文字状态图。
    text_states: Literal["off", "timeline", "frames", "both"] = "timeline"
    #: text_states=frames/both 时才让字幕状态占用代表帧预算。
    keep_state_frames: bool = False
    min_confidence: float = Field(default=0.6, ge=0, le=1)
    layout_min_confidence: float = Field(default=0.3, ge=0, le=1)
    #: 版面缓存刷新间隔；文字位置未变时不重复全帧 OCR。
    layout_refresh_ms: int = Field(default=2000, ge=100, le=60_000)
    #: 硬切后延迟版面探测，跳过只闪现几帧的短镜头。
    layout_after_cut_ms: int = Field(default=900, ge=0, le=10_000)
    #: 两次内容 OCR 的最小间隔；打字机逐帧变化不逐帧识别。
    content_interval_ms: int = Field(default=400, ge=0, le=60_000)
    #: 文字持续变化时的最长等待；超过后强制识别一次，避免永远等不到稳定帧。
    content_max_wait_ms: int = Field(default=3_000, ge=100, le=60_000)
    #: 文字停止变化后的稳定确认时长；等到打字机完全停稳再识别。
    content_settle_ms: int = Field(default=200, ge=0, le=5_000)
    #: 文字行裁剪余量（像素）与放大倍数；只用于内容 OCR，版面探测仍看原图。
    crop_padding: int = Field(default=12, ge=0, le=256)
    crop_scale: float = Field(default=2.5, ge=1.0, le=4.0)
    #: 内容裁剪只保留足够可信的行；低置信度版面噪声不进裁剪队列。
    crop_min_confidence: float = Field(default=0.5, ge=0, le=1)
    #: 整帧版面探测的缩放；只影响探测，内容裁剪仍用原分辨率。
    layout_scale: float = Field(default=0.5, ge=0.25, le=1.0)
    max_regions: int = Field(default=32, ge=1, le=256)
    #: OCR 适配器自行解释；常见实现是 pytesseract 的 ``--psm``。
    psm: int = Field(default=6, ge=0, le=13)

    @field_validator("languages")
    @classmethod
    def _languages(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not item for item in value):
            raise ValueError("languages 不能为空")
        return value


class FrameSelectionOptions(_Model):
    """代表帧选择：预算、近重复归并、差异增益与时间覆盖。"""

    budget: int = Field(default=6, ge=1, le=64)
    #: 离线 process 的全局上限，避免每个短碎片各占一份预算。
    max_total: int = Field(default=512, ge=1, le=10_000)
    per_minute: int = Field(default=30, ge=1, le=1_000)
    min_interval_ms: int = Field(default=600, ge=0)
    #: 画面近重复阈值：字幕带以外 16x9 灰度平均差；只改字幕的帧会归并。
    near_duplicate_distance: float = Field(default=0.12, ge=0, le=1)
    #: 同时要求灰度/饱和度的高差异分位不过高，避免把真实新物体并进字幕组。
    near_duplicate_peak: float = Field(default=0.30, ge=0, le=1)
    near_duplicate_saturation: float = Field(default=0.08, ge=0, le=1)
    #: 局部画面活动明显时放宽重复判断，避免挥手/走动被并成一张。
    near_duplicate_motion_distance: float = Field(default=0.006, ge=0, le=1)
    #: 底部字幕带占比；比较画面时裁掉，不把字幕变化当视觉变化。
    subtitle_band: float = Field(default=0.22, ge=0, le=0.6)
    min_gain: float = Field(default=0.02, ge=0, le=1)
    max_pool: int = Field(default=32, ge=4, le=512)
    time_coverage_bins: int = Field(default=6, ge=1, le=64)
    blur_weight: float = Field(default=0.55, ge=0, le=1)
    exposure_weight: float = Field(default=0.30, ge=0, le=1)
    text_weight: float = Field(default=0.15, ge=0, le=1)


class CollageOptions(_Model):
    """自适应规则网格拼图；先减帧，绝不无限缩小格子。"""

    enabled: bool = True
    #: 拼图最多六格；超过就按差异与时间覆盖保留代表帧。
    max_frames: int = Field(default=6, ge=1, le=6)
    max_pixels: int = Field(default=2_000_000, ge=10_000)
    target_cell_width: int = Field(default=560, ge=64, le=2048)
    min_cell_width: int = Field(default=160, ge=32, le=1024)
    min_cell_height: int = Field(default=90, ge=32, le=1024)
    label_height: int = Field(default=20, ge=0, le=120)
    quality: int = Field(default=80, ge=1, le=100)

    @model_validator(mode="after")
    def _cell_sizes(self) -> CollageOptions:
        if self.min_cell_width > self.target_cell_width:
            raise ValueError("min_cell_width 不能大于 target_cell_width")
        if self.max_pixels < self.min_cell_width * (self.min_cell_height + self.label_height):
            raise ValueError("max_pixels 放不下一个最小可读格子")
        return self


class AcousticsOptions(_Model):
    """16 kHz 单声道声学启发式；只输出可解释指标与事件。"""

    enabled: bool = True
    sample_rate: int = Field(default=16_000, ge=8_000, le=48_000)
    frame_ms: int = Field(default=20, ge=5, le=200)
    vad_ratio: float = Field(default=2.5, ge=1.0, le=20)
    vad_floor_dbfs: float = Field(default=-55.0, ge=-120.0, le=0.0)
    min_speech_ms: int = Field(default=120, ge=20)
    long_silence_ms: int = Field(default=1_500, ge=100)
    loud_burst_db: float = Field(default=12.0, ge=0.0, le=80.0)
    compute_spectral_centroid: bool = True
    compute_spectral_flux: bool = True
    compute_onsets: bool = True


class AsrOptions(_Model):
    """异步 ASR 槽位；pipeline 只切块并登记槽位，不调用 speech 栈。"""

    enabled: bool = False
    provider: str | None = None
    grace_ms: int = Field(default=3_000, ge=0)
    language: str | None = None
    #: 单块最长音频；VAD 块也不得超过该值，避免一次转写超时。
    max_block_ms: int = Field(default=20_000, ge=1_000)
    #: VAD 句间停顿 / 预卷 / 目标块长；短于 min_chunk 的碎片不单独调用 ASR。
    sentence_gap_ms: int = Field(default=300, ge=50)
    padding_ms: int = Field(default=200, ge=0, le=2_000)
    target_ms: int = Field(default=10_000, ge=1_000)
    max_silence_ms: int = Field(default=2_000, ge=100)
    min_chunk_ms: int = Field(default=500, ge=200)
    #: ASR 并发；None 时按 Provider 决定：DeepSeek=40，其它=4。
    concurrency: int | None = Field(default=None, ge=1, le=128)

    def concurrency_for(self, default_provider: str | None = None) -> int:
        if self.concurrency is not None:
            return int(self.concurrency)
        provider = (self.provider or default_provider or "").strip().lower()
        return 40 if provider == "deepseek" else 4

    @model_validator(mode="after")
    def _ordering(self) -> AsrOptions:
        if self.min_chunk_ms > self.target_ms:
            raise ValueError("asr.min_chunk_ms 不能大于 target_ms")
        if self.target_ms > self.max_block_ms:
            raise ValueError("asr.target_ms 不能大于 max_block_ms")
        if self.max_silence_ms < self.sentence_gap_ms:
            raise ValueError("asr.max_silence_ms 不能小于 sentence_gap_ms")
        return self


class SegmentOptions(_Model):
    """处理块与逻辑片段的时间边界。"""

    min_ms: int = Field(default=2_000, ge=0)
    #: 逻辑片段的最长目标；静止时只续期，不强制重复发布。
    max_ms: int = Field(default=120_000, ge=1_000)
    chunk_min_ms: int = Field(default=2_000, ge=100)
    chunk_max_ms: int = Field(default=12_000, ge=500)
    #: 变化结束后静默多久才切段；0 = 沿用旧的“活动开始/结束”行为。
    settle_ms: int = Field(default=0, ge=0, le=10_000)
    #: image 是否沿用在活动开始切段；mixed 为隔离动态段总是在开始/结束切段。
    cut_on_activity_start: bool = True
    #: 是否把 OCR 文字/打字机变化计入 settle 判定；AI 可在 watch options 里关闭。
    typewriter: bool = True

    @model_validator(mode="after")
    def _ordering(self) -> SegmentOptions:
        if self.min_ms > self.max_ms:
            raise ValueError("segment.min_ms 不能大于 max_ms")
        if self.chunk_min_ms > self.chunk_max_ms:
            raise ValueError("chunk_min_ms 不能大于 chunk_max_ms")
        if self.max_ms < self.chunk_max_ms:
            raise ValueError("segment.max_ms 不能小于 chunk_max_ms")
        return self


class RetentionOptions(_Model):
    seconds: int = Field(default=3_600, ge=1)
    max_segments: int = Field(default=200, ge=1)


class NotificationOptions(_Model):
    """实时通知 gate 的有界队列长度（Realm 消费；不默认注入周期 context）。"""

    pending_deliveries: int = Field(default=4, ge=1, le=64)
    pending_segments: int = Field(default=4, ge=1, le=64)


class OutputOptions(_Model):
    """图片优先的输出契约；mixed 只标记真实动态段，不在 pipeline 伪造媒体。"""

    mode: Literal["image", "mixed"] = "image"
    #: image 模式连续视觉活动的软切目标；mixed 也用它作为有界动态段目标。
    #: 仅当段内累计活动帧比例达到 mixed_min_activity_ratio 才按此值软切。
    image_active_max_ms: int = Field(default=3_000, ge=250, le=120_000)
    #: mixed 中段内活动帧占比与最短时长同时满足时才标记为 video。
    mixed_min_activity_ratio: float = Field(default=0.20, ge=0, le=1)
    mixed_min_duration_ms: int = Field(default=1_000, ge=0, le=120_000)


class StreamOptions(_Model):
    """一个 watch/process 的完整算法选项（不可变）。"""

    analysis_fps: float = Field(default=4.0, gt=0, le=120)
    auto_degrade: bool = True
    output: OutputOptions = Field(default_factory=OutputOptions)
    segment: SegmentOptions = Field(default_factory=SegmentOptions)
    global_change: GlobalChangeOptions = Field(default_factory=GlobalChangeOptions)
    local_change: LocalChangeOptions = Field(default_factory=LocalChangeOptions)
    flow: FlowOptions = Field(default_factory=FlowOptions)
    ocr: OcrOptions = Field(default_factory=OcrOptions)
    frames: FrameSelectionOptions = Field(default_factory=FrameSelectionOptions)
    collage: CollageOptions = Field(default_factory=CollageOptions)
    acoustics: AcousticsOptions = Field(default_factory=AcousticsOptions)
    asr: AsrOptions = Field(default_factory=AsrOptions)
    retention: RetentionOptions = Field(default_factory=RetentionOptions)
    notifications: NotificationOptions = Field(default_factory=NotificationOptions)


#: 内置 Profile 的原始默认值；显式 options 会深合并覆盖它们。
_PROFILES: dict[str, dict[str, Any]] = {
    "screen": {
        "analysis_fps": 2.0,
        "flow": {"enabled": False},
        "ocr": {"enabled": True, "languages": ("chi_sim", "eng")},
        "frames": {"budget": 9, "min_interval_ms": 700},
        "collage": {"target_cell_width": 640},
        "segment": {
            "min_ms": 3_000,
            "settle_ms": 800,
            "cut_on_activity_start": False,
            "typewriter": True,
        },
        "global_change": {
            "absolute_threshold": 0.24,
            "min_cut_area": 0.35,
            "min_cut_top_area": 0.10,
            "min_cut_regions": 3,
        },
        "local_change": {"absolute_threshold": 0.14},
    },
    "generic": {
        "analysis_fps": 4.0,
        "flow": {"enabled": True},
        "ocr": {
            "enabled": True,
            "languages": ("chi_sim", "eng"),
            "layout": "auto",
            "text_states": "timeline",
            "keep_state_frames": False,
            "max_per_segment": 64,
        },
        "frames": {"budget": 6, "min_interval_ms": 500},
        "collage": {"target_cell_width": 520},
        "global_change": {"absolute_threshold": 0.16},
        "local_change": {"absolute_threshold": 0.20},
    },
}

PROFILE_NAMES: tuple[str, ...] = tuple(_PROFILES)


def profile_defaults(name: str) -> dict[str, Any]:
    """返回某内置 Profile 的深拷贝默认值；未知名称抛 :class:`VideoConfigError`。"""

    try:
        raw = _PROFILES[name]
    except KeyError:
        raise VideoConfigError(
            f"未知 profile {name!r}；可用: {', '.join(PROFILE_NAMES)}"
        ) from None
    return _deep_copy(raw)


def profiles() -> dict[str, dict[str, Any]]:
    """内置 Profile 的完整默认树（只读用途；返回深拷贝）。"""

    return {name: _deep_copy(raw) for name, raw in _PROFILES.items()}


def _deep_copy(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _deep_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_copy(item) for item in value]
    return value


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """递归合并：字典逐层合并；数组与标量整体替换（计划 §5.1）。"""

    merged: dict[str, Any] = {str(key): _deep_copy(value) for key, value in base.items()}
    for key, value in override.items():
        key = str(key)
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = _deep_copy(value)
    return merged


def _unknown_paths(value: Any, prefix: str = "") -> list[str]:
    """在 pydantic 校验前找出 options 里拼错的键，给出完整路径。"""

    if not isinstance(value, Mapping):
        return []
    model: type[BaseModel] = StreamOptions
    current: Any = model
    for part in prefix.split(".") if prefix else ():
        fields = getattr(current, "model_fields", {})
        annotation = fields.get(part)
        if annotation is None:
            return [prefix]
        current = annotation.annotation

    fields = getattr(current, "model_fields", None)
    if fields is None:
        return []
    unknown: list[str] = []
    for key, item in value.items():
        if key not in fields:
            unknown.append(f"{prefix}.{key}".lstrip("."))
            continue
        annotation = fields[key].annotation
        if isinstance(item, Mapping) and hasattr(annotation, "model_fields"):
            unknown.extend(_unknown_paths(item, f"{prefix}.{key}".lstrip(".")))
    return unknown


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    """不可变的完整配置快照：profile + options + 宿主策略 + 稳定指纹。"""

    profile: str
    options: StreamOptions
    policy: HostPolicy
    fingerprint: str
    config_version: int = CONFIG_VERSION
    processing_version: int = PROCESSING_VERSION
    pipeline_version: str = PIPELINE_VERSION

    def snapshot(self) -> dict[str, Any]:
        """JSON 可序列化的完整快照（新对象，不暴露内部引用）。"""

        return {
            "profile": self.profile,
            "config_version": self.config_version,
            "processing_version": self.processing_version,
            "pipeline_version": self.pipeline_version,
            "options": self.options.model_dump(mode="json"),
            "policy": self.policy.model_dump(mode="json"),
        }

    def metadata(self) -> dict[str, Any]:
        """写进 segment metadata 的精简配置标识。"""

        return {
            "profile": self.profile,
            "fingerprint": self.fingerprint,
            "config_version": self.config_version,
            "processing_version": self.processing_version,
            "pipeline_version": self.pipeline_version,
        }


def resolve_config(
    profile: ProfileName | str = "generic",
    options: Mapping[str, Any] | None = None,
    *,
    policy: HostPolicy | None = None,
) -> ResolvedConfig:
    """解析并校验配置，返回不可变快照。

    越界、未知字段、跨字段矛盾都抛 :class:`VideoConfigError`；不静默截断。
    """

    policy = policy or HostPolicy()
    if not isinstance(policy, HostPolicy):
        try:
            policy = HostPolicy.model_validate(policy)
        except ValidationError as exc:  # pragma: no cover - 调用方直接传模型
            raise VideoConfigError(f"宿主策略非法: {exc}") from None

    raw_options: dict[str, Any] = _deep_copy(options or {})
    if not isinstance(raw_options, dict):
        raise VideoConfigError("options 必须是字典")

    unknown = _unknown_paths(raw_options)
    if unknown:
        raise VideoConfigError(f"options 含未知字段: {', '.join(sorted(unknown))}")

    merged = deep_merge(profile_defaults(profile), raw_options)
    try:
        resolved = StreamOptions.model_validate(merged)
    except ValidationError as exc:
        raise VideoConfigError(f"配置校验失败: {exc}") from None

    _check_policy(resolved, policy)

    canonical = json.dumps(
        {
            "profile": profile,
            "options": resolved.model_dump(mode="json"),
            "policy": policy.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return ResolvedConfig(
        profile=profile,
        options=resolved,
        policy=policy,
        fingerprint=fingerprint,
    )


def _check_policy(options: StreamOptions, policy: HostPolicy) -> None:
    def reject(message: str) -> None:
        raise VideoConfigError(message)

    if options.analysis_fps > policy.max_analysis_fps:
        reject(
            f"analysis_fps={options.analysis_fps} 超过宿主上限 {policy.max_analysis_fps}"
        )
    if options.frames.budget > policy.max_frame_budget:
        reject(f"frames.budget={options.frames.budget} 超过宿主上限 {policy.max_frame_budget}")
    if options.frames.max_pool < options.frames.budget:
        reject("frames.max_pool 不能小于 frames.budget")
    if options.collage.max_pixels > policy.max_collage_pixels:
        reject(
            f"collage.max_pixels={options.collage.max_pixels} 超过宿主上限 "
            f"{policy.max_collage_pixels}"
        )
    if options.retention.seconds > policy.max_retention_seconds:
        reject(
            f"retention.seconds={options.retention.seconds} 超过宿主上限 "
            f"{policy.max_retention_seconds}"
        )
    if options.retention.max_segments > policy.max_segments_per_operation:
        reject(
            f"retention.max_segments={options.retention.max_segments} 超过宿主上限 "
            f"{policy.max_segments_per_operation}"
        )
    if (
        options.asr.enabled
        and options.asr.provider is not None
        and options.asr.provider not in policy.allowed_asr_providers
    ):
        reject(
            f"asr.provider={options.asr.provider!r} 不在宿主允许列表 "
            f"{policy.allowed_asr_providers}"
        )


__all__ = [
    "CONFIG_VERSION",
    "PIPELINE_VERSION",
    "PROCESSING_VERSION",
    "PROFILE_NAMES",
    "AcousticsOptions",
    "AsrOptions",
    "CollageOptions",
    "FlowOptions",
    "FrameSelectionOptions",
    "GlobalChangeOptions",
    "HostPolicy",
    "LocalChangeOptions",
    "NotificationOptions",
    "OcrOptions",
    "OutputOptions",
    "ResolvedConfig",
    "RetentionOptions",
    "SegmentOptions",
    "StreamOptions",
    "VideoConfigError",
    "deep_merge",
    "profile_defaults",
    "profiles",
    "resolve_config",
]
