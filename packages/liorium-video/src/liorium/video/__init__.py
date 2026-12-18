"""``liorium.video`` —— 实时视频流观看（watch）与有限视频处理（process）。

对外暴露两个稳定面：

- ``StreamRealm`` / ``StreamAPI``：Agent 通过 ``execute`` 的 ``stream`` 模块调用，
  结果通过只读 ``stream://`` 用 ``read`` 查看；
- P3 的纯算法与磁盘存储：配置、模型、``SegmentStore``、pipeline。重计算全部在
  受管 ``VIDEO`` Processor 子进程，本包不把图片 bytes 写进 VFS / OutputStore。
"""

from __future__ import annotations

import importlib

__version__ = "1.0.0-rc.1"

from .config import (
    CONFIG_VERSION,
    PIPELINE_VERSION,
    PROCESSING_VERSION,
    PROFILE_NAMES,
    HostPolicy,
    ResolvedConfig,
    VideoConfigError,
    profile_defaults,
    profiles,
    resolve_config,
)
from .models import (
    AcousticEvent,
    AcousticsSummary,
    AsrSegment,
    AsrSlot,
    AudioBlockRef,
    DropStats,
    FrameEntry,
    ImageEntry,
    OcrLine,
    OcrTextState,
    ProcessingMeta,
    ProcessManifest,
    ProcessResult,
    SegmentMetadata,
    SegmentRef,
    Timeline,
    WatchStatus,
)
from .pipeline import (
    AnalysisRecord,
    AudioBlock,
    CollageLayout,
    CollageLayoutError,
    FlowUnavailableError,
    FrameAnalyzer,
    MotionEstimate,
    OcrEngine,
    OfflineResult,
    OfflineVideoPipeline,
    PipelineCoreError,
    PipelineError,
    PipelineInputError,
    QualityScore,
    SegmentArtifact,
    SparseOpticalFlow,
    StageStats,
    TesseractOcr,
    VideoFrame,
    VideoPipeline,
    plan_collage_layout,
    select_candidates,
)
from .store import (
    CleanupReport,
    DeletedSegment,
    InvalidMetadataError,
    SegmentExistsError,
    SegmentNotFoundError,
    SegmentStore,
    StoredSegment,
    StoreError,
    UnsafePathError,
)

# P4 的 realm / api / processor 惰性导入：P3 的算法与存储测试不依赖这些模块，
# 也避免 import liorium.video 时把 langchain / Processor 运行时全部拉进来。
_P4_EXPORTS: dict[str, str] = {
    "DOCS_PREFIX": ".realm",
    "DOC_URI": ".realm",
    "MOUNT_PREFIX": ".realm",
    "STREAM_REALM_ID": ".realm",
    "StreamAPI": ".api",
    "StreamDuplicateWatchError": ".realm",
    "StreamNotFoundError": ".realm",
    "StreamRealm": ".realm",
    "StreamRealmError": ".realm",
    "StreamUsageError": ".realm",
    "VideoProcessor": ".processor",
    "register_video_processor": ".processor",
}


def __getattr__(name: str):
    module_name = _P4_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value

__all__ = [
    "CONFIG_VERSION",
    "DOCS_PREFIX",
    "DOC_URI",
    "MOUNT_PREFIX",
    "PIPELINE_VERSION",
    "PROCESSING_VERSION",
    "PROFILE_NAMES",
    "STREAM_REALM_ID",
    "AcousticEvent",
    "AcousticsSummary",
    "AnalysisRecord",
    "AsrSegment",
    "AsrSlot",
    "AudioBlock",
    "AudioBlockRef",
    "CleanupReport",
    "CollageLayout",
    "CollageLayoutError",
    "DeletedSegment",
    "DropStats",
    "FlowUnavailableError",
    "FrameAnalyzer",
    "FrameEntry",
    "HostPolicy",
    "ImageEntry",
    "InvalidMetadataError",
    "MotionEstimate",
    "OcrEngine",
    "OcrLine",
    "OcrTextState",
    "OfflineResult",
    "OfflineVideoPipeline",
    "PipelineCoreError",
    "PipelineError",
    "PipelineInputError",
    "ProcessManifest",
    "ProcessResult",
    "ProcessingMeta",
    "QualityScore",
    "ResolvedConfig",
    "SegmentArtifact",
    "SegmentExistsError",
    "SegmentMetadata",
    "SegmentNotFoundError",
    "SegmentRef",
    "SegmentStore",
    "SparseOpticalFlow",
    "StageStats",
    "StoreError",
    "StoredSegment",
    "StreamAPI",
    "StreamDuplicateWatchError",
    "StreamNotFoundError",
    "StreamRealm",
    "StreamRealmError",
    "StreamUsageError",
    "TesseractOcr",
    "Timeline",
    "UnsafePathError",
    "VideoConfigError",
    "VideoFrame",
    "VideoPipeline",
    "VideoProcessor",
    "WatchStatus",
    "__version__",
    "plan_collage_layout",
    "profile_defaults",
    "profiles",
    "register_video_processor",
    "resolve_config",
    "select_candidates",
]
