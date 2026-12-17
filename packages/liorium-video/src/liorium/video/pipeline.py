"""纯视频 pipeline：处理块 / 逻辑片段、差异级联、选帧、拼图、声学与降级。

本模块**不 import** VFS / Agent / Realm / Processor / speech：输入是帧与音频块，
输出是写到调用方给定目录（通常是 SegmentStore staging）的 WebP + 元数据模型。

两条路径共用同一套分析器与输出器：

- 实时单遍：``VideoPipeline.push(frame)`` 增量分析，逻辑边界时 ``finish`` 前的
  ``push`` 返回已完成的 :class:`SegmentArtifact`；静止跨处理块只延长 end 时间，
  不重复拼图/投递。
- 离线两遍：``OfflineVideoPipeline.run()`` 第一遍只看低分辨率分析帧得到逻辑边界
  与候选时间戳，第二遍用 ``load_frame(timestamp_ms)`` 取原图做质量筛选 / OCR /
  拼图，全部完成后一次返回。
"""

from __future__ import annotations

import difflib
import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

from .audio_vad import VadChunker, vad_options
from .config import ResolvedConfig
from .models import (
    VIDEO_METADATA_VERSION,
    AcousticEvent,
    AcousticsSummary,
    AsrSlot,
    DropStats,
    FrameEntry,
    ImageEntry,
    OcrLine,
    OcrTextState,
    ProcessingMeta,
    SegmentMetadata,
    Timeline,
)

log = logging.getLogger("liorium.video.pipeline")

_EPS = 1e-9
_AUTO_CV2 = object()


class PipelineError(RuntimeError):
    """pipeline 基类错误。"""


class PipelineCoreError(PipelineError):
    """核心阶段失败：解码 / 无有效帧 / 拼图失败，终止 watch。"""


class PipelineInputError(PipelineCoreError):
    """输入帧 / 音频块形状或类型非法。"""


class CollageLayoutError(PipelineCoreError):
    """拼图在最小可读格子下也放不下。"""


class OcrEngine(Protocol):
    """OCR 适配器；实现方负责惰性导入自己的重依赖。"""

    def recognize(self, image: np.ndarray) -> str | tuple[str, float]: ...


class FlowUnavailableError(RuntimeError):
    """cv2 不可用或 LK 依赖缺失；可选阶段显式降级，不伪造替代算法。"""


@dataclass(slots=True)
class VideoFrame:
    """一帧 RGB 图像与它的时间轴；不序列化进 metadata。"""

    image: np.ndarray
    timestamp_ms: int
    wall_clock_ms: int | None = None
    pts_ms: int | None = None


@dataclass(slots=True)
class AudioBlock:
    """16 kHz 单声道音频块；``samples`` 只存在于内存 / 临时文件。"""

    samples: np.ndarray
    start_ms: int = 0
    end_ms: int | None = None
    sample_rate: int = 16_000

    def __post_init__(self) -> None:
        samples = np.asarray(self.samples)
        if samples.ndim == 1:
            mono = samples
            channels = 1
        elif samples.ndim == 2:
            channels = samples.shape[1]
            mono = samples.mean(axis=1)
        else:
            raise PipelineInputError(f"AudioBlock.samples 维度非法: {samples.shape}")
        if samples.dtype == np.int16:
            mono = mono.astype(np.float32) / 32768.0
        elif samples.dtype != np.float32:
            mono = mono.astype(np.float32)
        self.samples = np.ascontiguousarray(np.clip(mono, -1.0, 1.0), dtype=np.float32)
        self.channels = channels
        if self.sample_rate <= 0:
            raise PipelineInputError("AudioBlock.sample_rate 必须 > 0")
        if self.end_ms is None:
            self.end_ms = self.start_ms + round(len(self.samples) * 1000 / self.sample_rate)
        if self.end_ms < self.start_ms:
            raise PipelineInputError("AudioBlock.end_ms 不能早于 start_ms")

    channels: int = field(default=1, init=False)

    @property
    def duration_ms(self) -> int:
        return max(0, int(self.end_ms or self.start_ms) - self.start_ms)


def _slice_audio_block(
    block: AudioBlock, start_ms: int, end_ms: int
) -> AudioBlock | None:
    """按样本裁出时间区间；避免相邻 segment 重复计入同一音频。"""

    start = max(int(block.start_ms), int(start_ms))
    end = min(int(block.end_ms or block.start_ms), int(end_ms))
    if end <= start:
        return None
    rate = int(block.sample_rate)
    offset = int(round((start - int(block.start_ms)) * rate / 1000.0))
    length = int(round((end - start) * rate / 1000.0))
    samples = np.asarray(block.samples)[offset : offset + max(1, length)]
    if samples.size == 0:
        return None
    return AudioBlock(samples=samples.copy(), start_ms=start, end_ms=end, sample_rate=rate)


@dataclass(slots=True)
class QualityScore:
    blur: float = 0.0
    exposure: float = 0.0
    text_clarity: float = 0.0
    overall: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "blur": round(self.blur, 4),
            "exposure": round(self.exposure, 4),
            "text_clarity": round(self.text_clarity, 4),
            "overall": round(self.overall, 4),
        }


@dataclass(slots=True)
class MotionEstimate:
    dx: float
    dy: float
    magnitude: float
    coherence: float
    residual: float
    camera_motion: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "dx": round(self.dx, 3),
            "dy": round(self.dy, 3),
            "magnitude": round(self.magnitude, 5),
            "coherence": round(self.coherence, 4),
            "residual": round(self.residual, 5),
            "camera_motion": self.camera_motion,
        }


@dataclass(slots=True)
class AnalysisRecord:
    timestamp_ms: int
    global_change: float | None = None
    scene_change: float | None = None
    scene_area: float | None = None
    local_change: float | None = None
    local_area: float | None = None
    #: 字幕带以外的活动强度与真实像素面积；鼠标等小面积变化由活动层过滤。
    visual_change: float | None = None
    visual_area: float | None = None
    #: 字幕带内的文字/图形变化；只服务 typewriter 代表帧保留，不参与切段与活动。
    subtitle_change: float | None = None
    subtitle_area: float | None = None
    #: 已缓存文字框内的变化；用于触发布局变化后的 OCR，不参与切段。
    text_region_change: float | None = None
    changed_regions: tuple[tuple[int, int], ...] = ()
    motion: MotionEstimate | None = None
    text_change: float | None = None
    text: str | None = None
    text_regions: tuple[OcrLine, ...] = ()
    quality: QualityScore = field(default_factory=QualityScore)
    hard_cut: bool = False

    @property
    def change_score(self) -> float:
        values = [
            self.global_change or 0.0,
            self.local_change or 0.0,
            self.text_change or 0.0,
        ]
        return max(values)


@dataclass(slots=True)
class StageStats:
    """各阶段调用 / 失败计数；测试据此证明“关闭阶段没有计算”。"""

    calls: dict[str, int] = field(default_factory=dict)
    failures: dict[str, int] = field(default_factory=dict)
    disabled: set[str] = field(default_factory=set)
    last_error: dict[str, str] = field(default_factory=dict)
    degraded_reasons: set[str] = field(default_factory=set)

    def called(self, stage: str) -> int:
        return self.calls.get(stage, 0)

    def fail(self, stage: str, exc: BaseException, *, limit: int = 3) -> None:
        self.failures[stage] = self.failures.get(stage, 0) + 1
        self.last_error[stage] = f"{type(exc).__name__}: {exc}"
        self.degraded_reasons.add(f"{stage}_failed")
        if self.failures[stage] >= limit:
            self.disabled.add(stage)
            self.degraded_reasons.add(f"{stage}_disabled")

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": dict(sorted(self.calls.items())),
            "failures": dict(sorted(self.failures.items())),
            "disabled": sorted(self.disabled),
            "last_error": dict(sorted(self.last_error.items())),
            "degraded_reasons": sorted(self.degraded_reasons),
        }


@dataclass(slots=True)
class SegmentArtifact:
    segment_id: str
    metadata: SegmentMetadata
    directory: Path

    @property
    def metadata_path(self) -> Path:
        return self.directory / "metadata.json"

    @property
    def contact_sheet_path(self) -> Path | None:
        if self.metadata.contact_sheet is None:
            return None
        return self.directory / self.metadata.contact_sheet.file


@dataclass(slots=True)
class OfflineResult:
    artifacts: tuple[SegmentArtifact, ...]
    stage_stats: StageStats
    analysis_frames: int
    dropped_frames: int = 0
    audio_gap_ms: int = 0


# ---------------------------------------------------------------------------
# 图像准备 / 差异算法
# ---------------------------------------------------------------------------


def _validate_image(image: np.ndarray) -> np.ndarray:
    array = np.asarray(image)
    if array.dtype != np.uint8:
        if array.dtype.kind in "fiu":
            array = np.clip(array, 0, 255).astype(np.uint8)
        else:
            raise PipelineInputError(f"帧 dtype 非法: {array.dtype}")
    if array.ndim == 2:
        array = np.repeat(array[:, :, None], 3, axis=2)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise PipelineInputError(f"帧形状非法: {array.shape}")
    if array.shape[2] == 4:
        array = array[:, :, :3]
    if array.shape[0] < 8 or array.shape[1] < 8:
        raise PipelineInputError(f"帧尺寸过小: {array.shape}")
    return np.ascontiguousarray(array)


def _gray(rgb: np.ndarray) -> np.ndarray:
    return (
        0.299 * rgb[:, :, 0].astype(np.float32)
        + 0.587 * rgb[:, :, 1].astype(np.float32)
        + 0.114 * rgb[:, :, 2].astype(np.float32)
    )


def _resize_gray(gray: np.ndarray, width: int, height: int) -> np.ndarray:
    image = PILImage.fromarray(np.clip(gray, 0, 255).astype(np.uint8))
    return np.asarray(image.resize((width, height), PILImage.Resampling.BILINEAR), dtype=np.float32)


def _resize_rgb(rgb: np.ndarray, width: int, height: int) -> np.ndarray:
    image = PILImage.fromarray(rgb)
    return np.asarray(image.resize((width, height), PILImage.Resampling.BILINEAR), dtype=np.float32)


@lru_cache(maxsize=4)
def _dct_matrix(size: int) -> np.ndarray:
    n = np.arange(size)
    k = n[:, None]
    matrix = np.cos(np.pi * (2 * n[None, :] + 1) * k / (2 * size))
    matrix[0, :] *= 1 / math.sqrt(2)
    return matrix * math.sqrt(2 / size)


def _phash(gray32: np.ndarray) -> np.ndarray:
    dct = _dct_matrix(32) @ gray32 @ _dct_matrix(32).T
    low = dct[:8, :8].ravel()
    threshold = np.median(low[1:])
    return low > threshold


def _hamming(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.count_nonzero(a != b)) / float(a.size)


def _hsv_hist(rgb_small: np.ndarray) -> np.ndarray:
    array = np.clip(rgb_small, 0, 255).astype(np.float32) / 255.0
    r, g, b = array[:, :, 0], array[:, :, 1], array[:, :, 2]
    maxc = array.max(axis=2)
    minc = array.min(axis=2)
    delta = maxc - minc
    saturation = np.divide(delta, maxc, out=np.zeros_like(delta), where=maxc > _EPS)
    hue = np.zeros_like(maxc)
    mask = delta > _EPS
    red = mask & (maxc == r)
    green = mask & (maxc == g)
    blue = mask & (maxc == b)
    hue[red] = ((g[red] - b[red]) / delta[red]) % 6
    hue[green] = (b[green] - r[green]) / delta[green] + 2
    hue[blue] = (r[blue] - g[blue]) / delta[blue] + 4
    h_bin = np.clip((hue / 6.0 * 12).astype(np.int32), 0, 11)
    s_bin = np.clip((saturation * 4).astype(np.int32), 0, 3)
    v_bin = np.clip((maxc * 4).astype(np.int32), 0, 3)
    flat = (h_bin * 16 + s_bin * 4 + v_bin).ravel()
    hist = np.bincount(flat, minlength=12 * 4 * 4).astype(np.float32)
    total = hist.sum()
    return hist / total if total else hist


def _hist_distance(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.clip(0.5 * np.abs(a - b).sum(), 0.0, 1.0))


def _laplacian_variance(gray: np.ndarray) -> float:
    g = gray.astype(np.float32)
    lap = (
        -4.0 * g
        + np.roll(g, 1, axis=0)
        + np.roll(g, -1, axis=0)
        + np.roll(g, 1, axis=1)
        + np.roll(g, -1, axis=1)
    )
    return float(lap[1:-1, 1:-1].var()) if g.shape[0] > 2 and g.shape[1] > 2 else 0.0


def _quality_from_gray(gray: np.ndarray, weights: tuple[float, float, float]) -> QualityScore:
    blur = float(np.clip(_laplacian_variance(gray) / 350.0, 0.0, 1.0))
    centered = float(gray.mean()) / 255.0
    exposure = float(np.clip(1.0 - abs(centered - 0.5) * 2.0, 0.0, 1.0))
    clipped = float(np.mean((gray < 4) | (gray > 251)))
    exposure = float(np.clip(exposure * (1.0 - min(1.0, clipped * 2.0)), 0.0, 1.0))
    gx = np.abs(np.diff(gray, axis=1)).mean() if gray.shape[1] > 1 else 0.0
    gy = np.abs(np.diff(gray, axis=0)).mean() if gray.shape[0] > 1 else 0.0
    text_clarity = float(np.clip((gx + gy) / 80.0, 0.0, 1.0))
    norm = sum(weights) or 1.0
    overall = (
        blur * weights[0] + exposure * weights[1] + text_clarity * weights[2]
    ) / norm
    return QualityScore(
        blur=blur, exposure=exposure, text_clarity=text_clarity, overall=float(overall)
    )


@dataclass(slots=True)
class _Prepared:
    gray64: np.ndarray
    gray32: np.ndarray
    gray_flow: np.ndarray
    quality_gray: np.ndarray
    hist: np.ndarray
    phash: np.ndarray
    quality: QualityScore


def _prepare(image: np.ndarray, weights: tuple[float, float, float]) -> _Prepared:
    rgb = _validate_image(image)
    gray = _gray(rgb)
    gray64 = _resize_gray(gray, 64, 36)
    gray32 = _resize_gray(gray, 32, 32)
    gray_flow = _resize_gray(gray, 320, 180)
    quality_gray = _resize_gray(gray, 160, 90)
    rgb_small = _resize_rgb(rgb, 32, 18)
    return _Prepared(
        gray64=gray64,
        gray32=gray32,
        gray_flow=gray_flow,
        quality_gray=quality_gray,
        hist=_hsv_hist(rgb_small),
        phash=_phash(gray32),
        quality=_quality_from_gray(quality_gray, weights),
    )


def _ssim_cell(
    a: np.ndarray, b: np.ndarray, c1: float = (0.01 * 255) ** 2, c2: float = (0.03 * 255) ** 2
) -> float:
    a = a.astype(np.float64)
    b = b.astype(np.float64)
    mu_a = a.mean()
    mu_b = b.mean()
    var_a = a.var()
    var_b = b.var()
    cov = ((a - mu_a) * (b - mu_b)).mean()
    numerator = (2 * mu_a * mu_b + c1) * (2 * cov + c2)
    denominator = (mu_a**2 + mu_b**2 + c1) * (var_a + var_b + c2)
    return float(numerator / max(denominator, _EPS))


def _grid_changes(
    previous: np.ndarray, current: np.ndarray, cols: int, rows: int, abs_threshold: float
) -> tuple[float, float, tuple[tuple[int, int], ...]]:
    h, w = current.shape
    changed = np.zeros((rows, cols), dtype=np.float32)
    for row in range(rows):
        y0, y1 = row * h // rows, (row + 1) * h // rows
        for col in range(cols):
            x0, x1 = col * w // cols, (col + 1) * w // cols
            a = previous[y0:y1, x0:x1]
            b = current[y0:y1, x0:x1]
            if a.size == 0:
                continue
            ssim = _ssim_cell(a, b)
            pixel = float(np.mean(np.abs(a - b)) / 255.0)
            changed[row, col] = float(np.clip(max(1.0 - ssim, pixel), 0.0, 1.0))
    regions = tuple(
        (int(row), int(col))
        for row in range(rows)
        for col in range(cols)
        if changed[row, col] >= abs_threshold
    )
    area = float(np.mean(changed >= abs_threshold)) if changed.size else 0.0
    return float(changed.max()) if changed.size else 0.0, area, regions


def _pixel_change_area(
    previous: np.ndarray,
    current: np.ndarray,
    cols: int,
    rows: int,
    threshold: float,
    *,
    max_row: int | None = None,
) -> tuple[float, int]:
    """按原始像素差统计变化网格；不受 SSIM 对纯色切换的抑制。"""

    h, w = current.shape
    count = 0
    last_row = rows if max_row is None else max(1, min(rows, int(max_row)))
    for row in range(last_row):
        y0, y1 = row * h // rows, (row + 1) * h // rows
        for col in range(cols):
            x0, x1 = col * w // cols, (col + 1) * w // cols
            a = previous[y0:y1, x0:x1]
            b = current[y0:y1, x0:x1]
            if a.size == 0:
                continue
            pixel = float(np.mean(np.abs(a.astype(np.float32) - b.astype(np.float32))) / 255.0)
            if pixel >= threshold:
                count += 1
    cells = max(1, last_row * cols)
    return count / cells, count


