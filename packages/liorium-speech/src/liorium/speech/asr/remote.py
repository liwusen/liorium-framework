"""远端 ASR provider：OpenAI 兼容、MiMo、DeepSeek、FaustBot Cloud（主进程 HTTP）。"""

from __future__ import annotations

import base64
import logging
from collections.abc import Mapping
from typing import Any

from ..config import CloudAsrConfig, DeepSeekAsrConfig, MiMoAsrConfig, OpenAIAsrConfig
from ..errors import SpeechConfigError, SpeechNetworkError
from ..providers import base
from ..types import Transcript, TranscriptSegment
from ._segments import seconds_to_ms

log = logging.getLogger("liorium.speech.asr.remote")

#: DeepSeek ASR 的 multipart 文件上限（8 MiB）。
DEEPSEEK_ASR_MAX_BYTES = 8 * 1024 * 1024


def _openai_segments(
    payload: Mapping[str, Any],
) -> tuple[TranscriptSegment, ...] | None:
    """OpenAI ``verbose_json`` 的 ``segments[*].start/end``（秒）→ 毫秒。"""
    native = payload.get("segments")
    if native is None:
        return None
    if not isinstance(native, (list, tuple)):
        raise SpeechNetworkError(
            f"OpenAI ASR segments 必须是列表: {type(native).__name__}"
        )
    segments: list[TranscriptSegment] = []
    for index, item in enumerate(native):
        if not isinstance(item, Mapping):
            raise SpeechNetworkError(f"OpenAI ASR segments[{index}] 必须是对象: {item!r}")
        text = item.get("text")
        if not isinstance(text, str):
            raise SpeechNetworkError(
                f"OpenAI ASR segments[{index}].text 必须是 str: {text!r}"
            )
        try:
            segments.append(
                TranscriptSegment(
                    start_ms=seconds_to_ms(
                        item.get("start"), f"OpenAI ASR segments[{index}].start"
                    ),
                    end_ms=seconds_to_ms(
                        item.get("end"), f"OpenAI ASR segments[{index}].end"
                    ),
                    text=text,
                )
            )
        except ValueError as exc:
            raise SpeechNetworkError(f"OpenAI ASR 句段时间戳无效: {exc}") from exc
    return tuple(segments)


