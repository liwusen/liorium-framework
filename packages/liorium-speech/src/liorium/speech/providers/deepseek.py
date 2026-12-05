"""DeepSeek TTS provider：``POST /tools/tts``，整段返回 WAV 或裸 PCM。

服务端边合成边返回；若音频开始返回后失败，响应会中途断开，按整体失败处理。
"""

from __future__ import annotations

import logging

from ..config import DeepSeekTtsConfig, SpeechConfig
from ..errors import SpeechNetworkError
from ..types import AudioResult
from . import base

log = logging.getLogger("liorium.speech.providers.deepseek")

DEFAULT_VOICE_ID = "stella"


class DeepSeekTtsProvider:
    """DeepSeek 整段语音合成。"""

    name = "deepseek"

    def __init__(self, cfg: DeepSeekTtsConfig, *, speech: SpeechConfig) -> None:
        self.cfg = cfg
        self.speech = speech

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult:
        payload = base.require_text(text)
        api_key = base.require_value(
            self.cfg.api_key, field="DeepSeek API Key（tts.deepseek.api_key）"
        )
        url = base.join_url(self.cfg.base_url, "/tools/tts")
        fmt = self.cfg.format.strip().lower() or "wav"
        body = {
            "text": payload,
            "voice_id": self.cfg.voice_id.strip() or DEFAULT_VOICE_ID,
            "format": fmt,
            "filter_markdown": bool(self.cfg.filter_markdown),
        }

        async def synthesize_once():
            resp = await base.http_post(
                url,
                label="DeepSeek TTS",
                json=body,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=self.cfg.timeout_seconds,
            )
            base.check_response(resp, label="DeepSeek TTS")
            return resp

        resp = await base.with_rate_limit_retry(synthesize_once, label="DeepSeek TTS")
        if not resp.content:
            raise SpeechNetworkError("DeepSeek TTS 返回空音频")
        return resp.content, base.response_mime(resp, base.audio_mime(fmt))


__all__ = ["DEFAULT_VOICE_ID", "DeepSeekTtsProvider"]
