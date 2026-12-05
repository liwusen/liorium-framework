"""小米 MiMo TTS provider：``POST /chat/completions``，音频以 base64 返回。"""

from __future__ import annotations

import base64
import binascii
import logging
from pathlib import Path
from typing import Any

from ..config import MiMoTtsConfig, SpeechConfig
from ..errors import SpeechConfigError, SpeechNetworkError
from ..types import AudioResult
from . import base

log = logging.getLogger("liorium.speech.providers.mimo")

VOICE_CLONE_MODEL = "mimo-v2.5-tts-voiceclone"
_MAX_REFER_BYTES = 10 * 1024 * 1024
_REFER_MIME = {".mp3": "audio/mpeg", ".mpeg": "audio/mpeg", ".wav": "audio/wav"}


def _resolve_path(value: str) -> Path:
    path = Path(str(value or "").strip()).expanduser()
    if not path.is_absolute():
        from ..config import config_path

        path = config_path().parent / path
    return path


def _sample_data_uri(value: str) -> str:
    """读取克隆参考音并编码成 data URI（仅 mp3/wav，≤10MB）。"""
    path = _resolve_path(value)
    if not path.exists():
        raise SpeechConfigError(f"MiMo 克隆参考音不存在: {path}")
    mime = _REFER_MIME.get(path.suffix.lower())
    if mime is None:
        raise SpeechConfigError(f"MiMo 克隆参考音仅支持 mp3/wav: {path.name}")
    raw = path.read_bytes()
    if len(raw) > _MAX_REFER_BYTES:
        raise SpeechConfigError(f"MiMo 克隆参考音超过 10MB 上限: {path.name}")
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}"


class MiMoProvider:
    """MiMo 开放平台 TTS（chat/completions 风格，音频在 message.audio.data）。"""

    name = "mimo"

    def __init__(self, cfg: MiMoTtsConfig, *, speech: SpeechConfig) -> None:
        self.cfg = cfg
        self.speech = speech

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult:
        payload_text = base.require_text(text)
        api_key = base.require_value(self.cfg.api_key, field="MiMo API Key（tts.mimo.api_key）")
        url = base.join_url(self.cfg.base_url, "/chat/completions")

        fmt = self.cfg.format.strip().lower() or "wav"
        audio_cfg: dict[str, Any] = {"format": fmt}
        model = self.cfg.model.strip() or "mimo-v2.5-tts"
        if self.cfg.refer_wav.strip():
            audio_cfg["voice"] = _sample_data_uri(self.cfg.refer_wav)
            model = VOICE_CLONE_MODEL
        elif self.cfg.voice.strip():
            audio_cfg["voice"] = self.cfg.voice.strip()

        body = {
            "model": model,
            "messages": [{"role": "assistant", "content": payload_text}],
            "audio": audio_cfg,
        }

        async def synthesize_once():
            resp = await base.http_post(
                url,
                label="MiMo TTS",
                json=body,
                headers={"api-key": api_key, "Content-Type": "application/json"},
            )
            base.check_response(resp, label="MiMo TTS")
            return resp

        resp = await base.with_rate_limit_retry(synthesize_once, label="MiMo TTS")
        encoded = _extract_audio_data(resp, label="MiMo TTS")
        try:
            audio = base64.b64decode(encoded, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise SpeechNetworkError(f"MiMo TTS 音频 base64 解码失败: {exc}") from exc
        if not audio:
            raise SpeechNetworkError("MiMo TTS 返回空音频")
        return audio, base.audio_mime(fmt)


def _extract_audio_data(resp: Any, *, label: str) -> str:
    try:
        data = resp.json()
    except ValueError as exc:
        raise SpeechNetworkError(f"{label} 响应不是 JSON: {base.snippet(resp.text)}") from exc
    try:
        encoded = data["choices"][0]["message"]["audio"]["data"]
    except (KeyError, IndexError, TypeError) as exc:
        raise SpeechNetworkError(f"{label} 响应缺少 choices[0].message.audio.data") from exc
    if not isinstance(encoded, str) or not encoded.strip():
        raise SpeechNetworkError(f"{label} 返回空音频数据")
    return encoded


__all__ = ["MiMoProvider", "VOICE_CLONE_MODEL"]