async def transcribe_openai(
    audio: bytes,
    *,
    filename: str,
    mime: str,
    cfg: OpenAIAsrConfig,
) -> Transcript:
    """``POST {base_url}/audio/transcriptions``（multipart）。"""
    api_key = base.require_value(cfg.api_key, field="OpenAI ASR API Key（asr.openai.api_key）")
    url = base.join_url(cfg.base_url, "/audio/transcriptions")
    response_format = str(cfg.response_format or "").strip().lower() or "json"
    data: dict[str, str] = {"model": cfg.model, "response_format": response_format}
    if cfg.language.strip():
        data["language"] = cfg.language.strip()

    async def transcribe_once():
        resp = await base.http_post(
            url,
            label="OpenAI ASR",
            data=data,
            files={"file": (filename, audio, mime)},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        base.check_response(resp, label="OpenAI ASR")
        return resp

    resp = await base.with_rate_limit_retry(transcribe_once, label="OpenAI ASR")
    if not resp.content or not resp.text.strip():
        return Transcript(text="")
    try:
        payload = resp.json()
    except ValueError:
        return Transcript(text=resp.text.strip(), raw=resp.text)
    if isinstance(payload, dict):
        language = str(payload.get("language") or cfg.language or "").strip() or None
        segments = (
            _openai_segments(payload) if response_format == "verbose_json" else None
        )
        return Transcript(
            text=str(payload.get("text") or "").strip(),
            language=language,
            raw=payload,
            segments=segments,
        )
    return Transcript(text=str(payload).strip(), raw=payload)


async def transcribe_mimo(
    audio: bytes,
    *,
    filename: str,
    mime: str,
    cfg: MiMoAsrConfig,
) -> Transcript:
    """``POST {base_url}/chat/completions``，音频以 data URI 传入。"""
    api_key = base.require_value(cfg.api_key, field="MiMo API Key（asr.mimo.api_key）")
    url = base.join_url(cfg.base_url, "/chat/completions")
    mime_lower = (mime or "audio/wav").lower()
    is_mp3 = "mpeg" in mime_lower or "mp3" in mime_lower
    fmt = "mp3" if is_mp3 else "wav"
    inner_mime = "audio/mpeg" if is_mp3 else "audio/wav"
    data_uri = f"data:{inner_mime};base64,{base64.b64encode(audio).decode('ascii')}"
    body = {
        "model": cfg.model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": data_uri, "format": fmt},
                    }
                ],
            }
        ],
        "asr_options": {"language": cfg.language.strip() or "auto"},
    }

    async def transcribe_once():
        resp = await base.http_post(
            url,
            label="MiMo ASR",
            json=body,
            headers={"api-key": api_key, "Content-Type": "application/json"},
        )
        base.check_response(resp, label="MiMo ASR")
        return resp

    resp = await base.with_rate_limit_retry(transcribe_once, label="MiMo ASR")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SpeechNetworkError(f"MiMo ASR 响应不是 JSON: {base.snippet(resp.text)}") from exc
    try:
        text = str(payload["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError) as exc:
        raise SpeechNetworkError("MiMo ASR 响应缺少 choices[0].message.content") from exc
    language = cfg.language.strip()
    return Transcript(
        text=text.strip(),
        language=None if language in {"", "auto"} else language,
        raw=payload,
    )


async def transcribe_deepseek(
    audio: bytes,
    *,
    filename: str,
    mime: str,
    cfg: DeepSeekAsrConfig,
) -> Transcript:
    """``POST {base_url}/tools/asr``（multipart，语种自动识别）。"""
    api_key = base.require_value(
        cfg.api_key, field="DeepSeek API Key（asr.deepseek.api_key）"
    )
    if len(audio) > DEEPSEEK_ASR_MAX_BYTES:
        raise SpeechConfigError(
            f"DeepSeek ASR 音频超过 8 MiB 上限: {len(audio)} 字节"
        )
    url = base.join_url(cfg.base_url, "/tools/asr")

    async def transcribe_once():
        resp = await base.http_post(
            url,
            label="DeepSeek ASR",
            files={"file": (filename, audio, mime)},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=cfg.timeout_seconds,
        )
        base.check_response(resp, label="DeepSeek ASR")
        return resp

    resp = await base.with_rate_limit_retry(transcribe_once, label="DeepSeek ASR")
    if not resp.content or not resp.text.strip():
        return Transcript(text="")
    try:
        payload: Any = resp.json()
    except ValueError as exc:
        raise SpeechNetworkError(
            f"DeepSeek ASR 返回非 JSON: {base.snippet(resp.text)}"
        ) from exc
    if not isinstance(payload, dict):
        return Transcript(text=str(payload).strip(), raw=payload)
    return Transcript(text=str(payload.get("text") or "").strip(), raw=payload)


async def transcribe_cloud(
    audio: bytes,
    *,
    filename: str,
    mime: str,
    cfg: CloudAsrConfig,
) -> Transcript:
    """``POST {base_url}/v1/asr``，服务密钥走 Bearer。"""
    base_url = base.require_value(
        cfg.base_url, field="FaustBot Cloud Base URL（asr.faustbot_cloud.base_url）"
    ).rstrip("/")
    service_key = base.require_value(
        cfg.service_key, field="FaustBot Cloud 服务密钥（asr.faustbot_cloud.service_key）"
    )

    async def transcribe_once():
        resp = await base.http_post(
            f"{base_url}/v1/asr",
            label="FaustBot Cloud ASR",
            files={"file": (filename, audio, mime)},
            headers={"Authorization": f"Bearer {service_key}"},
            timeout=cfg.timeout_seconds,
        )
        base.check_response(resp, label="FaustBot Cloud ASR")
        return resp

    resp = await base.with_rate_limit_retry(transcribe_once, label="FaustBot Cloud ASR")
    if not resp.content or not resp.text.strip():
        return Transcript(text="")
    try:
        payload: Any = resp.json()
    except ValueError as exc:
        raise SpeechNetworkError(
            f"FaustBot Cloud ASR 返回非 JSON: {base.snippet(resp.text)}"
        ) from exc
    if not isinstance(payload, dict):
        return Transcript(text=str(payload).strip(), raw=payload)
    language = str(payload.get("language") or "").strip() or None
    return Transcript(text=str(payload.get("text") or "").strip(), language=language, raw=payload)


__all__ = ["transcribe_cloud", "transcribe_deepseek", "transcribe_mimo", "transcribe_openai"]