class SparseOpticalFlow:
    """Shi-Tomasi + Lucas-Kanade 稀疏光流（惰性 OpenCV，绝不降级冒充）。

    ``cv2_module`` 是测试注入点：默认 ``_AUTO_CV2`` 时在第一次真正需要估计时
    import cv2；显式传 ``None`` 表示环境不可用。
    """

    def __init__(self, options: Any, *, cv2_module: Any = _AUTO_CV2) -> None:
        self.options = options
        self._cv2_module = cv2_module
        self._attempted = cv2_module is not _AUTO_CV2
        self.reason: str | None = None

    def _module(self) -> Any:
        if not self._attempted:
            self._attempted = True
            try:
                import cv2  # type: ignore[import-not-found]
            except Exception as exc:  # noqa: BLE001 - 可选依赖缺失/损坏
                self._cv2_module = None
                self.reason = f"cv2 不可用: {type(exc).__name__}: {exc}"
            else:
                self._cv2_module = cv2
        if self._cv2_module is None and self.reason is None:
            self.reason = "cv2 未安装（需要 liorium-video[cv]）"
        return self._cv2_module

    def estimate(self, previous: np.ndarray, current: np.ndarray) -> MotionEstimate:
        cv = self._module()
        if cv is None:
            raise FlowUnavailableError(self.reason or "cv2 不可用")
        opts = self.options
        prev = np.ascontiguousarray(np.clip(previous, 0, 255).astype(np.uint8))
        curr = np.ascontiguousarray(np.clip(current, 0, 255).astype(np.uint8))
        points = cv.goodFeaturesToTrack(
            prev,
            maxCorners=int(opts.max_corners),
            qualityLevel=float(opts.quality_level),
            minDistance=float(opts.min_distance),
            blockSize=int(opts.block_size),
        )
        if points is None or len(points) == 0:
            return MotionEstimate(0.0, 0.0, 0.0, 0.0, 1.0, False)
        p0 = np.asarray(points, dtype=np.float32).reshape(-1, 1, 2)
        criteria = (
            getattr(cv, "TERM_CRITERIA_EPS", 1) | getattr(cv, "TERM_CRITERIA_COUNT", 2),
            30,
            0.01,
        )
        p1, status, _err = cv.calcOpticalFlowPyrLK(
            prev,
            curr,
            p0,
            None,
            winSize=(int(opts.win_size), int(opts.win_size)),
            maxLevel=int(opts.max_level),
            criteria=criteria,
        )
        if p1 is None or status is None:
            return MotionEstimate(0.0, 0.0, 0.0, 0.0, 1.0, False)
        p1 = np.asarray(p1, dtype=np.float32).reshape(-1, 1, 2)
        back, back_status, _back_err = cv.calcOpticalFlowPyrLK(
            curr,
            prev,
            p1,
            None,
            winSize=(int(opts.win_size), int(opts.win_size)),
            maxLevel=int(opts.max_level),
            criteria=criteria,
        )
        if back is None or back_status is None:
            return MotionEstimate(0.0, 0.0, 0.0, 0.0, 1.0, False)

        flat0 = p0.reshape(-1, 2)
        flat1 = p1.reshape(-1, 2)
        flat_back = np.asarray(back, dtype=np.float32).reshape(-1, 2)
        valid = (
            np.asarray(status).reshape(-1).astype(bool)
            & np.asarray(back_status).reshape(-1).astype(bool)
        )
        finite = np.isfinite(flat1).all(axis=1) & np.isfinite(flat_back).all(axis=1)
        valid &= finite
        shifts = flat1 - flat0
        shift_magnitude = np.linalg.norm(shifts, axis=1)
        fb_error = np.linalg.norm(flat_back - flat0, axis=1)
        valid &= shift_magnitude <= float(opts.max_shift_px)
        valid &= fb_error <= float(opts.fb_max_error_px)
        count = int(valid.sum())
        if count < max(3, int(opts.min_inliers)):
            return MotionEstimate(0.0, 0.0, 0.0, count / max(1, len(flat0)), 1.0, False)

        dx, dy = (float(item) for item in np.median(shifts[valid], axis=0))
        height, width = curr.shape[:2]
        diagonal = max(1.0, math.hypot(width, height))
        magnitude = math.hypot(dx, dy) / diagonal
        coherence = count / max(1, len(flat0))
        residual = float(np.median(fb_error[valid]) / diagonal)
        camera = (
            magnitude >= opts.min_motion
            and coherence >= opts.min_coherence
            and residual <= opts.max_residual
        )
        return MotionEstimate(dx, dy, magnitude, coherence, residual, camera)


