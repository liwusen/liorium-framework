"""TTS provider 工厂与统一入口。

按 ``config.tts.provider`` 惰性分派；``gpt-sovits`` 的模块由可选安装提供，
导入失败时转换成可读的 :class:`SpeechUnavailableError`。
"""

from __future__ import annotations

import logging

from ..config import SpeechConfig, load_config
from ..errors import SpeechConfigError, SpeechUnavailableError
from ..types import AudioResult
from .base import TTSProvider
from .cloud import CloudTtsProvider
from .deepseek import DeepSeekTtsProvider
from .edge import EdgeProvider
from .mimo import MiMoProvider
from .openai import OpenAIProvider

log = logging.getLogger("liorium.speech.providers")


def get_tts(name: str, config: SpeechConfig | None = None) -> TTSProvider:
    """按名字构造 provider 实例。"""
    speech = config if config is not None else load_config()
    provider = str(name or "").strip().lower()

    if provider == "gpt-sovits":
        try:
            from .gpt_sovits import GptSovitsProvider
        except ImportError as exc:
            raise SpeechUnavailableError(
                "GPT-SoVITS provider 不可用（模块缺失或可选依赖未安装）: " + str(exc)
            ) from exc
        return GptSovitsProvider(speech.tts.gpt_sovits, speech=speech)
    if provider == "edge":
        return EdgeProvider(speech.tts.edge, speech=speech)
    if provider == "openai":
        return OpenAIProvider(speech.tts.openai, speech=speech)
    if provider == "mimo":
        return MiMoProvider(speech.tts.mimo, speech=speech)
    if provider == "deepseek":
        return DeepSeekTtsProvider(speech.tts.deepseek, speech=speech)
    if provider == "faustbot_cloud":
        return CloudTtsProvider(speech.tts.faustbot_cloud, speech=speech)
    raise SpeechConfigError(f"未知 TTS provider: {name!r}")


async def synthesize(
    text: str,
    lang: str | None = None,
    *,
    config: SpeechConfig | None = None,
) -> AudioResult:
    """按配置合成语音；``lang`` 缺省时回落到 ``tts.gpt_sovits.prompt_language``。"""
    speech = config if config is not None else load_config()
    resolved_lang = str(lang or speech.tts.gpt_sovits.prompt_language or "zh").strip()
    provider = get_tts(speech.tts.provider, speech)
    log.debug(
        "TTS provider=%s lang=%s chars=%d", provider.name, resolved_lang, len(str(text or ""))
    )
    return await provider.synthesize(text, resolved_lang)


__all__ = ["AudioResult", "TTSProvider", "get_tts", "synthesize"]
