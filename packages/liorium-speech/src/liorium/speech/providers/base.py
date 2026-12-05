"""TTS provider 公共基元：接口、HTTP 封装、429 重试与错误规范化。

所有 provider 都在主进程调用 HTTP；不注册 Processor。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

import httpx

from ..errors import SpeechConfigError, SpeechNetworkError, SpeechRateLimitError
from ..types import AudioResult

log = logging.getLogger("liorium.speech.providers")

#: 429 最多重试次数（不含首次请求）。
MAX_RETRIES = 3
#: 指数退避基准：0.5s、1.0s、2.0s。
RETRY_BASE_DELAY = 0.5
#: 单次 HTTP 请求默认超时（秒）。
REQUEST_TIMEOUT = 120.0
#: 错误消息里保留的响应片段长度。
SNIPPET_LIMIT = 200

#: 便于测试 monkeypatch 的 sleep 句柄。
_sleep = asyncio.sleep

T = TypeVar("T")


class TTSProvider(Protocol):
    """TTS provider 协议。"""

    name: str

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult: ...


def require_text(text: str) -> str:
    """去掉首尾空白；空文本属于用法错误。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        raise SpeechConfigError("TTS 文本不能为空")
    return cleaned


def require_value(value: str, *, field: str) -> str:
    """必填配置项检查（消息只写字段名，不含密钥值）。"""
    cleaned = str(value or "").strip()
    if not cleaned:
        raise SpeechConfigError(f"未配置 {field}")
    return cleaned


def join_url(base_url: str, path: str) -> str:
    """把 ``/audio/speech`` 这类路径拼到 base_url 上（已含后缀时原样返回）。"""
    base = require_value(base_url, field="API Base URL")
    if base.endswith(path):
        return base
    return base.rstrip("/") + path


def snippet(text: Any, limit: int = SNIPPET_LIMIT) -> str:
    """压缩空白并截断响应片段，避免错误消息过长。"""
    cleaned = " ".join(str(text or "").split())
    return cleaned[:limit]


def check_response(resp: httpx.Response, *, label: str) -> None:
    """把 429 / 非 2xx 映射成统一错误。"""
    if resp.status_code == 429:
        raise SpeechRateLimitError(f"{label} 限流(429): {snippet(resp.text)}")
    if not 200 <= resp.status_code < 300:
        raise SpeechNetworkError(f"{label} HTTP {resp.status_code}: {snippet(resp.text)}")


AUDIO_MIME_BY_FORMAT: dict[str, str] = {
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "wav": "audio/wav",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "aac": "audio/aac",
    "pcm": "audio/pcm",
}


def audio_mime(fmt: str) -> str:
    """按响应格式取 MIME，未知格式回退 ``audio/<fmt>``。"""
    key = str(fmt or "").strip().lower()
    return AUDIO_MIME_BY_FORMAT.get(key, f"audio/{key or 'octet-stream'}")


def response_mime(resp: httpx.Response, default_mime: str) -> str:
    """优先使用响应的 ``Content-Type``（仅当它确实是音频类型）。"""
    header = str(resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if header.startswith("audio/"):
        return header
    return default_mime


async def with_rate_limit_retry(
    operation: Callable[[], Awaitable[T]],
    *,
    label: str,
    max_retries: int = MAX_RETRIES,
) -> T:
    """执行 operation；仅对 429 做指数退避重试，耗尽后抛 :class:`SpeechRateLimitError`。"""
    attempt = 0
    while True:
        try:
            return await operation()
        except SpeechRateLimitError as exc:
            if attempt >= max_retries:
                raise SpeechRateLimitError(f"{label} 限流：重试 {max_retries} 次仍失败") from exc
            delay = RETRY_BASE_DELAY * (2**attempt)
            attempt += 1
            log.warning("%s 触发限流(429)，%.1fs 后重试（第 %d/%d 次）", label, delay, attempt, max_retries)
            await _sleep(delay)


async def http_post(
    url: str,
    *,
    label: str,
    json: Any = None,
    data: Any = None,
    files: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
) -> httpx.Response:
    """POST 请求；网络层失败统一映射为 :class:`SpeechNetworkError`。"""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(url, json=json, data=data, files=files, headers=headers)
    except httpx.HTTPError as exc:
        raise SpeechNetworkError(f"{label} 网络请求失败: {exc}") from exc


async def http_get(
    url: str,
    *,
    label: str,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
) -> httpx.Response:
    """GET 请求；网络层失败统一映射为 :class:`SpeechNetworkError`。"""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise SpeechNetworkError(f"{label} 网络请求失败: {exc}") from exc


__all__ = [
    "AUDIO_MIME_BY_FORMAT",
    "MAX_RETRIES",
    "REQUEST_TIMEOUT",
    "RETRY_BASE_DELAY",
    "TTSProvider",
    "audio_mime",
    "check_response",
    "http_get",
    "http_post",
    "join_url",
    "require_text",
    "require_value",
    "response_mime",
    "snippet",
    "with_rate_limit_retry",
]
