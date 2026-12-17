"""Liorium 语音：TTS/ASR 统一接口、配置与 GPT-SoVITS 管理。

顶层只导出稳定 API；可选依赖（edge-tts、本地 ASR）在 provider 内部惰性导入，
``import liorium.speech`` 不要求它们存在。
"""

from __future__ import annotations

from .asr import register_asr_processor, transcribe
from .config import config_path, load_config, save_config
from .errors import (
    SpeechConfigError,
    SpeechError,
    SpeechNetworkError,
    SpeechRateLimitError,
    SpeechUnavailableError,
)
from .providers import get_tts, synthesize
from .types import AudioResult, Transcript, TranscriptSegment

__all__ = [
    "AudioResult",
    "SpeechConfigError",
    "SpeechError",
    "SpeechNetworkError",
    "SpeechRateLimitError",
    "SpeechUnavailableError",
    "Transcript",
    "TranscriptSegment",
    "config_path",
    "get_tts",
    "load_config",
    "register_asr_processor",
    "save_config",
    "synthesize",
    "transcribe",
]