class FrameAnalyzer:
    """有状态的逐帧分析器：阈值历史、滞回、OCR 与可选阶段失败降级。"""

    def __init__(
        self,
        config: ResolvedConfig,
        *,
        ocr: OcrEngine | None = None,
        stats: StageStats | None = None,
        cv2_module: Any = _AUTO_CV2,
    ) -> None:
        self.config = config
        self.options = config.options
        self.stats = stats or StageStats()
        self.ocr = ocr
        self._default_ocr: TesseractOcr | None = None
        self.flow_engine = SparseOpticalFlow(
            config.options.flow, cv2_module=cv2_module
        )
        self._prev: _Prepared | None = None
        self._global_history: list[float] = []
        self._scene_history: list[float] = []
        self._local_history: list[float] = []
        self._latched = False
        self._last_text: str | None = None
        self._text_boxes: list[tuple[float, float, float, float]] = []
        self._text_mask_boxes: list[tuple[float, float, float, float]] = []
        self._text_lines: list[OcrLine] = []
        self._last_ocr_ms: int | None = None
        self._last_probe_ms: int | None = None
        self._last_content_ms: int | None = None
        self._pending_text_ms: int | None = None
        self._content_failures = 0
        self._layout_full = False
        self._band_layout = False
        self._last_text_change_ms = None
        self._recheck_ms = None
        self._recheck_count = 0
        self._segment_ocr_calls = 0
        self._probe_not_before_ms = None
        self._seen_segment = False
        self.flow_enabled = config.options.flow.enabled
        self.ocr_enabled = config.options.ocr.enabled
        self._weights = (
            config.options.frames.blur_weight,
            config.options.frames.exposure_weight,
            config.options.frames.text_weight,
        )

    # -- 生命周期 -------------------------------------------------------

    def begin_segment(self, frame: VideoFrame) -> AnalysisRecord:
        prepared = _prepare(frame.image, self._weights)
        self._prev = prepared
        self._global_history.clear()
        self._scene_history.clear()
        self._local_history.clear()
        self._latched = False
        self._last_text = None
        self._text_boxes = []
        self._text_mask_boxes = []
        self._text_lines = []
        self._last_ocr_ms = None
        self._last_probe_ms = None
        self._last_content_ms = None
        self._pending_text_ms = None
        self._last_text_change_ms = None
        self._content_failures = 0
        self._segment_ocr_calls = 0
        if self._seen_segment:
            self._probe_not_before_ms = (
                frame.timestamp_ms + self.options.ocr.layout_after_cut_ms
            )
        else:
            self._seen_segment = True
            self._probe_not_before_ms = None
        return AnalysisRecord(timestamp_ms=frame.timestamp_ms, quality=prepared.quality)

    def reset(self) -> None:
        self._prev = None
        self._global_history.clear()
        self._scene_history.clear()
        self._local_history.clear()
        self._latched = False
        self._last_text = None
        self._text_boxes = []
        self._text_mask_boxes = []
        self._text_lines = []
        self._last_ocr_ms = None
        self._last_probe_ms = None
        self._last_content_ms = None
        self._pending_text_ms = None
        self._content_failures = 0
        self._layout_full = False
        self._band_layout = False
        self._last_text_change_ms = None
        self._recheck_ms = None
        self._recheck_count = 0
        self._segment_ocr_calls = 0
        self._probe_not_before_ms = None
        self._seen_segment = False

    def _adaptive_threshold(
        self,
        *,
        absolute: float,
        history: Sequence[float],
        adaptive: bool,
        window: int,
        mad_k: float,
    ) -> float:
        if not adaptive or len(history) < min(window, 8):
            return absolute
        recent = np.asarray(history[-window:], dtype=np.float64)
        median = float(np.median(recent))
        mad = float(np.median(np.abs(recent - median))) * 1.4826
        return float(max(absolute, median + mad_k * mad))

    # -- 主入口 ---------------------------------------------------------

    def analyze(self, frame: VideoFrame) -> AnalysisRecord:
        current = _prepare(frame.image, self._weights)
        record = AnalysisRecord(timestamp_ms=frame.timestamp_ms, quality=current.quality)
        previous = self._prev
        if previous is None:
            self._prev = current
            return record

        g_opts = self.options.global_change
        l_opts = self.options.local_change
        mask_boxes = self._text_mask_boxes or self._text_boxes
        previous_visual_gray = _mask_text_boxes(previous.gray64, mask_boxes)
        current_visual_gray = _mask_text_boxes(current.gray64, mask_boxes)
        global_change: float | None = None
        scene_change: float | None = None
        if g_opts.enabled:
            pixel = float(
                np.mean(np.abs(previous_visual_gray - current_visual_gray)) / 255.0
            )
            phash = _hamming(previous.phash, current.phash)
            hist = _hist_distance(previous.hist, current.hist)
            # pHash 对单像素/小面积改动过于敏感，只作为加权信号而不是 max；
            # 硬切与镜头运动仍由像素差 + 直方图共同抬高。
            global_change = float(
                np.clip(0.55 * pixel + 0.25 * hist + 0.20 * phash, 0.0, 1.0)
            )
            # 硬切专用：去掉 pHash，避免字幕换行把分数抬过阈值。
            scene_change = float(np.clip(0.65 * pixel + 0.35 * hist, 0.0, 1.0))
            record.global_change = global_change
            record.scene_change = scene_change

        local_change: float | None = None
        local_area: float | None = None
        if l_opts.enabled:
            l_high = self._adaptive_threshold(
                absolute=l_opts.absolute_threshold,
                history=self._local_history,
                adaptive=l_opts.adaptive,
                window=l_opts.median_window,
                mad_k=l_opts.mad_k,
            )
            local_change, local_area, regions = _grid_changes(
                previous_visual_gray,
                current_visual_gray,
                l_opts.grid_cols,
                l_opts.grid_rows,
                l_high,
            )
            record.local_change = local_change
            record.local_area = local_area
            record.changed_regions = regions

        # 活动判定与全局/局部信号分开：先排除已识别的文字行，再同时要求变化强度
        # 和真实像素面积。网格面积会把一个小鼠标放大成整格，不能用于这里。
        height = current.gray64.shape[0]
        keep = max(1, int(round(height * (1.0 - self.options.frames.subtitle_band))))
        previous_visual = previous_visual_gray[:keep]
        current_visual = current_visual_gray[:keep]
        visual_change, _visual_grid_area, _visual_regions = _grid_changes(
            previous_visual,
            current_visual,
            l_opts.grid_cols,
            l_opts.grid_rows,
            l_high if l_opts.enabled else l_opts.absolute_threshold,
        )
        visual_delta = np.abs(
            previous_visual.astype(np.float32) - current_visual.astype(np.float32)
        ) / 255.0
        pixel_threshold = max(0.04, min(0.08, l_opts.absolute_threshold * 0.5))
        record.visual_change = visual_change
        record.visual_area = float(np.mean(visual_delta >= pixel_threshold))

        # 字幕带独立指标：OCR 不可用时也要能识别文字逐步变化。它不进入
        # visual_* / _record_visual_activity，因此不影响切段与 media_kind。
        if keep < height:
            previous_subtitle = previous.gray64[keep:]
            current_subtitle = current.gray64[keep:]
            subtitle_change, _subtitle_grid_area, _subtitle_regions = _grid_changes(
                previous_subtitle,
                current_subtitle,
                l_opts.grid_cols,
                l_opts.grid_rows,
                l_high if l_opts.enabled else l_opts.absolute_threshold,
            )
            subtitle_delta = np.abs(
                previous_subtitle.astype(np.float32)
                - current_subtitle.astype(np.float32)
            ) / 255.0
            record.subtitle_change = subtitle_change
            record.subtitle_area = float(np.mean(subtitle_delta >= pixel_threshold))
        else:
            record.subtitle_change = 0.0
            record.subtitle_area = 0.0

        record.text_region_change = _text_box_change(
            previous.gray64, current.gray64, self._text_boxes, pixel_threshold
        )

        scene_area, scene_regions = _pixel_change_area(
            previous_visual_gray,
            current_visual_gray,
            int(l_opts.grid_cols),
            int(l_opts.grid_rows),
            0.08,
        )
        record.scene_area = scene_area
        scene_top_area, _ = _pixel_change_area(
            previous_visual_gray,
            current_visual_gray,
            int(l_opts.grid_cols),
            int(l_opts.grid_rows),
            0.08,
            max_row=max(1, int(l_opts.grid_rows) * 3 // 5),
        )

        g_high = self._adaptive_threshold(
            absolute=g_opts.absolute_threshold,
            history=self._scene_history,
            adaptive=g_opts.adaptive,
            window=g_opts.median_window,
            mad_k=g_opts.mad_k,
        )
        g_low = max(0.0, g_high * g_opts.hysteresis)

        # 镜头运动同样会推高全局差异；只在变化超过低阈值时跑流估计，
        # 由一致运动 + 低残差来否决“硬切”，所以不能把高差异直接当确定硬切。
        uncertain = global_change is not None and global_change >= max(
            g_low, g_opts.absolute_threshold * 0.5
        )
        if self.flow_enabled and uncertain and "flow" not in self.stats.disabled:
            self.stats.calls["flow"] = self.stats.called("flow") + 1
            try:
                record.motion = self.flow_engine.estimate(
                    previous.gray_flow, current.gray_flow
                )
            except FlowUnavailableError as exc:
                # 可选依赖缺失不是“没有运动”，更不能拿别的算法顶替 LK。
                self.flow_enabled = False
                self.stats.disabled.add("flow")
                self.stats.degraded_reasons.add("flow_unavailable")
                self.stats.last_error["flow"] = str(exc)
            except Exception as exc:  # noqa: BLE001 - 可选阶段失败降级
                self.stats.fail("flow", exc)
                if "flow" in self.stats.disabled:
                    self.flow_enabled = False

        text_signal = max(
            record.subtitle_change or 0.0,
            record.text_region_change or 0.0,
        )
        now_ms = frame.timestamp_ms
        # 版面探测只按间隔执行；不能因为上一轮没找到文字就每帧重试。
        probe_ready = (
            self._probe_not_before_ms is None or now_ms >= self._probe_not_before_ms
        )
        min_change = self.options.ocr.min_change
        subtitle_signal = record.subtitle_change or 0.0
        region_signal = record.text_region_change or 0.0
        # 字幕带发生变化但不在当前文字框内，说明文字换了位置/行，需要重探版面。
        layout_shift = (
            probe_ready
            and self._last_probe_ms is not None
            and now_ms - self._last_probe_ms >= 500
            and subtitle_signal >= min_change
            and region_signal < min_change
        )
        layout_due = probe_ready and (
            self._last_probe_ms is None
            or layout_shift
            or (
                not self._text_boxes
                and now_ms - self._last_probe_ms >= self.options.ocr.layout_refresh_ms
            )
        )
        # 打字机逐帧变化只记 pending；等文字停稳或超过最长等待再识别。
        if self._text_boxes and text_signal >= min_change:
            if self._pending_text_ms is None:
                self._pending_text_ms = now_ms
            self._last_text_change_ms = now_ms
            self._recheck_ms = None
            self._recheck_count = 0
        settled = (
            self._last_text_change_ms is not None
            and now_ms - self._last_text_change_ms
            >= self.options.ocr.content_settle_ms
        )
        content_due = self._pending_text_ms is not None and (
            (text_signal < min_change and settled)
            or now_ms - self._pending_text_ms
            >= self.options.ocr.content_max_wait_ms
        )
        if (
            content_due
            and self._last_content_ms is not None
            and now_ms - self._last_content_ms < self.options.ocr.content_interval_ms
        ):
            content_due = False
        if (
            self.ocr_enabled
            and "ocr" not in self.stats.disabled
            and self._segment_ocr_calls < self.options.ocr.max_per_segment
        ):
            recheck_due = (
                self._recheck_ms is not None
                and now_ms >= self._recheck_ms
                and self._pending_text_ms is None
                and bool(self._text_boxes)
            )
            if layout_due:
                self._probe_layout(frame.image, record)
            elif content_due or recheck_due:
                self._recognize_content(frame.image, record)

        broad_change = (
            scene_area >= g_opts.min_cut_area
            and scene_top_area >= g_opts.min_cut_top_area
            and scene_regions >= g_opts.min_cut_regions
        )
        hard_cut = False
        if scene_change is not None and g_opts.enabled:
            if not self._latched and scene_change >= g_high and broad_change:
                camera = bool(record.motion and record.motion.camera_motion)
                hard_cut = not camera
            if self._latched and scene_change < g_low:
                self._latched = False
            if hard_cut:
                self._latched = True
        record.hard_cut = hard_cut

        if global_change is not None:
            self._global_history.append(global_change)
        if scene_change is not None:
            self._scene_history.append(scene_change)
        if local_change is not None:
            self._local_history.append(local_change)
        self._prev = current
        return record

    def _ocr_engine(self) -> OcrEngine:
        if self.ocr is not None:
            return self.ocr
        if self._default_ocr is None:
            self._default_ocr = TesseractOcr(
                self.options.ocr.languages, self.options.ocr.psm
            )
        return self._default_ocr

    def _probe_layout(self, image: np.ndarray, record: AnalysisRecord) -> None:
        self._last_probe_ms = record.timestamp_ms
        self._run_ocr(image, record)
        if self._text_lines:
            # 版面探测只负责定位；随后再用内容识别确认完整文字。
            self._pending_text_ms = record.timestamp_ms
            self._last_text_change_ms = record.timestamp_ms

    def _run_ocr(self, image: np.ndarray, record: AnalysisRecord) -> None:
        """低频版面探测：确定文字区域，不做逐帧内容识别。"""
        engine = self._ocr_engine()
        height, width = image.shape[:2]
        layout = "full" if self._layout_full else self.options.ocr.layout
        if not callable(getattr(engine, "recognize_regions", None)):
            # 无版面能力的适配器无法安全裁剪；整帧识别，仅用保守字幕带做遮罩。
            layout = "full"
        probe_scale = float(self.options.ocr.layout_scale)
        if width < 480 or height < 270:
            # 小画面缩半后文字不可读；版面探测保持原图。
            probe_scale = 1.0
        full_image = image
        if probe_scale < 1.0:
            full_image = np.asarray(
                PILImage.fromarray(_validate_image(image)).resize(
                    (
                        max(8, int(round(width * probe_scale))),
                        max(8, int(round(height * probe_scale))),
                    ),
                    PILImage.Resampling.BILINEAR,
                )
            )
        full_region = (full_image, 0, height, height, probe_scale)
        if layout == "full" or (
            layout == "auto"
            and any(
                (box[1] + box[3] / 2.0) < 0.6 for box in self._text_boxes
            )
        ):
            regions = [full_region]
        else:
            band = max(1, int(round(height * self.options.frames.subtitle_band)))
            regions = [(image[height - band :], height - band, band, height, 1.0)]
            if layout == "auto":
                regions.append(full_region)
        lines: list[OcrLine] = []
        used_full = False
        for region, offset_y, region_height, full_height, region_scale in regions:
            try:
                lines = self._recognize_lines(
                    engine,
                    region,
                    offset_y=offset_y,
                    scale=region_scale,
                    width=width,
                    height=height,
                    min_confidence=self.options.ocr.layout_min_confidence,
                )
            except Exception as exc:  # noqa: BLE001 - OCR 是可选阶段
                self.stats.fail("ocr", exc)
                return
            if not lines and offset_y > 0 and region_height < full_height:
                lines = self._recognize_bright_crop(
                    engine,
                    region,
                    offset_y=offset_y,
                    width=width,
                    height=height,
                    min_confidence=self.options.ocr.layout_min_confidence,
                )
            if lines:
                used_full = region_height >= full_height
                break
        self._last_ocr_ms = record.timestamp_ms
        if not lines:
            # 底部带没找到文字时，auto 已回退整帧；bottom_band 显式失败不猜。
            self._text_boxes = []
            self._text_lines = []
            record.text_regions = ()
            return
        self._apply_ocr_result(record, lines, width, height)
        self._band_layout = not used_full and self.options.ocr.layout != "full"
        if used_full or any(
            (box[1] + box[3] / 2.0) < 0.6 for box in self._text_boxes
        ):
            # 中置文字固定走整帧版面；后续内容识别只裁剪文字行。
            self._layout_full = True

    def _recognize_content(self, image: np.ndarray, record: AnalysisRecord) -> None:
        """文字稳定后只识别缓存文字行的裁剪区域，避免每帧整帧 OCR。"""
        self._last_content_ms = record.timestamp_ms
        self._pending_text_ms = None
        engine = self._ocr_engine()
        if not callable(getattr(engine, "recognize_regions", None)):
            # 没有区域识别能力时无法把裁剪坐标映射回整帧，回退整帧布局探测。
            self._run_ocr(image, record)
            return
        height, width = image.shape[:2]
        if self._band_layout:
            # 底部字幕带整带识别：字幕行位置/字宽变化都能完整覆盖，
            # 避免按上一轮行框裁剪截断新字符或漏掉换行。
            band = max(1, int(round(height * self.options.frames.subtitle_band)))
            top = height - band
            crop = _validate_image(image[top:])
            scale = float(self.options.ocr.crop_scale)
            if scale > 1.0:
                crop = np.asarray(
                    PILImage.fromarray(crop).resize(
                        (
                            max(8, int(round(width * scale))),
                            max(8, int(round(crop.shape[0] * scale))),
                        ),
                        PILImage.Resampling.BILINEAR,
                    )
                )
            try:
                lines = self._recognize_lines(
                    engine,
                    crop,
                    offset_y=top,
                    scale=scale,
                    width=width,
                    height=height,
                )
            except Exception as exc:  # noqa: BLE001 - OCR 是可选阶段
                self.stats.fail("ocr", exc)
                return
            if not lines:
                # 短句/小字在宽幅字幕带里容易被漏检：按亮色中性文字像素
                # 收窄裁剪并二值化后再识别一次。
                fallback = self._recognize_bright_crop(
                    engine,
                    image[top:],
                    offset_y=top,
                    width=width,
                    height=height,
                )
                lines = fallback
            if not lines:
                self._content_failed(record)
                return
            self._apply_ocr_result(record, lines, width, height)
            self._schedule_recheck(record)
            return
        crop_boxes = self._text_crop_boxes(width, height)
        if not crop_boxes:
            self._content_failed(record)
            return
        scale = float(self.options.ocr.crop_scale)
        lines: list[OcrLine] = []
        for left, top, right, bottom in crop_boxes:
            crop = image[top:bottom, left:right]
            try:
                crop = _validate_image(crop)
                if scale > 1.0:
                    crop = np.asarray(
                        PILImage.fromarray(crop).resize(
                            (
                                max(8, int(round(crop.shape[1] * scale))),
                                max(8, int(round(crop.shape[0] * scale))),
                            ),
                            PILImage.Resampling.BILINEAR,
                        )
                    )
                lines.extend(
                    self._recognize_lines(
                        engine,
                        crop,
                        offset_x=left,
                        offset_y=top,
                        scale=scale,
                        width=width,
                        height=height,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - OCR 是可选阶段
                self.stats.fail("ocr", exc)
                return
        if not lines:
            self._content_failed(record)
            return
        self._apply_ocr_result(record, lines, width, height)
        self._schedule_recheck(record)
        if any((box[1] + box[3] / 2.0) < 0.6 for box in self._text_boxes):
            self._layout_full = True

    def _schedule_recheck(self, record: AnalysisRecord) -> None:
        text = record.text or ""
        cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
        short = 0 < cjk <= 8
        if short and self._recheck_count < 1 and self._text_boxes:
            self._recheck_count += 1
            self._recheck_ms = record.timestamp_ms + max(
                300, self.options.ocr.content_interval_ms
            )
        else:
            self._recheck_ms = None if not short else self._recheck_ms

    def _recognize_bright_crop(
        self,
        engine: OcrEngine,
        band: np.ndarray,
        *,
        offset_y: int,
        width: int,
        height: int,
        min_confidence: float | None = None,
    ) -> list[OcrLine]:
        high = band.max(axis=2)
        low = band.min(axis=2)
        mask = (low > 140) & ((high - low) < 60)
        count = int(np.count_nonzero(mask))
        if count < 40 or count > band.shape[0] * band.shape[1] * 0.25:
            return []
        ys, xs = np.where(mask)
        pad = 20
        left = max(0, int(xs.min()) - pad)
        right = min(band.shape[1], int(xs.max()) + pad)
        top = max(0, int(ys.min()) - pad)
        bottom = min(band.shape[0], int(ys.max()) + pad)
        if right - left < 16 or bottom - top < 12:
            return []
        crop = band[top:bottom, left:right]
        gray = crop.mean(axis=2)
        binary = np.where(gray > 110, 0, 255).astype(np.uint8)
        rgb = np.stack([binary] * 3, axis=-1)
        scale = 2.0
        resized = np.asarray(
            PILImage.fromarray(rgb).resize(
                (
                    max(8, int(round(rgb.shape[1] * scale))),
                    max(8, int(round(rgb.shape[0] * scale))),
                ),
                PILImage.Resampling.BILINEAR,
            )
        )
        try:
            return self._recognize_lines(
                engine,
                resized,
                offset_x=left,
                offset_y=offset_y + top,
                scale=scale,
                width=width,
                height=height,
                min_confidence=min_confidence,
            )
        except Exception as exc:  # noqa: BLE001 - OCR 是可选阶段
            self.stats.fail("ocr", exc)
            return []

    def _content_failed(self, record: AnalysisRecord) -> None:
        self._content_failures += 1
        self._pending_text_ms = record.timestamp_ms
        if self._content_failures >= 2:
            self._text_boxes = []
            self._text_lines = []
            self._last_probe_ms = None
            self._pending_text_ms = None

    def flush_pending_ocr(
        self, frame: VideoFrame, record: AnalysisRecord
    ) -> None:
        """段结束时补齐最后一轮文字变化，避免漏掉完整句尾。"""
        if (
            self.ocr_enabled
            and "ocr" not in self.stats.disabled
            and self._pending_text_ms is not None
            and self._text_boxes
            and self._segment_ocr_calls < self.options.ocr.max_per_segment
        ):
            self._recognize_content(frame.image, record)

    def _text_crop_boxes(
        self, width: int, height: int
    ) -> list[tuple[int, int, int, int]]:
        pad = self.options.ocr.crop_padding
        boxes: list[tuple[int, int, int, int]] = []
        min_confidence = self.options.ocr.crop_min_confidence
        for line in self._text_lines:
            if line.confidence is not None and line.confidence < min_confidence:
                continue
            box = (
                line.bbox[0] / max(1, width),
                line.bbox[1] / max(1, height),
                line.bbox[2] / max(1, width),
                line.bbox[3] / max(1, height),
            )
            if box[2] <= 0 or box[3] <= 0:
                continue
            # 横向留出打字机增长余量，避免紧贴当前字宽截断后续字符。
            margin = max(pad, int(round(width * 0.3)))
            left = max(0, int(round(box[0] * width)) - margin)
            top = max(0, int(round(box[1] * height)) - pad)
            right = min(
                width,
                int(round((box[0] + box[2]) * width)) + margin,
            )
            bottom = min(
                height,
                int(round((box[1] + box[3]) * height)) + pad,
            )
            if bottom - top >= 8:
                boxes.append((left, top, right, bottom))
        boxes.sort(key=lambda item: (item[1], item[0]))
        merged: list[tuple[int, int, int, int]] = []
        for left, top, right, bottom in boxes:
            if merged:
                last = merged[-1]
                overlap = min(last[2], right) - max(last[0], left)
                min_width = min(last[2] - last[0], right - left)
                merged_height = max(last[3], bottom) - min(last[1], top)
                if (
                    top <= last[3] + pad
                    and overlap > max(8, min_width // 3)
                    and merged_height <= max(2 * pad, int(height * 0.28))
                ):
                    # 同一文字块被 OCR 拆成多行时合并成一次裁剪，减少调用。
                    merged[-1] = (
                        min(last[0], left),
                        min(last[1], top),
                        max(last[2], right),
                        max(last[3], bottom),
                    )
                    continue
            merged.append((left, top, right, bottom))
        return merged[: self.options.ocr.max_regions]

    def _apply_ocr_result(
        self,
        record: AnalysisRecord,
        lines: Sequence[OcrLine],
        width: int,
        height: int,
    ) -> None:
        record.text_regions = tuple(lines)
        self._text_lines = list(lines)
        self._content_failures = 0
        text = " ".join(line.text for line in lines if line.text).strip()
        record.text = text or None
        if self._last_text is not None and text:
            ratio = difflib.SequenceMatcher(None, self._last_text, text).ratio()
            record.text_change = float(np.clip(1.0 - ratio, 0.0, 1.0))
        if text:
            self._last_text = text
        max_width, max_height = max(1, width), max(1, height)
        self._text_boxes = []
        self._text_mask_boxes = []
        pad_y = self.options.ocr.crop_padding / max_height
        for line in lines[: self.options.ocr.max_regions]:
            if line.bbox[2] <= 0 or line.bbox[3] <= 0:
                continue
            top = line.bbox[1] / max_height
            height_norm = line.bbox[3] / max_height
            # 监控框横向留 30% 余量：打字机继续变长时仍能触发；
            # 遮罩框保持紧贴已识别文字，避免遮住背景真实运动。
            left_norm = max(0.0, line.bbox[0] / max_width - 0.3)
            right_norm = min(
                1.0,
                (line.bbox[0] + line.bbox[2]) / max_width + 0.3,
            )
            tight = (
                line.bbox[0] / max_width,
                top,
                line.bbox[2] / max_width,
                height_norm,
            )
            self._text_boxes.append(
                (
                    left_norm,
                    max(0.0, top - pad_y),
                    max(0.02, right_norm - left_norm),
                    min(1.0, height_norm + 2.0 * pad_y),
                )
            )
            self._text_mask_boxes.append(tight)

    def _recognize_lines(
        self,
        engine: OcrEngine,
        image: np.ndarray,
        *,
        offset_y: int,
        offset_x: int = 0,
        scale: float = 1.0,
        width: int,
        height: int,
        min_confidence: float | None = None,
    ) -> list[OcrLine]:
        self.stats.calls["ocr"] = self.stats.called("ocr") + 1
        self._segment_ocr_calls += 1
        recognize_regions = getattr(engine, "recognize_regions", None)
        if callable(recognize_regions):
            raw = list(recognize_regions(image))
        else:
            result = engine.recognize(image)
            if isinstance(result, tuple):
                text, confidence = result
            else:
                text, confidence = result, None
            raw = [
                OcrLine(
                    text=str(text or ""),
                    bbox=(
                        0,
                        int(image.shape[0] * 0.78),
                        int(image.shape[1]),
                        max(1, int(image.shape[0] * 0.22)),
                    ),
                    confidence=confidence,
                )
            ]
        lines: list[OcrLine] = []
        for item in raw:
            if isinstance(item, OcrLine):
                line = item
            elif isinstance(item, tuple) and len(item) >= 2:
                text, bbox = item[0], item[1]
                confidence = item[2] if len(item) >= 3 else None
                line = OcrLine(str(text), tuple(int(v) for v in bbox), confidence)
            else:
                continue
            text = _normalize_text(line.text)
            if not text:
                continue
            threshold = (
                self.options.ocr.min_confidence
                if min_confidence is None
                else min_confidence
            )
            if line.confidence is not None and line.confidence < threshold:
                continue
            scale_value = max(1e-6, float(scale))
            bbox = (
                int(line.bbox[0] / scale_value) + offset_x,
                int(line.bbox[1] / scale_value) + offset_y,
                max(1, int(round(line.bbox[2] / scale_value))),
                max(1, int(round(line.bbox[3] / scale_value))),
            )
            if bbox[2] * bbox[3] > 0.5 * width * height:
                # 覆盖半幅以上画面的“行框”是版面失败，不能拿来遮罩真实运动。
                continue
            lines.append(
                OcrLine(
                    text=text,
                    bbox=bbox,
                    confidence=line.confidence,
                    location=line.location
                    or _location_label(bbox, width, height),
                )
            )
        return lines[: self.options.ocr.max_regions]


class TesseractOcr:
    """惰性 pytesseract 适配器；未安装时只在真正 OCR 时失败并降级。"""

    def __init__(self, languages: Sequence[str] = ("eng",), psm: int = 6) -> None:
        self.language_names = tuple(str(item) for item in languages) or ("eng",)
        self.languages = "+".join(self.language_names)
        self.psm = psm
        self._installed: set[str] | None = None

    def recognize(self, image: np.ndarray) -> str:
        return "\n".join(line.text for line in self.recognize_regions(image))

    def recognize_regions(self, image: np.ndarray) -> tuple[OcrLine, ...]:
        try:
            import pytesseract
        except ImportError as exc:  # pragma: no cover - 取决于 extra
            raise RuntimeError("OCR 需要安装 liorium-video[ocr]（pytesseract）") from exc
        if self._installed is None:
            try:
                self._installed = set(pytesseract.get_languages(config=""))
            except Exception as exc:  # noqa: BLE001 - 二进制/语言包缺失要显式
                raise RuntimeError(f"OCR 不可用: {type(exc).__name__}: {exc}") from None
        installed = self._installed
        missing = [item for item in self.language_names if item not in installed]
        if missing:
            raise RuntimeError(
                "OCR 缺少语言包: " + ", ".join(missing)
                + "（安装 tesseract 对应 traineddata）"
            )
        data = pytesseract.image_to_data(
            PILImage.fromarray(_validate_image(image)),
            lang=self.languages,
            config=f"--psm {self.psm}",
            output_type=pytesseract.Output.DICT,
        )
        grouped: dict[tuple[int, int, int], list[int]] = {}
        for index, text in enumerate(data.get("text", ())):
            if not str(text or "").strip():
                continue
            key = (
                int(data["block_num"][index]),
                int(data["par_num"][index]),
                int(data["line_num"][index]),
            )
            grouped.setdefault(key, []).append(index)
        lines: list[OcrLine] = []
        for indices in grouped.values():
            texts = [str(data["text"][index]).strip() for index in indices]
            left = min(int(data["left"][index]) for index in indices)
            top = min(int(data["top"][index]) for index in indices)
            right = max(
                int(data["left"][index]) + int(data["width"][index])
                for index in indices
            )
            bottom = max(
                int(data["top"][index]) + int(data["height"][index])
                for index in indices
            )
            confidences = [
                float(data["conf"][index])
                for index in indices
                if str(data["conf"][index]) not in {"", "-1"}
            ]
            confidence = (
                sum(confidences) / len(confidences) / 100.0 if confidences else None
            )
            lines.append(
                OcrLine(
                    text=" ".join(texts),
                    bbox=(left, top, max(1, right - left), max(1, bottom - top)),
                    confidence=confidence,
                )
            )
        return tuple(lines)


# ---------------------------------------------------------------------------
# 选帧 / 拼图
# ---------------------------------------------------------------------------


@dataclass(slots=True, eq=False)
class _Candidate:
    frame: VideoFrame
    record: AnalysisRecord
    reasons: tuple[str, ...] = ()
    score: float = 0.0
    quality: float = 0.0
    gray: np.ndarray | None = None
    saturation: np.ndarray | None = None


def _candidate_signature(
    frame: VideoFrame, subtitle_band: float = 0.22, *, include_subtitle: bool = False
) -> tuple[np.ndarray, np.ndarray]:
    """候选签名；typewriter 需要保留字幕文字状态时把字幕带一并算入。

    默认裁掉底部字幕带：字幕变化不应制造新的代表帧。typewriter 的独立
    字幕带签名让不同文字不被近重复归并吃掉。
    """

    rgb = _validate_image(frame.image)
    height = rgb.shape[0]
    keep = max(1, int(round(height * (1.0 - float(subtitle_band)))))
    top = rgb[:keep]
    gray = _resize_gray(_gray(top), 16, 9).astype(np.float32)
    small = _resize_rgb(top, 16, 9)
    saturation = (small.max(axis=2) - small.min(axis=2)).astype(np.float32)
    if include_subtitle and keep < height:
        # 字幕带单独以更高行数进入签名，避免整帧降采样把文字差异抹平。
        band = rgb[keep:]
        band_gray = _resize_gray(_gray(band), 16, 6).astype(np.float32)
        band_rgb = _resize_rgb(band, 16, 6)
        band_saturation = (
            band_rgb.max(axis=2) - band_rgb.min(axis=2)
        ).astype(np.float32)
        gray = np.concatenate([gray, band_gray], axis=0)
        saturation = np.concatenate([saturation, band_saturation], axis=0)
    return gray, saturation


def _record_reasons(records: Sequence[AnalysisRecord], options: Any) -> dict[int, set[str]]:
    reasons: dict[int, set[str]] = {}

    def mark(index: int, reason: str) -> None:
        if 0 <= index < len(records):
            reasons.setdefault(records[index].timestamp_ms, set()).add(reason)

    if not records:
        return reasons
    mark(0, "first")
    mark(len(records) - 1, "last")
    for metric, label in (("global_change", "global_peak"), ("local_change", "local_peak")):
        ranked = sorted(
            (
                (float(getattr(record, metric) or 0.0), index)
                for index, record in enumerate(records)
            ),
            reverse=True,
        )
        for value, index in ranked[:2]:
            if value <= 0:
                break
            mark(index, label)
            mark(index - 1, "around_peak")
            mark(index + 1, "around_peak")
    activity_threshold = max(
        0.06, float(options.local_change.absolute_threshold) * 0.5
    )
    for index, record in enumerate(records):
        if (record.text_change or 0.0) >= 0.10:
            mark(index, "text_change")
        if max(record.local_change or 0.0, record.global_change or 0.0) >= activity_threshold:
            mark(index, "activity")
    if _subtitle_selection_enabled(options):
        # 每个连续字幕变化 burst 只保留末尾与随后的稳定帧，避免选中半句。
        index = 0
        while index < len(records):
            if not _record_subtitle_activity(records[index]):
                index += 1
                continue
            while index + 1 < len(records) and _record_subtitle_activity(
                records[index + 1]
            ):
                index += 1
            mark(index, "subtitle_change")
            if index + 1 < len(records):
                mark(index + 1, "subtitle_stable")
            index += 1
    bins = max(1, int(options.frames.time_coverage_bins))
    start = records[0].timestamp_ms
    end = records[-1].timestamp_ms
    duration = max(1, end - start)
    for bin_index in range(bins):
        target = start + duration * (bin_index + 0.5) / bins
        nearest = min(records, key=lambda item: abs(item.timestamp_ms - target))
        reasons.setdefault(nearest.timestamp_ms, set()).add("coverage")
    return reasons


def _candidate_score(record: AnalysisRecord) -> float:
    return (
        (record.global_change or 0.0) * 0.55
        + (record.local_change or 0.0) * 0.30
        + (record.text_change or 0.0) * 0.15
    )


def _candidate_is_moving(candidate: _Candidate, options: Any) -> bool:
    floor = max(0.06, float(options.local_change.absolute_threshold) * 0.5)
    return float(candidate.record.local_change or 0.0) >= floor


def _dedupe_candidates(
    candidates: Sequence[_Candidate],
    threshold: float,
    peak_threshold: float,
    saturation_threshold: float = 0.08,
    *,
    motion_threshold: float | None = None,
    motion_floor: float = 0.0,
) -> list[_Candidate]:
    groups: list[list[_Candidate]] = []
    for candidate in sorted(candidates, key=lambda item: item.frame.timestamp_ms):
        placed = False
        for group in groups:
            # 与组代表比较而不是链式比较：缓慢运动不会把整段视频并成一帧。
            if _near_duplicate(
                candidate,
                group[0],
                threshold,
                peak_threshold,
                saturation_threshold,
                motion_threshold=motion_threshold,
                motion_floor=motion_floor,
            ):
                group.append(candidate)
                placed = True
                break
        if not placed:
            groups.append([candidate])

    representatives: list[_Candidate] = []
    for group in groups:
        # 质量只在相似帧组内择优；reasons 合并，避免丢时间/文本证据。
        best = max(
            group,
            key=lambda item: (
                len(item.record.text or ""),
                item.quality,
                item.frame.timestamp_ms,
            ),
        )
        reasons: set[str] = set()
        for item in group:
            reasons.update(item.reasons)
        best.reasons = tuple(sorted(reasons))
        representatives.append(best)
    return representatives


def _image_distance(a: _Candidate, b: _Candidate) -> float:
    if a.gray is None or b.gray is None:
        return 1.0
    return float(np.mean(np.abs(a.gray - b.gray)) / 255.0)


def _content_peak(a: _Candidate, b: _Candidate) -> float:
    if a.gray is None or b.gray is None:
        return 1.0
    # p99 能抓住新物体/新场景的局部高差异，又不会像 max 一样被压缩噪声触发。
    return float(np.percentile(np.abs(a.gray - b.gray), 99) / 255.0)


def _saturation_peak(a: _Candidate, b: _Candidate) -> float:
    if a.saturation is None or b.saturation is None:
        return 1.0
    return float(np.percentile(np.abs(a.saturation - b.saturation), 99) / 255.0)


def _near_duplicate(
    a: _Candidate,
    b: _Candidate,
    threshold: float,
    peak_threshold: float,
    saturation_threshold: float = 0.08,
    *,
    motion_threshold: float | None = None,
    motion_floor: float = 0.0,
) -> bool:
    # 挥手/走动时相邻帧的平均差很小，但局部内容在变；用更严格的平均差
    # 阈值保留运动阶段，静止/字幕场景仍用宽阈值合并。
    if motion_threshold is not None and (
        float(a.record.local_change or 0.0) >= motion_floor
        or float(b.record.local_change or 0.0) >= motion_floor
    ):
        threshold = min(threshold, motion_threshold)
    return (
        _image_distance(a, b) <= threshold
        and _content_peak(a, b) <= peak_threshold
        and _saturation_peak(a, b) <= saturation_threshold
    )


def select_candidates(
    candidates: Sequence[_Candidate],
    options: Any,
    *,
    budget: int | None = None,
) -> list[_Candidate]:
    """近重复归并 + 差异增益 + 时间覆盖 + 预算上限，按时间返回。"""

    if not candidates:
        return []
    budget = int(budget if budget is not None else options.frames.budget)
    motion_floor = max(0.06, float(options.local_change.absolute_threshold) * 0.5)
    motion_distance = float(options.frames.near_duplicate_motion_distance)
    representatives = _dedupe_candidates(
        candidates,
        options.frames.near_duplicate_distance,
        options.frames.near_duplicate_peak,
        options.frames.near_duplicate_saturation,
        motion_threshold=motion_distance,
        motion_floor=motion_floor,
    )
    if not representatives:
        return []
    representatives.sort(key=lambda item: item.frame.timestamp_ms)
    forced: list[_Candidate] = []
    if representatives:
        forced.append(representatives[0])
    if len(representatives) > 1:
        forced.append(representatives[-1])

    selected: list[_Candidate] = []
    def try_add(candidate: _Candidate, *, force: bool = False) -> bool:
        if candidate in selected:
            return False
        if not force and any(
            abs(candidate.frame.timestamp_ms - item.frame.timestamp_ms)
            < options.frames.min_interval_ms
            for item in selected
        ):
            return False
        if selected:
            if any(
                _near_duplicate(
                    candidate,
                    item,
                    options.frames.near_duplicate_distance,
                    options.frames.near_duplicate_peak,
                    options.frames.near_duplicate_saturation,
                    motion_threshold=motion_distance,
                    motion_floor=motion_floor,
                )
                for item in selected
            ):
                return False
            gain = min(_image_distance(candidate, item) for item in selected)
            gain_floor = options.frames.min_gain
            if _candidate_is_moving(candidate, options) or any(
                _candidate_is_moving(item, options) for item in selected
            ):
                gain_floor = min(gain_floor, 0.004)
            if gain < gain_floor:
                return False
        if len(selected) >= budget:
            return False
        selected.append(candidate)
        return True

    subtitle_priority = [
        item
        for item in representatives
        if "subtitle_stable" in item.reasons or "subtitle_change" in item.reasons
    ]
    subtitle_priority.sort(
        key=lambda item: (
            0 if "subtitle_stable" in item.reasons else 1,
            item.frame.timestamp_ms,
        )
    )
    for candidate in subtitle_priority:
        if len(selected) >= budget:
            break
        try_add(candidate)

    for candidate in forced:
        # 首尾只放宽时间间隔，画面仍是字幕/慢运动重复时不再强插。
        try_add(candidate, force=True)

    ranked = sorted(
        representatives,
        key=lambda item: (
            item.score,
            item.record.text_change or 0.0,
            item.frame.timestamp_ms,
        ),
        reverse=True,
    )
    for candidate in ranked:
        if len(selected) >= budget:
            break
        try_add(candidate)

    # 预算还有空位时补时间覆盖，避免只剩几个变化峰值。
    for candidate in representatives:
        if len(selected) >= budget:
            break
        if "coverage" in candidate.reasons:
            try_add(candidate)

    selected.sort(key=lambda item: item.frame.timestamp_ms)
    return selected


def _trim_to_count(candidates: Sequence[_Candidate], count: int) -> list[_Candidate]:
    if len(candidates) <= count:
        return list(candidates)
    if count <= 0:
        return []
    kept = list(candidates)
    while len(kept) > count:
        if len(kept) <= 2:
            kept.pop(len(kept) // 2)
            continue
        middle = kept[1:-1]
        worst = min(middle, key=lambda item: item.score)
        kept.remove(worst)
    return sorted(kept, key=lambda item: item.frame.timestamp_ms)


@dataclass(frozen=True, slots=True)
class CollageLayout:
    frame_count: int
    columns: int
    rows: int
    cell_width: int
    cell_height: int
    content_height: int
    label_height: int
    canvas_width: int
    canvas_height: int

    @property
    def pixels(self) -> int:
        return self.canvas_width * self.canvas_height


def plan_collage_layout(
    frame_count: int,
    aspect_ratio: float,
    options: Any,
) -> CollageLayout:
    """在最多 6 格的规则宫格里选出最接近 1:1 的画布。

    多帧拼图的格子按正方形排布，16:9 原图居中留边，不再拼成横向长条。
    先保证格子的可读尺寸，再在像素上限内选画布长宽比最接近 1 的网格；
    放不下时减少帧数，绝不无限缩小格子。
    """

    if frame_count <= 0:
        raise CollageLayoutError("拼图至少需要一帧")
    aspect = max(0.1, float(aspect_ratio))
    max_pixels = int(options.max_pixels)
    target = int(options.target_cell_width)
    min_width = int(options.min_cell_width)
    min_height = int(options.min_cell_height)
    label = int(options.label_height)
    max_frames = max(1, min(int(getattr(options, "max_frames", 6)), 6))
    min_width = max(min_width, int(math.ceil(min_height * aspect)))

    def cell_geometry(cell_width: int, count: int) -> tuple[int, int]:
        if count <= 1:
            content_height = int(math.floor(cell_width / aspect))
            return content_height, content_height + label
        # 多帧用正方形格子：画布只由宫格行列决定，原图在格内居中。
        content_height = max(min_height, cell_width - label)
        return content_height, content_height + label

    for count in range(min(frame_count, max_frames), 0, -1):
        best: CollageLayout | None = None
        for columns in range(1, count + 1):
            rows = math.ceil(count / columns)
            # 找出像素上限内最大的正方形格子宽度。
            low, high = min_width, max(min_width, target)
            width_choice = -1
            while low <= high:
                middle = (low + high) // 2
                content_height, cell_height = cell_geometry(middle, count)
                if middle * columns * cell_height * rows <= max_pixels:
                    width_choice = middle
                    low = middle + 1
                else:
                    high = middle - 1
            if width_choice < min_width:
                continue
            content_height, cell_height = cell_geometry(width_choice, count)
            if content_height < min_height:
                continue
            canvas_width = columns * width_choice
            canvas_height = rows * cell_height
            layout = CollageLayout(
                frame_count=count,
                columns=columns,
                rows=rows,
                cell_width=width_choice,
                cell_height=cell_height,
                content_height=content_height,
                label_height=label,
                canvas_width=canvas_width,
                canvas_height=canvas_height,
            )
            if layout.pixels > max_pixels:
                continue
            # 长宽比误差取对数，2:1 与 1:2 等价；同误差优先空格更少、格子更大。
            error = abs(math.log(canvas_width / max(1, canvas_height)))
            score = (
                error,
                columns * rows - count,
                -width_choice,
                rows,
            )
            if best is None:
                best = layout
                best_score = score
                continue
            if score < best_score:
                best = layout
                best_score = score
        if best is not None:
            return best
    raise CollageLayoutError(
        f"{frame_count} 帧在 max_pixels={max_pixels} / min_cell={min_width}x{min_height} "
        "下无法生成可读拼图"
    )


def _segment_visual_activity(state: _SegmentState, options: Any) -> float:
    """片段的活动占比；只看真实画面变化，字幕变化不算动态。

    用“活动帧 / 总帧数”而不是峰值，避免静止段末尾误入一帧挥手就被当成
    动态段分配多帧。
    """

    records = state.records[1:]
    if not records:
        return 0.0
    active = sum(_record_visual_activity(record, options) > 0 for record in records)
    return active / len(records)


def _record_subtitle_activity(record: AnalysisRecord) -> bool:
    """字幕带内是否出现可区分的文字/图形变化；OCR 不可用时也有效。"""

    return (record.subtitle_change or 0.0) >= 0.06 and (
        record.subtitle_area or 0.0
    ) > 0.0


def _subtitle_selection_enabled(options: Any) -> bool:
    """只有显式要求文字状态图时才让字幕占用代表帧预算。"""

    return bool(
        options.segment.typewriter
        and options.ocr.enabled
        and options.ocr.keep_state_frames
        and options.ocr.text_states in {"frames", "both"}
    )


def _state_has_subtitle_changes(state: _SegmentState, options: Any) -> bool:
    if not _subtitle_selection_enabled(options):
        return False
    return any(_record_subtitle_activity(record) for record in state.records)


def _format_timestamp(timestamp_ms: int) -> str:
    total = max(0, int(timestamp_ms))
    minutes, remainder = divmod(total, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


def _render_collage(
    candidates: Sequence[_Candidate],
    path: Path,
    layout: CollageLayout,
    options: Any,
) -> None:
    try:
        font = ImageFont.load_default()
    except Exception:  # pragma: no cover - 极简 Pillow
        font = None
    canvas = PILImage.new(
        "RGB", (layout.canvas_width, layout.canvas_height), (18, 18, 20)
    )
    draw = ImageDraw.Draw(canvas)
    for index, candidate in enumerate(candidates):
        row, column = divmod(index, layout.columns)
        x = column * layout.cell_width
        y = row * layout.cell_height
        rgb = _validate_image(candidate.frame.image)
        image = PILImage.fromarray(rgb)
        scale = min(
            layout.cell_width / image.width,
            layout.content_height / max(1, image.height),
        )
        target = (
            max(1, int(round(image.width * scale))),
            max(1, int(round(image.height * scale))),
        )
        resized = image.resize(target, PILImage.Resampling.LANCZOS)
        offset_x = x + (layout.cell_width - target[0]) // 2
        offset_y = y + (layout.content_height - target[1]) // 2
        canvas.paste(resized, (offset_x, offset_y))
        if layout.label_height:
            label_top = y + layout.content_height
            draw.rectangle(
                [x, label_top, x + layout.cell_width - 1, y + layout.cell_height - 1],
                fill=(32, 32, 36),
            )
            label = f"#{index + 1} {_format_timestamp(candidate.frame.timestamp_ms)}"
            draw.text((x + 3, label_top + 3), label, fill=(235, 235, 235), font=font)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        canvas.save(tmp, format="WEBP", quality=int(options.quality), method=4)
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover
                pass


# ---------------------------------------------------------------------------
# 声学
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _AcousticsAccumulator:
    options: Any
    speech_ms: int = 0
    silence_ms: int = 0
    duration_ms: int = 0
    channels: int = 1
    _rms_energy: float = 0.0
    _rms_weight: float = 0.0
    _peak: float = 0.0
    _centroid_sum: float = 0.0
    _centroid_weight: float = 0.0
    _flux_sum: float = 0.0
    _flux_weight: float = 0.0
    _onsets: int = 0
    _frame_db: list[float] = field(default_factory=list)
    events: list[AcousticEvent] = field(default_factory=list)

    def add(self, block: AudioBlock) -> None:
        if not self.options.enabled:
            return
        if block.sample_rate != self.options.sample_rate:
            raise PipelineInputError(
                f"音频采样率必须为 {self.options.sample_rate} Hz，得到 {block.sample_rate}"
            )
        samples = block.samples.astype(np.float32)
        if samples.size == 0:
            return
        self.channels = max(self.channels, block.channels)
        self.duration_ms += block.duration_ms
        self._rms_energy += float(np.mean(np.square(samples))) * len(samples)
        self._rms_weight += len(samples)
        self._peak = max(self._peak, float(np.abs(samples).max()))

        frame_size = max(1, int(self.options.sample_rate * self.options.frame_ms / 1000))
        count = len(samples) // frame_size
        if count == 0:
            return
        frames = samples[: count * frame_size].reshape(count, frame_size)
        rms = np.sqrt(np.mean(np.square(frames), axis=1) + _EPS)
        db = 20.0 * np.log10(np.maximum(rms, 1e-7))
        self._frame_db.extend(float(item) for item in db)
        noise = float(np.percentile(db, 10))
        threshold = max(
            noise + 20.0 * math.log10(max(1.0, self.options.vad_ratio)),
            float(self.options.vad_floor_dbfs),
        )
        speech = db > threshold
        speech_frames = int(speech.sum())
        self.speech_ms += speech_frames * int(self.options.frame_ms)
        self.silence_ms += (count - speech_frames) * int(self.options.frame_ms)

        # 语音起止事件
        index = 0
        min_frames = max(1, int(math.ceil(self.options.min_speech_ms / self.options.frame_ms)))
        while index < count:
            if not speech[index]:
                index += 1
                continue
            start = index
            while index < count and speech[index]:
                index += 1
            if index - start >= min_frames:
                self.events.append(
                    AcousticEvent(
                        kind="speech",
                        start_ms=block.start_ms + start * self.options.frame_ms,
                        end_ms=block.start_ms + index * self.options.frame_ms,
                        measure="vad",
                        value=float(np.mean(db[start:index])),
                    )
                )

        # 长静音
        silent_index = 0
        while silent_index < count:
            if speech[silent_index]:
                silent_index += 1
                continue
            start = silent_index
            while silent_index < count and not speech[silent_index]:
                silent_index += 1
            duration = (silent_index - start) * self.options.frame_ms
            if duration >= self.options.long_silence_ms:
                self.events.append(
                    AcousticEvent(
                        kind="long_silence",
                        start_ms=block.start_ms + start * self.options.frame_ms,
                        end_ms=block.start_ms + silent_index * self.options.frame_ms,
                        measure="duration_ms",
                        value=float(duration),
                    )
                )

        if float(db.max()) - float(np.median(db)) >= self.options.loud_burst_db:
            peak_index = int(np.argmax(db))
            self.events.append(
                AcousticEvent(
                    kind="loud_burst",
                    start_ms=block.start_ms + peak_index * self.options.frame_ms,
                    end_ms=block.start_ms + (peak_index + 1) * self.options.frame_ms,
                    measure="dbfs",
                    value=float(db[peak_index]),
                )
            )

        if self.options.compute_spectral_centroid or self.options.compute_spectral_flux:
            window = np.hanning(frame_size).astype(np.float32)
            spectrum = np.abs(np.fft.rfft(frames * window, axis=1)) + _EPS
            freqs = np.fft.rfftfreq(frame_size, d=1.0 / self.options.sample_rate)
            if self.options.compute_spectral_centroid:
                centroid = (spectrum * freqs).sum(axis=1) / spectrum.sum(axis=1)
                energy = rms
                self._centroid_sum += float((centroid * energy).sum())
                self._centroid_weight += float(energy.sum())
            if self.options.compute_spectral_flux:
                normalized = spectrum / spectrum.sum(axis=1, keepdims=True)
                if len(normalized) > 1:
                    diff = np.maximum(0.0, np.diff(normalized, axis=0)).sum(axis=1)
                    self._flux_sum += float(diff.mean() * len(diff))
                    self._flux_weight += len(diff)

        if self.options.compute_onsets:
            delta = np.diff(db)
            for index in range(1, len(delta)):
                if delta[index] >= 6.0 and delta[index] > delta[index - 1]:
                    self._onsets += 1

        if (
            self.duration_ms
            and self.speech_ms / max(1, self.duration_ms) < 0.05
            and float(np.median(db)) > -55.0
        ):
            self.events.append(
                AcousticEvent(
                    kind="sustained_background",
                    start_ms=block.start_ms,
                    end_ms=block.end_ms or block.start_ms + block.duration_ms,
                    measure="median_dbfs",
                    value=float(np.median(db)),
                )
            )
        if len(delta) >= 8 and float(np.std(delta)) > 9.0:
            self.events.append(
                AcousticEvent(
                    kind="rhythm_change",
                    start_ms=block.start_ms,
                    end_ms=block.end_ms or block.start_ms + block.duration_ms,
                    measure="db_std",
                    value=float(np.std(delta)),
                )
            )

    def summary(self, *, segment_start_ms: int) -> AcousticsSummary:
        if not self.options.enabled:
            return AcousticsSummary(enabled=False, sample_rate=self.options.sample_rate)
        duration = max(0, self.duration_ms)
        rms = math.sqrt(self._rms_energy / self._rms_weight) if self._rms_weight else 0.0
        peak = self._peak
        db_values = self._frame_db
        dynamic_range = (
            float(np.percentile(db_values, 95) - np.percentile(db_values, 10))
            if len(db_values) >= 2
            else None
        )
        events: list[AcousticEvent] = []
        seen: set[tuple[str, int, int]] = set()
        for event in self.events:
            key = (event.kind, event.start_ms, event.end_ms)
            if key in seen:
                continue
            seen.add(key)
            events.append(
                AcousticEvent(
                    kind=event.kind,
                    start_ms=max(0, event.start_ms - segment_start_ms),
                    end_ms=max(0, event.end_ms - segment_start_ms),
                    measure=event.measure,
                    value=event.value,
                )
            )
        return AcousticsSummary(
            enabled=True,
            sample_rate=self.options.sample_rate,
            channels=self.channels,
            duration_ms=duration,
            speech_ms=min(self.speech_ms, duration),
            silence_ms=min(self.silence_ms, duration),
            speech_ratio=min(1.0, self.speech_ms / duration) if duration else 0.0,
            silence_ratio=min(1.0, self.silence_ms / duration) if duration else 0.0,
            rms_dbfs=_dbfs(rms),
            peak_dbfs=_dbfs(peak),
            dynamic_range_db=dynamic_range,
            spectral_centroid_hz=(
                self._centroid_sum / self._centroid_weight
                if self._centroid_weight > 0
                else None
            ),
            spectral_flux=(
                self._flux_sum / self._flux_weight if self._flux_weight > 0 else None
            ),
            onset_count=self._onsets,
            events=tuple(events),
        )


def _dbfs(value: float) -> float | None:
    if value <= 0:
        return None
    return float(20.0 * math.log10(max(value, 1e-7)))


# ---------------------------------------------------------------------------
# 片段状态 / 输出
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _CandidatePool:
    maximum: int
    subtitle_band: float = 0.22
    include_subtitle: bool = False
    items: list[_Candidate] = field(default_factory=list)
    _seen: int = 0
    _first_ts: int | None = None

    def _replaceable(self) -> list[_Candidate]:
        return [
            item
            for item in self.items
            if item.frame.timestamp_ms != self._first_ts
            and item.frame.timestamp_ms != self._last_ts()
        ]

    def _last_ts(self) -> int | None:
        return max((item.frame.timestamp_ms for item in self.items), default=None)

    def add(self, frame: VideoFrame, record: AnalysisRecord, *, force: bool = False) -> None:
        self._seen += 1
        if self._first_ts is None:
            self._first_ts = frame.timestamp_ms
        candidate = _make_candidate(
            frame,
            record,
            subtitle_band=self.subtitle_band,
            include_subtitle=self.include_subtitle,
        )
        coverage = force or (self._seen % 5 == 0) or len(self.items) < self.maximum
        if len(self.items) < self.maximum:
            self.items.append(candidate)
            return
        if coverage:
            replaceable = self._replaceable()
            if replaceable:
                worst = min(replaceable, key=lambda item: item.score)
                self.items.remove(worst)
                self.items.append(candidate)
            return
        replaceable = self._replaceable()
        if not replaceable:
            return
        worst = min(replaceable, key=lambda item: item.score)
        if candidate.score > worst.score:
            self.items.remove(worst)
            self.items.append(candidate)

    def mark_last(self, frame: VideoFrame, record: AnalysisRecord) -> None:
        candidate = _make_candidate(
            frame,
            record,
            subtitle_band=self.subtitle_band,
            include_subtitle=self.include_subtitle,
        )
        for item in list(self.items):
            if item.frame.timestamp_ms == frame.timestamp_ms:
                self.items.remove(item)
        self.items.append(candidate)
        if len(self.items) > self.maximum:
            replaceable = self._replaceable()
            if replaceable:
                self.items.remove(min(replaceable, key=lambda item: item.score))


def _make_candidate(
    frame: VideoFrame,
    record: AnalysisRecord,
    *,
    subtitle_band: float = 0.22,
    include_subtitle: bool = False,
) -> _Candidate:
    gray, saturation = _candidate_signature(
        frame, subtitle_band, include_subtitle=include_subtitle
    )
    return _Candidate(
        frame=frame,
        record=record,
        score=_candidate_score(record),
        quality=record.quality.overall,
        gray=gray,
        saturation=saturation,
    )


@dataclass(slots=True)
class _SegmentState:
    segment_id: str
    start_ms: int
    end_ms: int
    start_wall_ms: int | None
    end_wall_ms: int | None
    pts_start_ms: int | None
    pts_end_ms: int | None
    records: list[AnalysisRecord] = field(default_factory=list)
    analysis_frames: int = 0
    chunks: set[int] = field(default_factory=set)
    pool: _CandidatePool | None = None
    audio: _AcousticsAccumulator | None = None
    asr_slots: list[AsrSlot] = field(default_factory=list)
    vad: VadChunker | None = None
    audio_last_end_ms: int | None = None
    audio_gap_ms: int = 0
    first_frame: VideoFrame | None = None
    last_frame: VideoFrame | None = None
    has_change: bool = False
    last_change_ms: int | None = None
    pending_cut: bool = False
    activity_active: bool | None = None
    activity_candidate: bool | None = None
    activity_candidate_since: int | None = None
    visual_activity_frames: int = 0
    ocr: Any = None
    degraded: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)

    def touch(self, frame: VideoFrame) -> None:
        self.end_ms = max(self.end_ms, frame.timestamp_ms)
        if frame.wall_clock_ms is not None:
            self.end_wall_ms = frame.wall_clock_ms
        if frame.pts_ms is not None:
            self.pts_end_ms = frame.pts_ms
        self.last_frame = frame


def _limit_candidate_timestamps(
    reason_map: Mapping[int, set[str]],
    limit: int,
    *,
    preferred: set[int] | None = None,
) -> set[int]:
    """限制离线第二遍的候选帧数量，避免长视频把所有原图同时留在内存。"""

    ordered = sorted(reason_map)
    if len(ordered) <= limit:
        return set(ordered)
    if not preferred:
        if limit <= 2:
            return {ordered[0], ordered[-1]}
        selected = {ordered[0], ordered[-1]}
        for index in range(limit - 2):
            pos = round((index + 1) * (len(ordered) - 1) / (limit - 1))
            selected.add(ordered[pos])
        return selected
    must = sorted(timestamp for timestamp in preferred if timestamp in reason_map)
    if len(must) >= limit:
        return set(must[:limit])
    selected = set(must)
    rest = [timestamp for timestamp in ordered if timestamp not in selected]
    slots = limit - len(selected)
    if slots <= 0 or not rest:
        return selected
    if slots == 1:
        selected.add(rest[len(rest) // 2])
        return selected
    selected.add(rest[0])
    selected.add(rest[-1])
    interior = rest[1:-1]
    extra = slots - 2
    if extra > 0 and interior:
        span = len(interior) - 1
        for index in range(extra):
            pos = min(span, round((index + 1) * span / extra))
            selected.add(interior[pos])
    return selected


def _record_is_change(record: AnalysisRecord, options: Any) -> bool:
    """是否有字幕带外视觉变化；OCR/字幕文本本身不推进切段。"""

    return _record_visual_activity(record, options) > 0 or bool(
        record.motion and record.motion.camera_motion
    )


def _record_text_activity(record: AnalysisRecord) -> float:
    """文字/字幕原始变化；不依赖 OCR 是否刚跑过。"""

    return max(
        float(record.text_change or 0.0),
        float(record.subtitle_change or 0.0),
        float(record.text_region_change or 0.0),
    )


def _record_resets_settle(record: AnalysisRecord, options: Any) -> bool:
    """视觉变化总会重置 settle；typewriter=false 时忽略纯文字。"""

    if _record_is_change(record, options):
        return True
    return options.segment.typewriter and _record_text_activity(record) >= 0.10


def _record_is_quiet(record: AnalysisRecord, options: Any) -> bool:
    """当前帧是否适合作为低运动软切点；字幕带变化不会延迟软切。"""

    if _record_is_change(record, options):
        return False
    if options.segment.typewriter and _record_text_activity(record) >= 0.10:
        return False
    return True


def _audio_is_quiet(state: _SegmentState) -> bool:
    if state.audio is None or state.audio.duration_ms <= 0:
        return True
    return state.audio.speech_ms / max(1, state.audio.duration_ms) < 0.15


def _record_visual_activity(record: AnalysisRecord, options: Any) -> float:
    """单帧字幕带外活动度；小于画面 2% 的鼠标/光标变化不计入。"""

    threshold = max(0.06, float(options.local_change.absolute_threshold) * 0.5)
    if record.visual_change is not None:
        peak = float(record.visual_change)
        area = float(record.visual_area or 0.0)
    else:
        # 兼容直接构造 AnalysisRecord 的调用方；FrameAnalyzer 总会提供新指标。
        peak = max(
            float(record.local_change or 0.0),
            float(record.global_change or 0.0),
        )
        area = float(record.local_area if record.local_area is not None else 1.0)
    if peak < threshold or area < 0.02:
        return 0.0
    return peak


def _activity_cut_due(
    options: Any,
    state: _SegmentState,
    record: AnalysisRecord,
    timestamp_ms: int,
) -> bool:
    """视觉活动稳定开始/结束时切段：静坐单图，挥手多图。

    状态机只在新状态持续一段时间后确认：活动开始 500ms、活动结束 800ms。
    挥手中间的短暂停顿不会切段；字幕变化不参与判断。
    """

    if timestamp_ms - state.start_ms < int(options.segment.min_ms):
        return False
    current = _record_visual_activity(record, options) > 0
    if state.activity_active is None:
        state.activity_active = current
        return False
    if current == state.activity_active:
        state.activity_candidate = None
        state.activity_candidate_since = None
        return False
    if state.activity_candidate != current:
        state.activity_candidate = current
        state.activity_candidate_since = timestamp_ms
        return False
    assert state.activity_candidate_since is not None
    if (
        current
        and options.output.mode == "image"
        and not options.segment.cut_on_activity_start
    ):
        state.activity_active = True
        state.activity_candidate = None
        state.activity_candidate_since = None
        return False
    settle = int(options.segment.settle_ms)
    hold_ms = max(500 if current else 800, settle if not current else 0)
    if timestamp_ms - state.activity_candidate_since < hold_ms:
        return False
    # settle 只约束活动结束：持续活动时 last_change_ms 每帧刷新，
    # 若也参与 start 守卫会让 activity-start 永远切不出去。
    if (
        not current
        and settle
        and timestamp_ms - (state.last_change_ms or state.start_ms) < settle
    ):
        return False
    state.activity_active = current
    state.activity_candidate = None
    state.activity_candidate_since = None
    return True

def _settle_cut_due(
    options: Any,
    state: _SegmentState,
    record: AnalysisRecord,
    timestamp_ms: int,
) -> bool:
    """变化结束并静默 ``settle_ms`` 后切段；打字机/动画都在这里收口。"""

    settle = int(options.segment.settle_ms)
    if settle <= 0 or not state.has_change:
        return False
    last_change = state.last_change_ms or state.start_ms
    if timestamp_ms - last_change < settle:
        return False
    return _record_is_quiet(record, options)


def _soft_cut_due(
    options: Any,
    state: _SegmentState,
    record: AnalysisRecord,
    timestamp_ms: int,
    *,
    audio_quiet: bool,
) -> bool:
    """按有界目标软切；静止片段永不因 max 重复发布。

    - image/mixed 达到 ``image_active_max_ms`` 且累计活动帧比例达标：软切；
      mixed 用它把持续动态拆成多个有界 video，低活动静态不按此值切碎；
    - 有内容变化且当前低运动/静音：立即在 max 后软切；
    - 连续变化没有安静点：最多再等一个分析间隔（有界），然后硬切；
    - 从未有内容变化：延长 end，不发布（静止跨 max）。
    """

    if timestamp_ms - state.start_ms >= options.output.image_active_max_ms:
        # image 与 mixed 共用同一有界目标：段持续到 image_active_max_ms 且累计
        # 活动帧比例达到门槛才软切。间歇动画跨长静音也能累计；纯静态段比例
        # 不足不按活动软切，由 mixed 的 activity-start 分离出后续动态段。
        active_frames = state.visual_activity_frames + (
            1 if _record_visual_activity(record, options) > 0 else 0
        )
        total_frames = state.analysis_frames + 1
        if (
            active_frames > 0
            and active_frames / total_frames
            >= options.output.mixed_min_activity_ratio
        ):
            return True

    elapsed = timestamp_ms - state.start_ms
    if elapsed < options.segment.max_ms:
        return False
    changed = state.has_change or _record_is_change(record, options)
    if not changed:
        return False
    settle = int(options.segment.settle_ms)
    settled = not settle or timestamp_ms - (state.last_change_ms or state.start_ms) >= settle
    if _record_is_quiet(record, options) and audio_quiet and settled:
        return True
    grace = max(250, int(1000.0 / max(0.5, options.analysis_fps)))
    return elapsed >= options.segment.max_ms + grace


def _normalize_text(value: str) -> str:
    text = " ".join(str(value or "").split()).replace("…", "...")
    # 去掉 OCR 行首的边框/图标噪声，以及行尾的冒号/逗号噪声。
    first_cjk = next(
        (index for index, char in enumerate(text) if "\u4e00" <= char <= "\u9fff"),
        None,
    )
    if first_cjk is not None and 0 < first_cjk <= 6:
        prefix = text[:first_cjk]
        if any(not char.isalnum() and not char.isspace() for char in prefix):
            text = text[first_cjk:]
    text = text.strip(" \t\r\n,:;，：；|_~*·—-")
    return text


def _box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    left = max(ax, bx)
    top = max(ay, by)
    right = min(ax + aw, bx + bw)
    bottom = min(ay + ah, by + bh)
    if right <= left or bottom <= top:
        return 0.0
    intersection = float((right - left) * (bottom - top))
    union = float(aw * ah + bw * bh) - intersection
    return intersection / union if union > 0 else 0.0


def _mask_text_boxes(
    gray: np.ndarray, boxes: Sequence[tuple[float, float, float, float]]
) -> np.ndarray:
    """把已识别文字行填成常量，只用于视觉变化判定；不改原图。"""

    if not boxes:
        return gray
    masked = gray.copy()
    height, width = masked.shape[:2]
    for x, y, box_width, box_height in boxes:
        x0 = max(0, min(width, int(round(x * width))))
        y0 = max(0, min(height, int(round(y * height))))
        x1 = max(x0, min(width, int(round((x + box_width) * width))))
        y1 = max(y0, min(height, int(round((y + box_height) * height))))
        if x1 > x0 and y1 > y0:
            masked[y0:y1, x0:x1] = 0.0
    return masked


def _text_box_change(
    previous: np.ndarray,
    current: np.ndarray,
    boxes: Sequence[tuple[float, float, float, float]],
    pixel_threshold: float,
) -> float:
    """缓存文字框内的变化面积；只用来触发重新 OCR，不进入切段。"""

    if not boxes:
        return 0.0
    height, width = previous.shape[:2]
    best = 0.0
    for x, y, box_width, box_height in boxes:
        x0 = max(0, min(width, int(round(x * width))))
        y0 = max(0, min(height, int(round(y * height))))
        x1 = max(x0, min(width, int(round((x + box_width) * width))))
        y1 = max(y0, min(height, int(round((y + box_height) * height))))
        if x1 <= x0 or y1 <= y0:
            continue
        delta = np.abs(
            previous[y0:y1, x0:x1].astype(np.float32)
            - current[y0:y1, x0:x1].astype(np.float32)
        ) / 255.0
        best = max(best, float(np.mean(delta >= pixel_threshold)))
    return best


def _location_label(bbox: tuple[int, int, int, int], width: int, height: int) -> str:
    _x, y, _w, h = bbox
    center = (y + h / 2.0) / max(1, height)
    if center < 0.34:
        return "画面上部"
    if center > 0.66:
        return "画面下部"
    return "画面中部"


@dataclass(slots=True)
class _OcrTrack:
    region_id: str
    text: str
    bbox: tuple[int, int, int, int]
    confidence: float | None
    location: str
    start_ms: int
    last_ms: int


class _TextStateTracker:
    """把稀疏 OCR 结果合并成完整文字状态；逐字增长只保留最长文本。"""

    def __init__(self, *, max_regions: int = 32, remove_after_ms: int = 1500) -> None:
        self.max_regions = max_regions
        self.remove_after_ms = remove_after_ms
        self._tracks: dict[str, _OcrTrack] = {}
        self._states: list[OcrTextState] = []
        self._next_region = 0

    def observe(self, timestamp_ms: int, lines: Sequence[OcrLine]) -> None:
        seen: set[str] = set()
        for line in lines:
            text = _normalize_text(line.text)
            if not text:
                continue
            track = self._match(line.bbox)
            if track is None:
                region_id = f"r{self._next_region}"
                self._next_region += 1
                track = _OcrTrack(
                    region_id=region_id,
                    text=text,
                    bbox=line.bbox,
                    confidence=line.confidence,
                    location=line.location,
                    start_ms=timestamp_ms,
                    last_ms=timestamp_ms,
                )
                self._tracks[region_id] = track
            else:
                old = track.text
                if text != old:
                    if text.startswith(old) or old.startswith(text):
                        if len(text) > len(old):
                            track.text = text
                            track.bbox = line.bbox
                            track.confidence = line.confidence
                            track.location = line.location
                    else:
                        self._close(track, timestamp_ms)
                        track.text = text
                        track.bbox = line.bbox
                        track.confidence = line.confidence
                        track.location = line.location
                        track.start_ms = timestamp_ms
                else:
                    track.bbox = line.bbox
                    track.confidence = line.confidence
                    track.location = line.location
                track.last_ms = timestamp_ms
            seen.add(track.region_id)
        for region_id, track in list(self._tracks.items()):
            if region_id in seen:
                continue
            if timestamp_ms - track.last_ms >= self.remove_after_ms:
                self._close(track, track.last_ms)
                self._tracks.pop(region_id, None)
        while len(self._tracks) > self.max_regions:
            region_id, track = min(
                self._tracks.items(), key=lambda item: item[1].last_ms
            )
            self._close(track, track.last_ms)
            self._tracks.pop(region_id, None)

    def finish(self, end_ms: int) -> tuple[OcrTextState, ...]:
        for track in self._tracks.values():
            self._close(track, max(track.last_ms, end_ms))
        self._tracks.clear()
        return tuple(sorted(self._states, key=lambda item: (item.start_ms, item.region_id)))

    def _match(self, bbox: tuple[int, int, int, int]) -> _OcrTrack | None:
        best: tuple[float, _OcrTrack] | None = None
        for track in self._tracks.values():
            score = _box_iou(track.bbox, bbox)
            if score >= 0.25 and (best is None or score > best[0]):
                best = (score, track)
        return best[1] if best is not None else None

    def _close(self, track: _OcrTrack, end_ms: int) -> None:
        if not track.text:
            return
        self._states.append(
            OcrTextState(
                region_id=track.region_id,
                start_ms=int(track.start_ms),
                end_ms=max(int(track.start_ms), int(end_ms)),
                text=track.text,
                bbox=track.bbox,
                confidence=track.confidence,
                location=track.location,
            )
        )


@dataclass(slots=True)
class _Chunk:
    index: int
    start_ms: int
    end_ms: int
    frames: int = 0
    analysis_frames: int = 0


class _SegmentOutput:
    """把选帧 / 拼图 / 元数据写盘的共享实现。"""

    def __init__(
        self,
        config: ResolvedConfig,
        *,
        operation_id: str,
        source: str,
        owner_kind: str,
        output_root: Path,
        clock: Callable[[], float],
        uri_prefix: str = "",
    ) -> None:
        self.config = config
        self.operation_id = operation_id
        self.source = source
        self.owner_kind = owner_kind
        self.output_root = output_root
        self.clock = clock
        self.uri_prefix = uri_prefix.rstrip("/")

    def build(
        self,
        state: _SegmentState,
        candidates: Sequence[_Candidate],
        *,
        mode: str,
        stats: StageStats,
        chunks: int,
        dropped_frames: int,
        analysis_skipped: int,
        ocr_states: Sequence[OcrTextState] = (),
    ) -> SegmentArtifact:
        if not candidates:
            raise PipelineCoreError("逻辑片段没有可用代表帧")
        options = self.config.options
        directory = self.output_root / state.segment_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "frames").mkdir(parents=True, exist_ok=True)

        # 拼图最多六格；先截断，再按宫格排布，放不下时继续减帧。
        selected = list(candidates)
        max_frames = max(1, min(int(options.collage.max_frames), 6))
        if len(selected) > max_frames:
            selected = _trim_to_count(selected, max_frames)
        if options.collage.enabled:
            aspect = selected[0].frame.image.shape[1] / max(1, selected[0].frame.image.shape[0])
            layout = plan_collage_layout(len(selected), aspect, options.collage)
            if layout.frame_count < len(selected):
                selected = _trim_to_count(selected, layout.frame_count)
                layout = plan_collage_layout(len(selected), aspect, options.collage)
        else:
            layout = None

        frame_entries: list[FrameEntry] = []
        for index, candidate in enumerate(selected):
            frame = candidate.frame
            rgb = _validate_image(frame.image)
            name = f"{max(0, int(frame.timestamp_ms)):010d}.webp"
            relative = f"frames/{name}"
            target = directory / relative
            if target.exists():
                relative = f"frames/{max(0, int(frame.timestamp_ms)):010d}_{index:02d}.webp"
                target = directory / relative
            _save_webp(rgb, target, options.collage.quality)
            full_relative = f"full_resolution/{Path(relative).stem}.png"
            full_target = directory / full_relative
            _save_png(rgb, full_target)
            frame_entries.append(
                FrameEntry(
                    timestamp_ms=frame.timestamp_ms,
                    file=relative,
                    width=int(rgb.shape[1]),
                    height=int(rgb.shape[0]),
                    wall_clock_ms=frame.wall_clock_ms,
                    pts_ms=frame.pts_ms,
                    score=round(candidate.score, 5),
                    reasons=tuple(sorted(set(candidate.reasons))),
                    quality=round(candidate.quality, 5),
                    full_resolution=full_relative,
                    full_resolution_bytes=full_target.stat().st_size,
                )
            )

        contact: ImageEntry | None = None
        if options.collage.enabled and layout is not None and len(selected) > 1:
            contact_path = directory / "contact_sheet.webp"
            _render_collage(selected, contact_path, layout, options.collage)
            contact = ImageEntry(
                file="contact_sheet.webp",
                width=layout.canvas_width,
                height=layout.canvas_height,
                format="webp",
                size_bytes=contact_path.stat().st_size if contact_path.exists() else 0,
            )

        created_ms = int(self.clock() * 1000)
        created_at = _iso(created_ms)
        expires_ms = created_ms + options.retention.seconds * 1000
        acoustics = (
            state.audio.summary(segment_start_ms=state.start_ms)
            if state.audio is not None
            else AcousticsSummary(enabled=False)
        )
        missing = set(state.missing)
        if options.asr.enabled and not state.asr_slots:
            missing.add("asr_no_audio")
        if state.audio_gap_ms > 0:
            missing.add("audio_gap")
        if stats.disabled:
            missing.add("optional_stage_disabled")

        processing = ProcessingMeta(
            mode=mode,
            analysis_fps=options.analysis_fps,
            actual_analysis_fps=(
                round(
                    state.analysis_frames
                    / max(0.001, (state.end_ms - state.start_ms) / 1000.0),
                    3,
                )
                if state.end_ms > state.start_ms
                else 0.0
            ),
            chunks=chunks,
            analysis_frames=state.analysis_frames,
            version=VIDEO_METADATA_VERSION,
            pipeline_version=self.config.pipeline_version,
            disabled_stages=tuple(sorted(stats.disabled)),
            degraded_reasons=tuple(
                sorted(set(stats.degraded_reasons) | state.degraded)
            ),
            ocr_enabled=bool(options.ocr.enabled),
        )
        duration_ms = max(0, state.end_ms - state.start_ms)
        activity_ratio = _segment_visual_activity(state, options)
        media_kind = (
            "video"
            if options.output.mode == "mixed"
            and activity_ratio > 0
            and duration_ms >= options.output.mixed_min_duration_ms
            and activity_ratio >= options.output.mixed_min_activity_ratio
            else "image"
        )
        metadata = SegmentMetadata(
            segment_id=state.segment_id,
            operation_id=self.operation_id,
            owner_kind=self.owner_kind,
            source=self.source,
            profile=self.config.profile,
            timeline=Timeline(
                start_ms=state.start_ms,
                end_ms=max(state.start_ms, state.end_ms),
                wall_clock_start_ms=state.start_wall_ms,
                wall_clock_end_ms=state.end_wall_ms,
                pts_start_ms=state.pts_start_ms,
                pts_end_ms=state.pts_end_ms,
            ),
            config=self.config.metadata(),
            processing=processing,
            media_kind=media_kind,
            frames=tuple(frame_entries),
            contact_sheet=contact,
            summary="summary.md",
            asr=tuple(state.asr_slots),
            acoustics=acoustics,
            degraded=tuple(sorted(set(stats.degraded_reasons) | state.degraded)),
            missing=tuple(sorted(missing)),
            drops=DropStats(
                dropped_frames=dropped_frames,
                analysis_skipped=analysis_skipped,
                audio_gap_ms=state.audio_gap_ms,
                asr_missing=1 if options.asr.enabled and not state.asr_slots else 0,
            ),
            created_at=created_at,
            expires_at=_iso(expires_ms),
            expires_at_ms=expires_ms,
            version=VIDEO_METADATA_VERSION,
            watch_id=self.operation_id if self.owner_kind == "watch" else None,
            process_id=self.operation_id if self.owner_kind == "result" else None,
            video=None,
            audio=None,
            ocr=tuple(ocr_states),
        )
        summary = _summary_text(metadata, self.uri_prefix)
        _write_text(directory / "summary.md", summary)
        _write_text(directory / "ocr-events.md", _ocr_events_text(metadata))
        return SegmentArtifact(segment_id=state.segment_id, metadata=metadata, directory=directory)


def _save_webp(rgb: np.ndarray, path: Path, quality: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        PILImage.fromarray(rgb).save(tmp, format="WEBP", quality=int(quality), method=4)
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001 - 图片写盘是核心阶段
        raise PipelineCoreError(f"写入 WebP 失败: {path}: {exc}") from exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover
                pass


def _save_png(rgb: np.ndarray, path: Path) -> None:
    """保存逐像素无损原图；不缩放、不调色、不二次采样。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        PILImage.fromarray(rgb).save(tmp, format="PNG", compress_level=6)
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001 - 原图写盘是核心阶段
        raise PipelineCoreError(f"写入原图 PNG 失败: {path}: {exc}") from exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover
                pass


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise PipelineCoreError(f"写入文本失败: {path}: {exc}") from exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:  # pragma: no cover
                pass


def _readable_ocr_states(states: Sequence[OcrTextState]) -> list[OcrTextState]:
    """摘要只列可读对白；保留短问句，过滤 UI/识别噪声。"""

    candidates: list[OcrTextState] = []
    for state in states:
        text = state.text.strip()
        if not text:
            continue
        if state.confidence is not None and state.confidence < 0.5:
            continue
        compact = "".join(text.split())
        if not re.search(r"[\u4e00-\u9fff]{6,}", compact):
            if not (len(compact) <= 10 and any(mark in compact for mark in "?!.。？")):
                if sum(character.isalpha() for character in compact) < 4:
                    continue
        candidates.append(state)
    # 打字机/逐帧识别会留下大量前缀状态；同一区域连续近似文本只保留最长的一条。
    selected: list[OcrTextState] = []
    for state in sorted(candidates, key=lambda item: (item.start_ms, item.region_id)):
        if selected:
            last = selected[-1]
            if last.region_id == state.region_id and state.start_ms - last.start_ms <= 2_000:
                left = "".join(last.text.split())
                right = "".join(state.text.split())
                if difflib.SequenceMatcher(None, left, right).ratio() >= 0.55:
                    keep = state if len(right) >= len(left) else last
                    selected[-1] = OcrTextState(
                        region_id=last.region_id,
                        start_ms=min(last.start_ms, state.start_ms),
                        end_ms=max(last.end_ms, state.end_ms),
                        text=keep.text,
                        bbox=keep.bbox,
                        confidence=keep.confidence,
                        location=keep.location,
                    )
                    continue
        selected.append(state)
    return selected


def _summary_text(metadata: SegmentMetadata, uri_prefix: str = "") -> str:
    lines = [
        f"# Segment {metadata.segment_id}",
        "",
        f"- source: {metadata.source}",
        f"- profile: {metadata.profile}",
        f"- media_kind: {metadata.media_kind}",
        f"- time: {_format_timestamp(metadata.timeline.start_ms)} - "
        f"{_format_timestamp(metadata.timeline.end_ms)} "
        f"({metadata.timeline.duration_ms} ms)",
        f"- frames: {len(metadata.frames)}",
    ]
    if metadata.degraded:
        lines.append(f"- degraded: {', '.join(metadata.degraded)}")
    if metadata.missing:
        lines.append(f"- missing: {', '.join(metadata.missing)}")
    lines.append("")
    lines.append("## Frames")
    for index, entry in enumerate(metadata.frames):
        location = entry.file
        if uri_prefix:
            location = f"{uri_prefix}/{entry.file}"
        lines.append(f"{index + 1}. {location} ({_format_timestamp(entry.timestamp_ms)})")
        if entry.full_resolution:
            original = entry.full_resolution
            if uri_prefix:
                original = f"{uri_prefix}/{entry.full_resolution}"
            lines.append(f"   - full resolution: {original}")
    if metadata.contact_sheet is not None and uri_prefix:
        lines.append(f"- contact sheet: {uri_prefix}/{metadata.contact_sheet.file}")
    lines.extend(["", "## OCR 文本"])
    if metadata.ocr:
        for state in _readable_ocr_states(metadata.ocr):
            location = f" · {state.location}" if state.location else ""
            lines.append(
                f"- **{_format_timestamp(state.start_ms)}-"
                f"{_format_timestamp(state.end_ms)}**{location}"
            )
            lines.append(f"  {state.text}")
    elif not metadata.processing.ocr_enabled:
        lines.append("- OCR 未启用（ocr.enabled=false）。")
    elif "ocr_failed" in metadata.degraded or "ocr" in metadata.processing.disabled_stages:
        lines.append("- OCR 不可用或识别失败；详见 degraded/与 logger。")
    else:
        lines.append("- 无 OCR 文本。")
    if metadata.asr:
        lines.extend(["", "## ASR"])
        for slot in metadata.asr:
            text = slot.text or f"[{slot.status}]"
            lines.append(f"- {_format_timestamp(slot.start_ms)}-{_format_timestamp(slot.end_ms)}: {text}")
    if metadata.acoustics.enabled:
        lines.extend(["", "## Acoustics"])
        lines.append(
            f"- speech_ratio={metadata.acoustics.speech_ratio:.2f} "
            f"silence_ratio={metadata.acoustics.silence_ratio:.2f} "
            f"onsets={metadata.acoustics.onset_count}"
        )
        for event in metadata.acoustics.events:
            lines.append(
                f"- {event.kind} {_format_timestamp(event.start_ms)}-"
                f"{_format_timestamp(event.end_ms)} {event.measure}={event.value:.2f}"
            )
    return "\n".join(lines) + "\n"


def _ocr_events_text(metadata: SegmentMetadata) -> str:
    lines = [
        f"# OCR 变化记录 · {metadata.segment_id}",
        "",
        f"- 时间: {_format_timestamp(metadata.timeline.start_ms)}-"
        f"{_format_timestamp(metadata.timeline.end_ms)}",
        "",
    ]
    if not metadata.ocr:
        lines.append("无 OCR 文本。")
        return "\n".join(lines) + "\n"
    previous: dict[str, OcrTextState] = {}
    for state in _readable_ocr_states(metadata.ocr):
        prior = previous.get(state.region_id)
        if prior is None:
            kind = "新增"
        elif _box_iou(prior.bbox, state.bbox) >= 0.85 and prior.text == state.text:
            kind = "位置更新"
        elif prior.text == state.text:
            kind = "区域移动"
        else:
            kind = "文字更新"
        lines.extend(
            [
                f"## {_format_timestamp(state.start_ms)} · {kind}",
                f"- 区域: `{state.region_id}`"
                + (f" · {state.location}" if state.location else ""),
            ]
        )
        if prior is not None and state.start_ms - prior.end_ms > 500:
            lines.append(
                f"- 上一状态已移除: {_format_timestamp(prior.end_ms)}"
            )
        lines.extend(["- 文本:", f"  {state.text}", ""])
        previous[state.region_id] = state
    return "\n".join(lines).rstrip() + "\n"


def _iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000.0, tz=UTC).isoformat()


# ---------------------------------------------------------------------------
# 实时单遍
# ---------------------------------------------------------------------------


class VideoPipeline:
    """实时单遍 pipeline；调用方负责把 artifact 发布到 SegmentStore。"""

    def __init__(
        self,
        config: ResolvedConfig,
        *,
        operation_id: str,
        source: str,
        output_root: str | Path,
        owner_kind: str = "watch",
        ocr: OcrEngine | None = None,
        clock: Callable[[], float] | None = None,
        uri_prefix: str = "",
        cv2_module: Any = _AUTO_CV2,
    ) -> None:
        if owner_kind not in {"watch", "result"}:
            raise PipelineInputError(f"owner_kind 非法: {owner_kind!r}")
        self.config = config
        self.operation_id = operation_id
        self.source = source
        self.owner_kind = owner_kind
        self.output_root = Path(output_root)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.clock = clock or time.time
        self.stats = StageStats()
        self.analyzer = FrameAnalyzer(
            config, ocr=ocr, stats=self.stats, cv2_module=cv2_module
        )
        self.output = _SegmentOutput(
            config,
            operation_id=operation_id,
            source=source,
            owner_kind=owner_kind,
            output_root=self.output_root,
            clock=self.clock,
            uri_prefix=uri_prefix,
        )
        self._state: _SegmentState | None = None
        self._segment_index = 0
        self._chunk_index = 0
        self._chunk_start: int | None = None
        self._last_frame: VideoFrame | None = None
        self._last_analysis_frame: VideoFrame | None = None
        self._last_analysis_ts: int | None = None
        self._analysis_skipped = 0
        self._dropped_frames = 0
        self._finished = False
        self._cancelled = False
        self._artifacts: list[SegmentArtifact] = []
        self._orphan_audio: list[AudioBlock] = []
        self._degrade_level = 0
        self._degraded_reasons: set[str] = set()
        self._effective_fps = float(config.options.analysis_fps)
        self._effective_budget = int(config.options.frames.budget)
        self._dropped_for_overload: list[tuple[int, int]] = []

    # -- 背压 / 降级 -----------------------------------------------------

    @property
    def segment_count(self) -> int:
        return len(self._artifacts)

    @property
    def dropped_frames(self) -> int:
        return self._dropped_frames

    @property
    def effective_analysis_fps(self) -> float:
        return self._effective_fps

    @property
    def effective_frame_budget(self) -> int:
        return self._effective_budget

    @property
    def degraded_reasons(self) -> tuple[str, ...]:
        return tuple(sorted(set(self._degraded_reasons) | self.stats.degraded_reasons))

    def report_backlog(self, depth: int) -> None:
        """实时队列深度反馈：逐级降 fps / 关光流 / 关 OCR / 减代表帧。"""

        policy = self.config.policy
        if depth <= 0:
            return
        if not self.config.options.auto_degrade:
            return
        thresholds = [
            max(2, policy.max_queue_items // 4),
            max(3, policy.max_queue_items // 2),
            max(4, policy.max_queue_items),
        ]
        levels = ["analysis_fps", "flow", "ocr", "frame_budget"]
        while self._degrade_level < len(levels) and depth >= thresholds[
            min(self._degrade_level, len(thresholds) - 1)
        ]:
            level = levels[self._degrade_level]
            self._degrade_level += 1
            if level == "analysis_fps":
                self._effective_fps = max(0.5, self._effective_fps * 0.5)
                self._degraded_reasons.add("overload:analysis_fps")
            elif level == "flow":
                self.analyzer.flow_enabled = False
                self._degraded_reasons.add("overload:flow_disabled")
            elif level == "ocr":
                self.analyzer.ocr_enabled = False
                self._degraded_reasons.add("overload:ocr_disabled")
            elif level == "frame_budget":
                self._effective_budget = max(1, self._effective_budget // 2)
                self._degraded_reasons.add("overload:frame_budget")
        if self._state is not None:
            self._state.degraded |= self._degraded_reasons

    # -- 推入 -----------------------------------------------------------

    def push(self, frame: VideoFrame, *, queue_depth: int | None = None) -> list[SegmentArtifact]:
        """推入一帧；返回本次关闭并完成的 segment（通常为空）。"""

        if self._finished:
            raise PipelineError("pipeline 已 finish，不能继续 push")
        if self._cancelled:
            return []
        if queue_depth is not None:
            self.report_backlog(queue_depth)
            if queue_depth > self.config.policy.max_queue_items:
                self._dropped_frames += 1
                self._dropped_for_overload.append((frame.timestamp_ms, queue_depth))
                return []

        image = _validate_image(frame.image)
        normalized = VideoFrame(
            image=image,
            timestamp_ms=int(frame.timestamp_ms),
            wall_clock_ms=frame.wall_clock_ms,
            pts_ms=frame.pts_ms,
        )
        if self._last_frame is not None and normalized.timestamp_ms < self._last_frame.timestamp_ms:
            raise PipelineInputError(
                f"时间戳必须单调递增: {normalized.timestamp_ms} < "
                f"{self._last_frame.timestamp_ms}"
            )
        self._last_frame = normalized
        self._ensure_chunk(normalized.timestamp_ms)

        interval = 1000.0 / self._effective_fps if self._effective_fps > 0 else 0.0
        if (
            self._state is None
            or self._last_analysis_ts is None
            or normalized.timestamp_ms - self._last_analysis_ts >= interval - 1.0
        ):
            record = (
                self.analyzer.begin_segment(normalized)
                if self._state is None
                else self.analyzer.analyze(normalized)
            )
            self._last_analysis_ts = normalized.timestamp_ms
            self._last_analysis_frame = normalized
            completed: list[SegmentArtifact] = []
            if self._state is None:
                self._state = self._new_state(normalized)
                self._flush_orphan_audio(self._state)
            cut_due = bool(record.hard_cut or self._state.pending_cut)
            if cut_due and normalized.timestamp_ms - self._state.start_ms < self.config.options.segment.min_ms:
                self._state.pending_cut = True
                cut_due = False
            if cut_due:
                self._state.pending_cut = False
                artifact = self._finalize(self._state)
                if artifact is not None:
                    completed.append(artifact)
                    self._artifacts.append(artifact)
                self._state = self._new_state(normalized)
                self._flush_orphan_audio(self._state)
                record = self.analyzer.begin_segment(normalized)
            elif _activity_cut_due(
                self.config.options,
                self._state,
                record,
                normalized.timestamp_ms,
            ) or _settle_cut_due(
                self.config.options,
                self._state,
                record,
                normalized.timestamp_ms,
            ) or _soft_cut_due(
                self.config.options,
                self._state,
                record,
                normalized.timestamp_ms,
                audio_quiet=_audio_is_quiet(self._state),
            ):
                artifact = self._finalize(
                    self._state,
                    include_last=True,
                    last_frame=self._state.last_frame,
                )
                if artifact is not None:
                    completed.append(artifact)
                    self._artifacts.append(artifact)
                self._state = self._new_state(normalized)
                self._flush_orphan_audio(self._state)
                record = self.analyzer.begin_segment(normalized)
            self._state.records.append(record)
            if self._state.ocr is not None and record.text_regions:
                self._state.ocr.observe(record.timestamp_ms, record.text_regions)
            self._state.analysis_frames += 1
            if _record_visual_activity(record, self.config.options) > 0:
                self._state.visual_activity_frames += 1
            self._state.chunks.add(self._chunk_index)
            self._state.touch(normalized)
            if _record_is_change(record, self.config.options):
                self._state.has_change = True
            if _record_resets_settle(record, self.config.options):
                self._state.last_change_ms = normalized.timestamp_ms
            if self._state.pool is not None:
                self._state.pool.add(
                    normalized, record, force=len(self._state.records) == 1
                )
            return completed

        self._analysis_skipped += 1
        if self._state is not None:
            self._state.touch(normalized)
        return []

    def push_audio(self, block: AudioBlock) -> None:
        if self._finished:
            raise PipelineError("pipeline 已 finish，不能继续 push_audio")
        if self._cancelled:
            return
        if self._state is None:
            self._orphan_audio.append(block)
            if len(self._orphan_audio) > 128:
                self._orphan_audio.pop(0)
            return
        self._assign_audio(self._state, block)

    # -- 生命周期 -------------------------------------------------------

    def finish(self) -> list[SegmentArtifact]:
        if self._finished:
            return list(self._artifacts[-1:])
        self._finished = True
        completed: list[SegmentArtifact] = []
        if self._state is not None and not self._cancelled:
            # 切段与 finish 同帧时会留下 0ms 尾段；已有片段时直接丢弃这个空壳。
            if self._state.end_ms <= self._state.start_ms and self._artifacts:
                self._state = None
                return completed
            artifact = self._finalize(self._state, include_last=True)
            if artifact is not None:
                completed.append(artifact)
                self._artifacts.append(artifact)
        if not self._artifacts and self._last_frame is None and not self._cancelled:
            raise PipelineCoreError("没有有效帧，无法生成 segment")
        self._state = None
        return completed

    def cancel(self) -> None:
        """协作取消：不再发布，调用方负责清理 staging。"""

        self._cancelled = True
        self._state = None
        self._orphan_audio.clear()

    # -- 内部 -----------------------------------------------------------

    def _new_state(self, frame: VideoFrame) -> _SegmentState:
        self._segment_index += 1
        segment_id = f"seg-{max(0, frame.timestamp_ms):010d}-{self._segment_index:04d}"
        pool = _CandidatePool(
            self.config.options.frames.max_pool,
            subtitle_band=self.config.options.frames.subtitle_band,
            include_subtitle=_subtitle_selection_enabled(self.config.options),
        )
        state = _SegmentState(
            segment_id=segment_id,
            start_ms=frame.timestamp_ms,
            end_ms=frame.timestamp_ms,
            start_wall_ms=frame.wall_clock_ms,
            end_wall_ms=frame.wall_clock_ms,
            pts_start_ms=frame.pts_ms,
            pts_end_ms=frame.pts_ms,
            pool=pool,
            audio=_AcousticsAccumulator(self.config.options.acoustics),
            vad=(
                VadChunker(**vad_options(self.config), keep_samples=False)
                if self.config.options.asr.enabled
                else None
            ),
            first_frame=frame,
            last_frame=frame,
            ocr=(
                _TextStateTracker(max_regions=self.config.options.ocr.max_regions)
                if self.config.options.ocr.enabled
                and self.config.options.ocr.text_states != "off"
                else None
            ),
            degraded=set(self._degraded_reasons),
        )
        return state

    def _ensure_chunk(self, timestamp_ms: int) -> None:
        if self._chunk_start is None:
            self._chunk_start = timestamp_ms
            return
        if timestamp_ms - self._chunk_start >= self.config.options.segment.chunk_max_ms:
            if self._state is not None:
                self._state.chunks.add(self._chunk_index)
            self._chunk_index += 1
            self._chunk_start = timestamp_ms
    
    def _assign_audio(self, state: _SegmentState, block: AudioBlock) -> None:
        if state.audio is None:
            return
        if state.audio_last_end_ms is not None and block.start_ms > state.audio_last_end_ms:
            state.audio_gap_ms += block.start_ms - state.audio_last_end_ms
        state.audio.add(block)
        state.audio_last_end_ms = (
            block.end_ms if state.audio_last_end_ms is None else max(state.audio_last_end_ms, block.end_ms)
        )
        state.end_ms = max(state.end_ms, block.end_ms or block.start_ms)
        if state.end_wall_ms is None and state.start_wall_ms is not None:
            state.end_wall_ms = state.start_wall_ms + (state.end_ms - state.start_ms)
        options = self.config.options.asr
        if options.enabled and state.vad is not None:
            for chunk in state.vad.feed(block.samples, start_ms=int(block.start_ms)):
                state.asr_slots.append(
                    AsrSlot(
                        index=len(state.asr_slots),
                        start_ms=chunk.start_ms,
                        end_ms=chunk.end_ms,
                        status="pending",
                        provider=options.provider,
                        language=options.language,
                    )
                )
        elif not options.enabled:
            state.missing.add("asr_disabled")

    def _flush_orphan_audio(self, state: _SegmentState) -> None:
        remaining: list[AudioBlock] = []
        for block in self._orphan_audio:
            if (block.end_ms or block.start_ms) >= state.start_ms:
                self._assign_audio(state, block)
            else:
                remaining.append(block)
        self._orphan_audio = remaining

    def _finalize(
        self,
        state: _SegmentState,
        *,
        include_last: bool = False,
        last_frame: VideoFrame | None = None,
    ) -> SegmentArtifact | None:
        if not state.records:
            return None
        if state.vad is not None:
            for chunk in state.vad.finish():
                state.asr_slots.append(
                    AsrSlot(
                        index=len(state.asr_slots),
                        start_ms=chunk.start_ms,
                        end_ms=chunk.end_ms,
                        status="pending",
                        provider=self.config.options.asr.provider,
                        language=self.config.options.asr.language,
                    )
                )
            state.vad = None
        pool = state.pool.items if state.pool is not None else []
        final_frame = last_frame or self._last_frame
        if include_last and final_frame is not None:
            record = self._last_record(state, final_frame)
            if record is not None:
                self._flush_final_ocr(state, final_frame, record)
                if state.pool is not None:
                    state.pool.mark_last(final_frame, record)
                elif all(item.frame.timestamp_ms != final_frame.timestamp_ms for item in pool):
                    pool.append(
                        _make_candidate(
                            final_frame,
                            record,
                            subtitle_band=self.config.options.frames.subtitle_band,
                            include_subtitle=_subtitle_selection_enabled(
                                self.config.options
                            ),
                        )
                    )
        if not pool:
            if final_frame is not None:
                record = self._last_record(state, final_frame) or AnalysisRecord(
                    timestamp_ms=final_frame.timestamp_ms
                )
                self._flush_final_ocr(state, final_frame, record)
                pool = [
                    _make_candidate(
                        final_frame,
                        record,
                        subtitle_band=self.config.options.frames.subtitle_band,
                        include_subtitle=_subtitle_selection_enabled(
                            self.config.options
                        ),
                    )
                ]
        if not pool:
            raise PipelineCoreError(f"segment {state.segment_id} 没有可用代表帧")

        # 给候选补 reasons（首/尾/峰值/文本/覆盖）。
        reason_map = _record_reasons(state.records, self.config.options)
        by_ts = {item.frame.timestamp_ms: item for item in pool}
        for timestamp, reasons in reason_map.items():
            candidate = by_ts.get(timestamp)
            if candidate is not None:
                candidate.reasons = tuple(sorted(set(candidate.reasons) | reasons))
        for candidate in pool:
            if not candidate.reasons:
                if state.first_frame is not None and candidate.frame.timestamp_ms == state.start_ms:
                    candidate.reasons = ("first",)
                elif state.last_frame is not None and candidate.frame.timestamp_ms == state.end_ms:
                    candidate.reasons = ("last",)
                elif candidate.score > 0:
                    candidate.reasons = ("change",)
                else:
                    candidate.reasons = ("coverage",)
        # 与离线 A 相同：低活动静态段只留 1 帧，持续活动才用完整预算；
        # 不能把全局 budget 套到所有实时段上，否则一次转场会留下静态双帧。
        activity_ratio = _segment_visual_activity(state, self.config.options)
        sustained = (
            activity_ratio > 0
            and activity_ratio >= self.config.options.output.mixed_min_activity_ratio
        )
        if sustained:
            budget = self._effective_budget
        elif _state_has_subtitle_changes(state, self.config.options):
            # typewriter 字幕文字状态：最多到现有 budget/collage 上限。
            budget = min(
                self._effective_budget,
                max(1, int(self.config.options.collage.max_frames)),
            )
        else:
            budget = 1
        selected = select_candidates(pool, self.config.options, budget=budget)
        if not selected:
            selected = [max(pool, key=lambda item: item.score)]
        self._close_chunks(state)
        artifact = self.output.build(
            state,
            selected,
            mode="realtime",
            stats=self.stats,
            chunks=max(1, len(state.chunks) or self._chunk_index + 1),
            dropped_frames=self._dropped_frames,
            analysis_skipped=self._analysis_skipped,
            ocr_states=(
                state.ocr.finish(state.end_ms) if state.ocr is not None else ()
            ),
        )
        return artifact

    def _flush_final_ocr(
        self,
        state: _SegmentState,
        frame: VideoFrame,
        record: AnalysisRecord,
    ) -> None:
        if not self.config.options.ocr.enabled:
            return
        self.analyzer.flush_pending_ocr(frame, record)
        if state.ocr is not None and record.text_regions:
            state.ocr.observe(record.timestamp_ms, record.text_regions)

    def _last_record(self, state: _SegmentState, frame: VideoFrame) -> AnalysisRecord | None:
        if self._last_analysis_frame is not None and (
            self._last_analysis_frame.timestamp_ms == frame.timestamp_ms
        ):
            for record in reversed(state.records):
                if record.timestamp_ms == frame.timestamp_ms:
                    return record
        try:
            return self.analyzer.analyze(frame)
        except PipelineError:
            return None

    def _close_chunks(self, state: _SegmentState) -> None:
        if self._chunk_start is not None:
            state.chunks.add(self._chunk_index)
        self._chunk_start = self._last_frame.timestamp_ms if self._last_frame else None


# ---------------------------------------------------------------------------
# 离线两遍
# ---------------------------------------------------------------------------


class OfflineVideoPipeline:
    """离线两遍：分析遍定边界，原图遍取帧做质量筛选 / OCR / 拼图。"""

    def __init__(
        self,
        config: ResolvedConfig,
        *,
        operation_id: str,
        source: str,
        output_root: str | Path,
        owner_kind: str = "result",
        ocr: OcrEngine | None = None,
        clock: Callable[[], float] | None = None,
        uri_prefix: str = "",
        cv2_module: Any = _AUTO_CV2,
    ) -> None:
        if owner_kind not in {"watch", "result"}:
            raise PipelineInputError(f"owner_kind 非法: {owner_kind!r}")
        self.config = config
        self.operation_id = operation_id
        self.source = source
        self.owner_kind = owner_kind
        self.output_root = Path(output_root)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.clock = clock or time.time
        self.stats = StageStats()
        self.analyzer = FrameAnalyzer(
            config, ocr=ocr, stats=self.stats, cv2_module=cv2_module
        )
        self.output = _SegmentOutput(
            config,
            operation_id=operation_id,
            source=source,
            owner_kind=owner_kind,
            output_root=self.output_root,
            clock=self.clock,
            uri_prefix=uri_prefix,
        )
        self._states: list[_SegmentState] = []
        self._current: _SegmentState | None = None
        self._segment_index = 0
        self._chunk_index = 0
        self._chunk_start: int | None = None
        self._analysis_skipped = 0
        self._last_frame: VideoFrame | None = None
        self._last_analysis_ts: int | None = None
        self._analysis_frames = 0

    def run(
        self,
        analysis_frames: Iterable[VideoFrame],
        load_frame: Callable[[int], VideoFrame | None],
        *,
        audio_blocks: Iterable[AudioBlock] = (),
        plan_asr: bool = True,
        iter_frames: Callable[[], Iterable[VideoFrame]] | None = None,
        duration_ms: int | None = None,
    ) -> OfflineResult:
        for frame in analysis_frames:
            self._consume(frame)
        if self._current is not None:
            self._close(self._current)
        # 先补齐首尾相接的时间边界，避免 soft-cut 在 touch 触发帧前 close
        # 产生的 2857ms 段被 _merge_short_states 当成短碎片级联合并。
        self._normalize_state_boundaries(duration_ms)
        self._merge_short_states()
        self._normalize_state_boundaries(duration_ms)

        if plan_asr:
            self._assign_audio_with_slots(list(audio_blocks))
        else:
            self._assign_audio_streaming(audio_blocks)

        reason_options = self.config.options
        artifacts: list[SegmentArtifact] = []
        states = [state for state in self._states if state.records]
        frame_budgets = self._allocate_frame_budgets(states)
        frame_iterator = iter(iter_frames()) if iter_frames is not None else None
        current_frame: VideoFrame | None = None

        def load_one(timestamp: int) -> VideoFrame | None:
            nonlocal current_frame
            if frame_iterator is None:
                return load_frame(timestamp)
            while current_frame is None or current_frame.timestamp_ms < timestamp:
                try:
                    current_frame = next(frame_iterator)
                except StopIteration:
                    current_frame = None
                    break
            if current_frame is not None and current_frame.timestamp_ms == timestamp:
                return current_frame
            return load_frame(timestamp)

        try:
            for state in states:
                reason_map = _record_reasons(state.records, reason_options)
                record_by_ts = {record.timestamp_ms: record for record in state.records}
                preferred_timestamps = {
                    timestamp
                    for timestamp, reasons in reason_map.items()
                    if reasons & {"subtitle_change", "subtitle_stable"}
                }
                timestamps = _limit_candidate_timestamps(
                    reason_map,
                    max(4, min(reason_options.frames.max_pool, reason_options.frames.budget * 2)),
                    preferred=preferred_timestamps,
                )
                loaded: list[_Candidate] = []
                for timestamp in sorted(timestamps):
                    frame = load_one(timestamp)
                    if frame is None:
                        continue
                    validated = VideoFrame(
                        image=_validate_image(frame.image),
                        timestamp_ms=int(frame.timestamp_ms),
                        wall_clock_ms=frame.wall_clock_ms,
                        pts_ms=frame.pts_ms,
                    )
                    record = record_by_ts.get(timestamp) or AnalysisRecord(timestamp_ms=timestamp)
                    candidate = _make_candidate(
                        validated,
                        record,
                        subtitle_band=reason_options.frames.subtitle_band,
                        include_subtitle=_subtitle_selection_enabled(reason_options),
                    )
                    candidate.reasons = tuple(sorted(reason_map.get(timestamp, {"candidate"})))
                    loaded.append(candidate)
                if not loaded:
                    # 第二遍可能只按第一个候选时间戳定位失败；退化为按记录时间逐帧尝试。
                    for timestamp in sorted(record_by_ts):
                        frame = load_one(timestamp)
                        if frame is None:
                            continue
                        validated = VideoFrame(
                            image=_validate_image(frame.image),
                            timestamp_ms=int(frame.timestamp_ms),
                            wall_clock_ms=frame.wall_clock_ms,
                            pts_ms=frame.pts_ms,
                        )
                        candidate = _make_candidate(
                            validated,
                            record_by_ts[timestamp],
                            subtitle_band=reason_options.frames.subtitle_band,
                            include_subtitle=_subtitle_selection_enabled(
                                reason_options
                            ),
                        )
                        candidate.reasons = tuple(
                            sorted(reason_map.get(timestamp, {"candidate"}))
                        )
                        loaded.append(candidate)
                if not loaded:
                    raise PipelineCoreError(f"离线第二遍无法定位任何原图帧: {state.segment_id}")
                selected = select_candidates(
                    loaded, reason_options, budget=frame_budgets[id(state)]
                )
                if not selected:
                    selected = [max(loaded, key=lambda item: item.score)]
                artifact = self.output.build(
                    state,
                    selected,
                    mode="offline",
                    stats=self.stats,
                    chunks=max(1, len(state.chunks) or self._chunk_index + 1),
                    dropped_frames=0,
                    analysis_skipped=self._analysis_skipped,
                    ocr_states=(
                        state.ocr.finish(state.end_ms) if state.ocr is not None else ()
                    ),
                )
                artifacts.append(artifact)

            if not artifacts:
                raise PipelineCoreError("离线处理没有生成任何 segment")
        finally:
            if frame_iterator is not None and hasattr(frame_iterator, "close"):
                frame_iterator.close()
        return OfflineResult(
            artifacts=tuple(artifacts),
            stage_stats=self.stats,
            analysis_frames=self._analysis_frames,
            dropped_frames=0,
            audio_gap_ms=sum(state.audio_gap_ms for state in self._states),
        )

    def _consume(self, frame: VideoFrame) -> None:
        image = _validate_image(frame.image)
        normalized = VideoFrame(
            image=image,
            timestamp_ms=int(frame.timestamp_ms),
            wall_clock_ms=frame.wall_clock_ms,
            pts_ms=frame.pts_ms,
        )
        if self._last_frame is not None and normalized.timestamp_ms < self._last_frame.timestamp_ms:
            raise PipelineInputError("离线帧时间戳必须单调递增")
        self._last_frame = normalized
        self._ensure_chunk(normalized.timestamp_ms)
        interval = 1000.0 / self.config.options.analysis_fps
        if (
            self._current is None
            or self._last_analysis_ts is None
            or normalized.timestamp_ms - self._last_analysis_ts >= interval - 1.0
        ):
            record = (
                self.analyzer.begin_segment(normalized)
                if self._current is None
                else self.analyzer.analyze(normalized)
            )
            self._last_analysis_ts = normalized.timestamp_ms
            self._analysis_frames += 1
            if self._current is None:
                self._current = self._new_state(normalized)
            cut_due = bool(record.hard_cut or self._current.pending_cut)
            if cut_due and normalized.timestamp_ms - self._current.start_ms < self.config.options.segment.min_ms:
                self._current.pending_cut = True
                cut_due = False
            if cut_due:
                self._current.pending_cut = False
                self._close(self._current)
                self._current = self._new_state(normalized)
                record = self.analyzer.begin_segment(normalized)
            elif _activity_cut_due(
                self.config.options,
                self._current,
                record,
                normalized.timestamp_ms,
            ) or _settle_cut_due(
                self.config.options,
                self._current,
                record,
                normalized.timestamp_ms,
            ) or _soft_cut_due(
                self.config.options,
                self._current,
                record,
                normalized.timestamp_ms,
                audio_quiet=True,
            ):
                self._close(self._current)
                self._current = self._new_state(normalized)
                record = self.analyzer.begin_segment(normalized)
            self._current.records.append(record)
            if self._current.ocr is not None and record.text_regions:
                self._current.ocr.observe(record.timestamp_ms, record.text_regions)
            self._current.analysis_frames += 1
            if _record_visual_activity(record, self.config.options) > 0:
                self._current.visual_activity_frames += 1
            self._current.chunks.add(self._chunk_index)
            self._current.touch(normalized)
            if _record_is_change(record, self.config.options):
                self._current.has_change = True
            if _record_resets_settle(record, self.config.options):
                self._current.last_change_ms = normalized.timestamp_ms
        else:
            self._analysis_skipped += 1
            if self._current is not None:
                self._current.touch(normalized)

    def _new_state(self, frame: VideoFrame) -> _SegmentState:
        self._segment_index += 1
        return _SegmentState(
            segment_id=f"seg-{max(0, frame.timestamp_ms):010d}-{self._segment_index:04d}",
            start_ms=frame.timestamp_ms,
            end_ms=frame.timestamp_ms,
            start_wall_ms=frame.wall_clock_ms,
            end_wall_ms=frame.wall_clock_ms,
            pts_start_ms=frame.pts_ms,
            pts_end_ms=frame.pts_ms,
            audio=_AcousticsAccumulator(self.config.options.acoustics),
            vad=(
                VadChunker(**vad_options(self.config), keep_samples=False)
                if self.config.options.asr.enabled
                else None
            ),
            first_frame=frame,
            last_frame=frame,
            ocr=(
                _TextStateTracker(max_regions=self.config.options.ocr.max_regions)
                if self.config.options.ocr.enabled
                and self.config.options.ocr.text_states != "off"
                else None
            ),
        )

    def _ensure_chunk(self, timestamp_ms: int) -> None:
        if self._chunk_start is None:
            self._chunk_start = timestamp_ms
            return
        if timestamp_ms - self._chunk_start >= self.config.options.segment.chunk_max_ms:
            if self._current is not None:
                self._current.chunks.add(self._chunk_index)
            self._chunk_index += 1
            self._chunk_start = timestamp_ms

    def _close(self, state: _SegmentState) -> None:
        if state.records:
            if state.last_frame is not None:
                record = state.records[-1]
                if record.timestamp_ms == state.last_frame.timestamp_ms:
                    self._flush_final_ocr(state, state.last_frame, record)
            state.chunks.add(self._chunk_index)
            self._states.append(state)
        self._current = None

    def _flush_final_ocr(
        self,
        state: _SegmentState,
        frame: VideoFrame,
        record: AnalysisRecord,
    ) -> None:
        if not self.config.options.ocr.enabled:
            return
        self.analyzer.flush_pending_ocr(frame, record)
        if state.ocr is not None and record.text_regions:
            state.ocr.observe(record.timestamp_ms, record.text_regions)

    def _assign_audio_to_state(
        self, state: _SegmentState, block: AudioBlock, *, plan_slots: bool
    ) -> None:
        start = int(block.start_ms)
        end = int(block.end_ms or start)
        state.audio = state.audio or _AcousticsAccumulator(
            self.config.options.acoustics
        )
        if state.audio_last_end_ms is not None and start > state.audio_last_end_ms:
            state.audio_gap_ms += start - state.audio_last_end_ms
        state.audio.add(block)
        state.audio_last_end_ms = (
            end
            if state.audio_last_end_ms is None
            else max(state.audio_last_end_ms, end)
        )
        if plan_slots:
            state.end_ms = max(state.end_ms, end)
            self._feed_vad(state, block)
        elif not self.config.options.asr.enabled:
            state.missing.add("asr_disabled")

    def _feed_vad(self, state: _SegmentState, block: AudioBlock) -> None:
        if state.vad is None:
            return
        for chunk in state.vad.feed(block.samples, start_ms=int(block.start_ms)):
            state.asr_slots.append(
                AsrSlot(
                    index=len(state.asr_slots),
                    start_ms=chunk.start_ms,
                    end_ms=chunk.end_ms,
                    status="pending",
                    provider=self.config.options.asr.provider,
                    language=self.config.options.asr.language,
                )
            )

    def _flush_vad(self, state: _SegmentState) -> None:
        if state.vad is None:
            return
        for chunk in state.vad.finish():
            state.asr_slots.append(
                AsrSlot(
                    index=len(state.asr_slots),
                    start_ms=chunk.start_ms,
                    end_ms=chunk.end_ms,
                    status="pending",
                    provider=self.config.options.asr.provider,
                    language=self.config.options.asr.language,
                )
            )
        state.vad = None

    def _assign_audio_with_slots(self, blocks: Sequence[AudioBlock]) -> None:
        if not blocks or not self._states:
            return
        for state in self._states:
            for block in blocks:
                start = int(block.start_ms)
                end = int(block.end_ms or start)
                if end < state.start_ms or start > state.end_ms:
                    continue
                self._assign_audio_to_state(state, block, plan_slots=True)

    def _assign_audio_streaming(self, audio_blocks: Iterable[AudioBlock]) -> None:
        if not self._states:
            return
        states = self._states
        for block in audio_blocks:
            start = int(block.start_ms)
            end = int(block.end_ms or start)
            for state in states:
                if end <= state.start_ms or start >= state.end_ms:
                    continue
                clipped = _slice_audio_block(
                    block,
                    max(start, state.start_ms),
                    min(end, state.end_ms),
                )
                if clipped is not None:
                    self._assign_audio_to_state(state, clipped, plan_slots=False)

    def _merge_short_states(self) -> None:
        """把仍短于 min_ms 的离线段并入前一段，避免硬切误判残留碎片。"""

        minimum = int(self.config.options.segment.min_ms)
        if minimum <= 0 or not self._states:
            return
        merged: list[_SegmentState] = []
        for state in self._states:
            if merged and state.end_ms - state.start_ms < minimum:
                previous = merged[-1]
                previous.records.extend(state.records)
                previous.analysis_frames += state.analysis_frames
                previous.visual_activity_frames += state.visual_activity_frames
                previous.chunks.update(state.chunks)
                previous.end_ms = max(previous.end_ms, state.end_ms)
                previous.end_wall_ms = state.end_wall_ms or previous.end_wall_ms
                previous.pts_end_ms = state.pts_end_ms or previous.pts_end_ms
                previous.last_frame = state.last_frame or previous.last_frame
                previous.has_change = previous.has_change or state.has_change
                previous.last_change_ms = state.last_change_ms or previous.last_change_ms
                previous.degraded.update(state.degraded)
                previous.missing.update(state.missing)
                continue
            merged.append(state)
        self._states = merged

    def _normalize_state_boundaries(self, duration_ms: int | None) -> None:
        """离线片段首尾相接；相邻段 end 直接等于下一段 start。"""

        for current, following in zip(self._states, self._states[1:], strict=False):
            if following.start_ms > current.start_ms:
                current.end_ms = max(current.end_ms, int(following.start_ms))
        if duration_ms and self._states:
            last = self._states[-1]
            last.end_ms = max(last.end_ms, int(duration_ms))

    def _allocate_frame_budgets(
        self, states: Sequence[_SegmentState]
    ) -> dict[int, int]:
        """离线全操作共享帧预算：静止段 1 帧，动态段最多 6 帧。

        先保证每个片段至少 1 帧，再把余量按视觉活动度轮转分配给有真实画面
        变化的片段。纯字幕变化默认不增加预算；typewriter + OCR 开启时，
        字幕文字状态可额外占用预算（上限仍是 frames.budget/collage.max_frames），
        用来保留逐步出现的完整文字帧。
        """

        if not states:
            return {}
        options = self.config.options
        durations = {
            id(state): max(1, state.end_ms - state.start_ms) for state in states
        }
        span_ms = max(
            1,
            max(state.end_ms for state in states)
            - min(state.start_ms for state in states),
        )
        minute_cap = int(math.ceil(span_ms / 60_000.0 * options.frames.per_minute))
        allowed = min(
            options.frames.max_total,
            max(len(states), minute_cap, 2),
        )
        per_segment_cap = min(
            int(options.frames.budget),
            max(1, int(options.collage.max_frames)),
        )
        budgets = {id(state): 1 for state in states}
        subtitle_states = [
            state for state in states if _state_has_subtitle_changes(state, options)
        ]
        if subtitle_states:
            needed = len(states) + len(subtitle_states) * (per_segment_cap - 1)
            allowed = min(options.frames.max_total, max(allowed, needed))
        remaining = max(0, allowed - len(states))
        if remaining <= 0:
            return budgets
        for state in subtitle_states:
            if remaining <= 0:
                break
            key = id(state)
            extra = min(per_segment_cap - budgets[key], remaining)
            if extra > 0:
                budgets[key] += extra
                remaining -= extra
        if remaining <= 0:
            return budgets
        activities = {
            id(state): _segment_visual_activity(state, options) for state in states
        }
        # 与 media_kind 相同：只有持续活动达到 mixed_min_activity_ratio 才多帧；
        # 单次转场/挥手不会把静态段扩成拼图。
        min_activity = float(options.output.mixed_min_activity_ratio)
        active = [
            state
            for state in states
            if activities[id(state)] > 0 and activities[id(state)] >= min_activity
        ]
        active.sort(
            key=lambda state: (activities[id(state)], durations[id(state)]),
            reverse=True,
        )
        while remaining > 0 and active:
            progressed = False
            for state in active:
                if remaining <= 0:
                    break
                key = id(state)
                if budgets[key] >= per_segment_cap:
                    continue
                budgets[key] += 1
                remaining -= 1
                progressed = True
            if not progressed:
                break
        return budgets


__all__ = [
    "AnalysisRecord",
    "AudioBlock",
    "CollageLayout",
    "CollageLayoutError",
    "FlowUnavailableError",
    "FrameAnalyzer",
    "MotionEstimate",
    "OcrEngine",
    "OfflineResult",
    "OfflineVideoPipeline",
    "PipelineCoreError",
    "PipelineError",
    "PipelineInputError",
    "QualityScore",
    "SegmentArtifact",
    "SparseOpticalFlow",
    "StageStats",
    "TesseractOcr",
    "VideoFrame",
    "VideoPipeline",
    "plan_collage_layout",
    "select_candidates",
]
