"""ASR 统一入口：本地 Processor（funasr/whisper）与远端 HTTP 分派。"""

from __future__ import annotations

import logging
from typing import Any

from ..config import ASR_PROVIDERS, AsrConfig, SpeechConfig, load_config
from ..errors import SpeechConfigError, SpeechUnavailableError
from ..types import Transcript, TranscriptSegment
from .remote import transcribe_cloud, transcribe_deepseek, transcribe_mimo, transcribe_openai

log = logging.getLogger("liorium.speech.asr")

__all__ = ["Transcript", "TranscriptSegment", "register_asr_processor", "transcribe"]

_LOCAL_PROVIDERS = frozenset({"funasr", "whisper"})


def _local_config(asr: AsrConfig, engine: str) -> dict[str, str]:
    """本地 ASR Processor 的扁平配置（计划 §5.5 的 setup 字段）。"""
    if engine == "funasr":
        section = asr.funasr
        return {
            "engine": engine,
            "model": section.model,
            "device": section.device,
            "language": "",
            "initial_prompt": "",
        }
    section = asr.whisper
    return {
        "engine": engine,
        "model": section.model,
        "device": section.device,
        "language": section.language,
        "initial_prompt": section.initial_prompt,
    }


async def transcribe(
    audio: bytes,
    *,
    filename: str,
    mime: str,
    config: SpeechConfig | None = None,
    provider: str | None = None,
) -> Transcript:
    """转写音频；``provider`` 显式指定本次 Provider，缺省读 ``config.asr.provider``。

    空白语音返回 ``Transcript(text="")``；显式空/未知 Provider 抛 ``SpeechConfigError``，
    且不会修改 ``config``。
    """
    if not isinstance(audio, (bytes, bytearray)) or not bytes(audio):
        raise SpeechConfigError("ASR 音频不能为空")
    payload = bytes(audio)
    safe_name = str(filename or "audio.wav")
    safe_mime = str(mime or "audio/wav")
    speech = config if config is not None else load_config()
    if provider is None:
        selected = speech.asr.provider
    else:
        selected = str(provider).strip().lower()
        if selected not in ASR_PROVIDERS:
            raise SpeechConfigError(f"不支持的 ASR provider: {provider!r}")
    log.debug("ASR provider=%s bytes=%d mime=%s", selected, len(payload), safe_mime)

    if selected in _LOCAL_PROVIDERS:
        try:
            from . import local as local_module
        except ImportError as exc:
            raise SpeechUnavailableError(
                "本地 ASR 不可用：liorium.speech.asr.local 缺失或依赖未安装"
            ) from exc
        transcribe_local = getattr(local_module, "transcribe_local", None)
        if transcribe_local is None:
            raise SpeechUnavailableError("本地 ASR 模块缺少 transcribe_local")
        return await transcribe_local(
            payload,
            filename=safe_name,
            mime=safe_mime,
            config=_local_config(speech.asr, selected),
        )
    if selected == "openai":
        return await transcribe_openai(
            payload, filename=safe_name, mime=safe_mime, cfg=speech.asr.openai
        )
    if selected == "mimo":
        return await transcribe_mimo(
            payload, filename=safe_name, mime=safe_mime, cfg=speech.asr.mimo
        )
    if selected == "deepseek":
        return await transcribe_deepseek(
            payload, filename=safe_name, mime=safe_mime, cfg=speech.asr.deepseek
        )
    if selected == "faustbot_cloud":
        return await transcribe_cloud(
            payload, filename=safe_name, mime=safe_mime, cfg=speech.asr.faustbot_cloud
        )
    raise SpeechConfigError(f"未知 ASR provider: {selected!r}")


def register_asr_processor() -> Any:
    """把本地 ASR Processor 注册到 liorium-processor（惰性导入）。"""
    try:
        from . import local as local_module
    except ImportError as exc:
        raise SpeechUnavailableError(
            "本地 ASR 不可用：liorium.speech.asr.local 缺失或依赖未安装"
        ) from exc
    register = getattr(local_module, "register_asr_processor", None)
    if register is None:
        raise SpeechUnavailableError("本地 ASR 模块缺少 register_asr_processor")
    return register()
