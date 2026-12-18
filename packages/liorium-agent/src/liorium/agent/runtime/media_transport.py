"""Provider 媒体 Files API 适配：同一媒体只上传一次，请求里只放引用。

支持范围（由各 provider 的实际 API 决定，按模态独立判断）：

- OpenAI Responses：``files.create(..., purpose="vision")`` → ``input_image.file_id``（仅图片）
- Anthropic Messages：``files.upload()`` → ``image.source.file_id``（仅图片）
- Google Gemini：``client.aio.files.upload()`` → ``file_data.file_uri``（图片/视频/音频）
- OpenAI Chat Completions：没有 Files API，返回 ``None`` 走 inline
- 未知 / 兼容网关：返回 ``None`` 走 inline

缓存只保存 ``(namespace, kind, mime, sha256) -> file_id/uri``，绝不保存媒体 bytes；
缓存按 provider namespace 隔离，避免把 A 网关的 file_id 发给 B，也避免同字节
跨模态 / 跨 MIME 串用。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from liorium.core.log import get_logger
from liorium.core.media import MediaKind, extension_for_mime, normalize_mime

from ..spec import MediaOptions

log = get_logger("liorium.agent.media")

_OPENAI_PURPOSES = ("vision", "user_data")
_ANTHROPIC_TTL_SECONDS = 7 * 24 * 3600
_GEMINI_TTL_SECONDS = 47 * 3600
_OPENAI_CACHE_TTL_SECONDS = 7 * 24 * 3600
_GEMINI_ACTIVE_TIMEOUT_SECONDS = 60.0
_GEMINI_POLL_INTERVAL_SECONDS = 1.0


def _extension(mime: str) -> str:
    return extension_for_mime(mime)


def _file_state(file: Any) -> str:
    state = getattr(file, "state", "")
    name = getattr(state, "name", None) or getattr(state, "value", None) or state
    return str(name or "").rsplit(".", 1)[-1].upper()


@dataclass(slots=True)
class _CacheEntry:
    value: str
    expires_at: float


class _FileCache:
    """``(kind, mime, sha256) -> provider file id`` 的磁盘缓存；只存 id，不存媒体。"""

    def __init__(self, path: Path | None, namespace: str) -> None:
        self.path = Path(path) if path is not None else None
        self.namespace = namespace
        self._entries: dict[str, _CacheEntry] = {}
        self._loaded = False
        self._lock = asyncio.Lock()

    def _key(self, digest: str, kind: str, mime: str) -> str:
        return f"{self.namespace}:{kind}:{normalize_mime(mime)}:{digest}"

    def _load(self) -> None:
        if self._loaded or self.path is None or not self.path.is_file():
            self._loaded = True
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            entries = raw.get("entries") if isinstance(raw, dict) else None
            for key, value in (entries or {}).items():
                if not isinstance(value, dict):
                    continue
                file_id = str(value.get("id") or "")
                expires_at = float(value.get("expires_at") or 0)
                if file_id:
                    self._entries[str(key)] = _CacheEntry(file_id, expires_at)
        except (OSError, ValueError, TypeError):
            self._entries.clear()
        self._loaded = True

    def _flush(self) -> None:
        if self.path is None:
            return
        payload = {
            "entries": {
                key: {"id": entry.value, "expires_at": entry.expires_at}
                for key, entry in self._entries.items()
            }
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError:
            pass

    async def get(self, digest: str, kind: str, mime: str) -> str | None:
        async with self._lock:
            self._load()
            key = self._key(digest, kind, mime)
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at and entry.expires_at <= time.time():
                self._entries.pop(key, None)
                self._flush()
                return None
            return entry.value

    async def put(
        self,
        digest: str,
        value: str,
        *,
        kind: str,
        mime: str,
        ttl_seconds: float,
    ) -> None:
        async with self._lock:
            self._load()
            key = self._key(digest, kind, mime)
            self._entries[key] = _CacheEntry(
                value, time.time() + max(1.0, float(ttl_seconds))
            )
            self._flush()


class MediaTransport:
    """File API 传输基类；``resolve(kind=...)`` 返回 provider 原生块或 ``None``。"""

    supported_kinds: tuple[MediaKind, ...] = ()

    def __init__(
        self,
        *,
        options: MediaOptions,
        cache_path: Path | None,
        namespace: str,
    ) -> None:
        self.options = options
        self.cache = _FileCache(cache_path, namespace)

    def supports(self, kind: str) -> bool:
        return kind in self.supported_kinds

    async def resolve(
        self, data: bytes, mime: str, *, kind: str = "image", uri: str = ""
    ) -> dict[str, Any] | None:
        raise NotImplementedError


class OpenAIResponsesTransport(MediaTransport):
    """OpenAI Responses：``input_image.file_id``（仅图片）。"""

    supported_kinds = ("image",)

    def __init__(self, client: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.client = client
        self.disabled = False

    async def resolve(
        self, data: bytes, mime: str, *, kind: str = "image", uri: str = ""
    ) -> dict[str, Any] | None:
        if kind != "image" or self.disabled or self.client is None:
            return None
        normalized = normalize_mime(mime)
        digest = hashlib.sha256(data).hexdigest()
        cached = await self.cache.get(digest, kind, normalized)
        if cached is None:
            uploaded: Any = None
            last_error: Exception | None = None
            for purpose in _OPENAI_PURPOSES:
                try:
                    uploaded = await self.client.files.create(
                        file=(
                            f"{digest[:16]}.{_extension(normalized)}",
                            bytes(data),
                            normalized,
                        ),
                        purpose=purpose,
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - 该 purpose 不支持时换一个
                    last_error = exc
            if uploaded is None:
                self.disabled = True
                log.warning(
                    "OpenAI Files API 不可用，图片回退 inline: %s",
                    type(last_error).__name__ if last_error else "unknown",
                )
                return None
            cached = str(getattr(uploaded, "id", "") or "")
            if not cached:
                self.disabled = True
                return None
            await self.cache.put(
                digest,
                cached,
                kind=kind,
                mime=normalized,
                ttl_seconds=_OPENAI_CACHE_TTL_SECONDS,
            )
        return {
            "type": "input_image",
            "file_id": cached,
            "detail": self.options.image.detail,
        }


class AnthropicFileTransport(MediaTransport):
    """Anthropic Messages：``image.source.file_id``（仅图片）。"""

    supported_kinds = ("image",)

    def __init__(self, client: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.client = client
        self.disabled = False

    async def resolve(
        self, data: bytes, mime: str, *, kind: str = "image", uri: str = ""
    ) -> dict[str, Any] | None:
        if kind != "image" or self.disabled or self.client is None:
            return None
        normalized = normalize_mime(mime)
        digest = hashlib.sha256(data).hexdigest()
        cached = await self.cache.get(digest, kind, normalized)
        if cached is None:
            try:
                uploaded = await self.client.files.upload(
                    file=(
                        f"{digest[:16]}.{_extension(normalized)}",
                        bytes(data),
                        normalized,
                    ),
                    expires_in_seconds=_ANTHROPIC_TTL_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - 不支持 Files 时回退 inline
                self.disabled = True
                log.warning(
                    "Anthropic Files API 不可用，图片回退 inline: %s",
                    type(exc).__name__,
                )
                return None
            cached = str(getattr(uploaded, "id", "") or "")
            if not cached:
                self.disabled = True
                return None
            await self.cache.put(
                digest,
                cached,
                kind=kind,
                mime=normalized,
                ttl_seconds=_ANTHROPIC_TTL_SECONDS - 60,
            )
        return {"type": "image", "file_id": cached}


class GeminiFileTransport(MediaTransport):
    """Google Gemini：``file_data.file_uri``（图片 / 视频 / 音频）。"""

    supported_kinds = ("image", "video", "audio")

    def __init__(self, client: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.client = client
        self.disabled = False

    async def resolve(
        self, data: bytes, mime: str, *, kind: str = "image", uri: str = ""
    ) -> dict[str, Any] | None:
        if not self.supports(kind) or self.disabled or self.client is None:
            return None
        normalized = normalize_mime(mime)
        digest = hashlib.sha256(data).hexdigest()
        cached = await self.cache.get(digest, kind, normalized)
        if cached is None:
            try:
                uploaded = await self.client.aio.files.upload(
                    file=io.BytesIO(bytes(data)),
                    config={
                        "mime_type": normalized,
                        "display_name": f"{digest[:16]}.{_extension(normalized)}",
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 不支持 Files 时回退 inline
                self.disabled = True
                log.warning(
                    "Gemini Files API 不可用，媒体回退 inline: %s",
                    type(exc).__name__,
                )
                return None
            if normalized.startswith("video/"):
                try:
                    uploaded = await self._wait_until_active(uploaded)
                except Exception as exc:  # noqa: BLE001 - FAILED / 超时回退 inline + 预算
                    log.warning("Gemini 视频文件未进入 ACTIVE，回退 inline: %s", exc)
                    return None
            cached = str(getattr(uploaded, "uri", "") or "")
            if not cached:
                self.disabled = True
                return None
            await self.cache.put(
                digest,
                cached,
                kind=kind,
                mime=normalized,
                ttl_seconds=_GEMINI_TTL_SECONDS,
            )
        return {"type": "file", "file_id": cached, "mime_type": normalized}

    async def _wait_until_active(self, uploaded: Any) -> Any:
        """视频处理完成前不能发送 file_uri；只轮询元数据，不重传字节。"""
        current = uploaded
        deadline = time.monotonic() + _GEMINI_ACTIVE_TIMEOUT_SECONDS
        while True:
            state = _file_state(current)
            if state == "ACTIVE":
                return current
            if state == "FAILED":
                raise RuntimeError("Gemini 文件处理失败")
            if time.monotonic() >= deadline:
                raise TimeoutError("等待 Gemini 文件 ACTIVE 超时")
            name = str(getattr(current, "name", "") or getattr(uploaded, "name", "") or "")
            if not name:
                raise RuntimeError("Gemini 文件仍在处理但缺少 name，无法轮询")
            await asyncio.sleep(_GEMINI_POLL_INTERVAL_SECONDS)
            current = await self.client.aio.files.get(name=name)


def build_media_transport(
    model: Any,
    options: MediaOptions,
    *,
    cache_path: Path | None,
    api_format: str | None = None,
) -> MediaTransport | None:
    """按模型实际类型/路由创建 File API transport；不支持的格式返回 ``None``。

    各模态的 ``media.<kind>.file_api`` 由 ``mm_bridge`` 在请求期逐项判断。
    """
    fmt = (api_format or "").strip()
    model_type = type(model).__name__
    if not fmt:
        if model_type == "ChatOpenAI":
            fmt = (
                "openai_responses"
                if bool(getattr(model, "use_responses_api", False))
                else "openai_chat"
            )
        elif model_type == "ChatAnthropic":
            fmt = "anthropic_messages"
        elif model_type == "ChatGoogleGenerativeAI":
            fmt = "google_gemini"

    namespace = str(
        getattr(getattr(model, "root_async_client", None), "base_url", "")
        or fmt
        or model_type
    )
    common = {"options": options, "cache_path": cache_path, "namespace": namespace}

    try:
        if fmt == "openai_responses":
            client = getattr(model, "root_async_client", None)
            return OpenAIResponsesTransport(client, **common) if client is not None else None
        if fmt == "anthropic_messages":
            client = getattr(model, "_async_client", None)
            return AnthropicFileTransport(client, **common) if client is not None else None
        if fmt == "google_gemini":
            client = getattr(model, "client", None)
            return GeminiFileTransport(client, **common) if client is not None else None
    except Exception:  # noqa: BLE001 - 可选 SDK / 未初始化客户端都不是错误
        return None
    return None


__all__ = [
    "AnthropicFileTransport",
    "GeminiFileTransport",
    "MediaTransport",
    "OpenAIResponsesTransport",
    "build_media_transport",
]
