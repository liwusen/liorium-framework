"""OpenAI 兼容 TTS provider：``POST /audio/speech``。"""

from __future__ import annotations

import logging

from ..config import OpenAITtsConfig, SpeechConfig
from ..types import AudioResult
from . import base

log = logging.getLogger("liorium.speech.providers.openai")


class OpenAIProvider:
    """OpenAI（及兼容端点）语音合成。"""

    name = "openai"

    def __init__(self, cfg: OpenAITtsConfig, *, speech: SpeechConfig) -> None:
        self.cfg = cfg
        self.speech = speech

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult:
        payload = base.require_text(text)
        api_key = base.require_value(
            self.cfg.api_key, field="OpenAI TTS API Key（tts.openai.api_key）"
        )
        url = base.join_url(self.cfg.base_url, "/audio/speech")
        body = {
            "model": self.cfg.model,
            "input": payload,
            "voice": self.cfg.voice,
            "response_format": self.cfg.format,
        }

        async def synthesize_once():
            resp = await base.http_post(
                url,
                label="OpenAI TTS",
                json=body,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            base.check_response(resp, label="OpenAI TTS")
            return resp

        resp = await base.with_rate_limit_retry(synthesize_once, label="OpenAI TTS")
        return resp.content, base.response_mime(resp, base.audio_mime(self.cfg.format))


__all__ = ["OpenAIProvider"]
