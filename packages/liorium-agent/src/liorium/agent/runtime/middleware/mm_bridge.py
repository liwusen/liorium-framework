"""多模态桥：把媒体引用还原成 provider 原生块（只在当次模型请求内）。

两类路径：

1. 旧兼容路径（``before_model``）：历史里的 ``images`` / ``artifact`` payload 从
   ``OutputStore`` 取回图片并追加一条桥接 ``HumanMessage``（旧 checkpoint 可继续看）。
2. 请求期引用路径（``wrap_model_call``）：``image_ref`` / ``video_ref`` / ``audio_ref``
   私有块与工具结果的 ``image_refs`` / ``video_refs`` / ``audio_refs`` 在本次请求内
   读取、校验、按模态门控、上传 Files API 或 inline；源消息与 graph state 永不改。

能力判定顺序：``enabled``（关闭优先）→ ``native`` 显式覆盖 → 模型输入模态元数据
（``/models`` 的 ``modalities.input``）→ 现有 provider 格式矩阵。未知 provider 只默认
图片，不按模型名猜音视频。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage, ToolMessage
from liorium.core.log import get_logger
from liorium.core.media import (
    GOOGLE_API_FORMATS,
    OPENAI_API_FORMATS,
    MediaKind,
    detect_media_mime,
    detect_signature,
    extension_mime,
    media_kind_for_mime,
    media_kind_support,
    media_limit,
    normalize_mime,
)
from liorium.core.types import (
    AUDIO_REF_BLOCK,
    AUDIO_REF_URI,
    IMAGE_REF_BLOCK,
    IMAGE_REF_URI,
    VIDEO_REF_BLOCK,
    VIDEO_REF_URI,
    Audio,
    Binary,
    Image,
    Video,
)
from liorium.core.uri import resource_vfs_path

from ...spec import MediaOptions
from ..audio_convert import TARGET_MIME, transcode_to_wav

log = get_logger("liorium.agent.mm_bridge")

#: 桥接消息上标记源 ``ToolMessage`` 的 ``additional_kwargs`` 键（幂等去重依据）。
SOURCE_KEY_FIELD = "_mm_bridge_source"
#: 桥接消息自身的标记（测试 / 诊断用）。
GENERATED_FIELD = "_mm_bridge_generated"
#: 缩放阈值默认值（``vfs-output-mw.md`` §5.1：2_000_000 像素）。
DEFAULT_MAX_PIXELS = 2_000_000
#: 旧格式图片未声明 MIME 时的回退值。
DEFAULT_IMAGE_MIME = "image/png"
#: 引用读不到 / 解码失败 / 超出大小上限时的文本替代；原 segment 文本原样保留。
IMAGE_UNAVAILABLE_TEXT = "（图片已过期或不可读）"
VIDEO_UNAVAILABLE_TEXT = "（视频已过期或不可读）"
AUDIO_UNAVAILABLE_TEXT = "（音频已过期或不可读）"
#: 没装 Pillow ⇒ 无法校验图片字节：显式降级，不把未校验 bytes 发给 provider。
IMAGE_UNSUPPORTED_TEXT = "（图片无法校验：未安装 Pillow）"
VIDEO_UNSUPPORTED_TEXT = "（当前模型不支持原生视频）"
AUDIO_UNSUPPORTED_TEXT = "（当前模型不支持原生音频）"
IMAGE_MODEL_UNSUPPORTED_TEXT = "（当前模型不支持图片输入）"
DISABLED_TEXT = {
    "image": "（图片输入已在配置中关闭）",
    "video": "（视频输入已在配置中关闭）",
    "audio": "（音频输入已在配置中关闭）",
}

_PRIVATE_REFS = {
    IMAGE_REF_BLOCK: ("image", IMAGE_REF_URI),
    VIDEO_REF_BLOCK: ("video", VIDEO_REF_URI),
    AUDIO_REF_BLOCK: ("audio", AUDIO_REF_URI),
}
_TOOL_REF_FIELDS = (("image", "image_refs"), ("video", "video_refs"), ("audio", "audio_refs"))
_MEDIA_LABELS = {"image": "图片", "video": "视频", "audio": "音频"}
_UNAVAILABLE_TEXT = {
    "image": IMAGE_UNAVAILABLE_TEXT,
    "video": VIDEO_UNAVAILABLE_TEXT,
    "audio": AUDIO_UNAVAILABLE_TEXT,
}
_UNSUPPORTED_TEXT = {
    "image": IMAGE_MODEL_UNSUPPORTED_TEXT,
    "video": VIDEO_UNSUPPORTED_TEXT,
    "audio": AUDIO_UNSUPPORTED_TEXT,
}
_GEMINI_MEDIA_MIME = {
    "audio": {
        "audio/aac", "audio/flac", "audio/mp3", "audio/m4a", "audio/mpeg",
        "audio/mpga", "audio/mp4", "audio/ogg", "audio/opus", "audio/pcm",
        "audio/raw", "audio/wav", "audio/webm",
    },
    "video": {
        "video/mp4", "video/mpeg", "video/mpg", "video/quicktime",
        "video/x-msvideo", "video/x-flv", "video/webm", "video/x-ms-wmv",
        "video/3gpp", "video/x-matroska",
    },
}
_GOOGLE_FORMATS = set(GOOGLE_API_FORMATS)
_OPENAI_FORMATS = set(OPENAI_API_FORMATS)
_FILE_CACHE_MAX_BYTES = 8 * 1024 * 1024
_AUDIO_TRANSCODE_CACHE_MAX_BYTES = 16 * 1024 * 1024


def _collect_urls(images: Any) -> list[str]:
    """把旧 ``images`` 字段规范成 data/URL 字符串列表。"""
    urls: list[str] = []
    for image in images or []:
        if isinstance(image, str) and image:
            urls.append(image)
        elif isinstance(image, Mapping):
            url = image.get("url")
            if isinstance(url, str) and url:
                urls.append(url)
                continue
            data = image.get("data")
            if isinstance(data, (bytes, bytearray)):
                mime = str(image.get("mime") or DEFAULT_IMAGE_MIME)
                encoded = base64.b64encode(bytes(data)).decode("ascii")
                urls.append(f"data:{mime};base64,{encoded}")
    return urls


def _media_ref(block: Any) -> tuple[str, str]:
    """私有媒体块 → ``(kind, uri)``；非引用块 / 空 URI ⇒ ``("", "")``。"""
    if not isinstance(block, Mapping):
        return "", ""
    ref = _PRIVATE_REFS.get(str(block.get("type") or ""))
    if ref is None:
        return "", ""
    kind, field = ref
    return kind, str(block.get(field) or "").strip()


def _vfs_path_for_ref(uri: str) -> str:
    """媒体引用 → VFS 绝对路径（与 ``read`` 共用 scheme 别名规则）。"""
    return resource_vfs_path(uri)


def _data_url(data: bytes, mime: str) -> str:
    return f"data:{normalize_mime(mime)};base64,{base64.b64encode(data).decode('ascii')}"


def _verify_image(data: bytes) -> bool | None:
    """Pillow 校验图片：``True`` 可解码 / ``False`` 坏图 / ``None`` 没装 Pillow。"""
    try:
        from PIL import Image as PILImage
    except ImportError:
        return None
    try:
        with PILImage.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception:  # noqa: BLE001 - 任何解码 / 校验异常都算坏图
        return False
    return True


def _file_uri_to_path(uri: str) -> Path | None:
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme.lower() != "file":
        return None
    raw = unquote(parsed.path or "")
    if parsed.netloc:
        raw = f"//{parsed.netloc}{raw}"
    if os.name == "nt" and len(raw) >= 3 and raw[0] in "/\\" and raw[2] == ":":
        raw = raw[1:]
    if not raw:
        return None
    return Path(raw)


@dataclass(frozen=True, slots=True)
class _RefResult:
    """一次引用解析的结果：provider 原生块或替代文本（含原因）。"""

    block: dict[str, Any] | None
    notice: str


@dataclass(slots=True)
class _RequestBudget:
    """没有 Files API / 回退 inline 时的请求体兜底；每删一份媒体报 WARNING。"""

    max_bytes: int
    used_bytes: int = 0

    def allow_bytes(self, count: int) -> bool:
        if self.used_bytes + count > self.max_bytes:
            return False
        self.used_bytes += count
        return True

    def allow_inline(self, url: str) -> bool:
        return self.allow_bytes(len(url.encode("utf-8")))


class MultimodalBridgeMiddleware(AgentMiddleware):
    """旧 artifact 图片桥接 + 请求期三类媒体引用解析。"""

    def __init__(
        self,
        artifacts: Any,
        *,
        max_pixels: int = DEFAULT_MAX_PIXELS,
        vfs: Any = None,
        media_options: MediaOptions | None = None,
        media_capabilities: Sequence[str] | None = None,
        transport: Any = None,
        on_media_dropped: Callable[[str], None] | None = None,
        api_format: str | None = None,
    ) -> None:
        super().__init__()
        self.artifacts = artifacts
        self.max_pixels = max(0, int(max_pixels))
        self.vfs = vfs
        self.transport = transport
        self.media_options = media_options if media_options is not None else MediaOptions()
        self.media_capabilities = tuple(
            str(item).strip() for item in (media_capabilities or ()) if str(item).strip()
        )
        self.max_request_bytes = max(
            1, int(getattr(self.media_options, "max_request_bytes", 64 * 1024 * 1024))
        )
        self.on_media_dropped = on_media_dropped
        self.api_format = str(api_format or "").strip()
        self._resolved: dict[str, _RefResult] = {}
        self._drop_notified: set[str] = set()
        self._file_cache: dict[str, tuple[tuple[int, int], bytes, str]] = {}
        self._transcoded_audio: dict[tuple[str, str], bytes] = {}
        self._transcoded_audio_bytes = 0

    # ── 入口（旧兼容路径）───────────────────────────────────────────────

    def before_model(self, state: Any, runtime: Any = None) -> dict[str, Any] | None:
        messages = list(state.get("messages") or [])
        if not messages:
            return None

        bridged = self._bridged_source_keys(messages)
        additions: list[HumanMessage] = []

        for message in reversed(messages):
            if not isinstance(message, ToolMessage):
                continue
            source_key = self._tool_message_key(message)
            if source_key in bridged:
                continue
            payload = self._parse_tool_payload(message)
            if payload is None:
                continue
            bridged_message = self._payload_to_mm_message(payload, source_key)
            if bridged_message is None:
                continue
            bridged.add(source_key)
            additions.append(bridged_message)

        if not additions:
            return None
        additions.reverse()
        return {"messages": additions}

    async def abefore_model(self, state: Any, runtime: Any = None) -> dict[str, Any] | None:
        return self.before_model(state, runtime)

    # ── 请求期解析 ──────────────────────────────────────────────────────

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        messages = list(getattr(request, "messages", None) or ())
        if not self._has_refs(messages):
            return handler(request)
        try:
            resolved = asyncio.run(self._aresolve(messages))
        except RuntimeError:
            resolved = self._degrade(messages)
        return handler(request.override(messages=resolved))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        messages = list(getattr(request, "messages", None) or ())
        if not self._has_refs(messages):
            return await handler(request)
        resolved = await self._aresolve(messages)
        return await handler(request.override(messages=resolved))

    @classmethod
    def _has_refs(cls, messages: list[Any]) -> bool:
        for message in messages:
            if isinstance(message, HumanMessage) and isinstance(message.content, list):
                if any(_media_ref(block)[1] for block in message.content):
                    return True
            elif isinstance(message, ToolMessage):
                payload = cls._parse_tool_payload(message)
                if payload is not None and any(
                    payload.get(field) for _kind, field in _TOOL_REF_FIELDS
                ):
                    return True
        return False

    def _degrade_notice(self, kind: str, uri: str) -> str:
        available, reason = self._availability(kind)
        if not available:
            notice = DISABLED_TEXT[kind] if reason == "disabled" else _UNSUPPORTED_TEXT[kind]
            return f"{notice} {uri}"
        return f"{_UNAVAILABLE_TEXT[kind]} {uri}"

    def _degrade(self, messages: list[Any]) -> list[Any]:
        out: list[Any] = []
        for message in messages:
            blocks = getattr(message, "content", None)
            if isinstance(message, HumanMessage) and isinstance(blocks, list):
                replaced: list[Any] = []
                for block in blocks:
                    kind, uri = _media_ref(block)
                    if uri:
                        replaced.append(
                            {"type": "text", "text": self._degrade_notice(kind, uri)}
                        )
                    else:
                        replaced.append(block)
                if replaced != blocks:
                    message = message.model_copy(update={"content": replaced})
                out.append(message)
            elif isinstance(message, ToolMessage):
                out.append(message)
                payload = self._parse_tool_payload(message)
                if payload is not None and any(
                    payload.get(field) for _kind, field in _TOOL_REF_FIELDS
                ):
                    notices = [
                        {
                            "type": "text",
                            "text": self._degrade_notice(kind, str(uri)),
                        }
                        for kind, field in _TOOL_REF_FIELDS
                        for uri in (payload.get(field) or ())
                    ]
                    if notices:
                        out.append(HumanMessage(content=notices))
            else:
                out.append(message)
        return out

    def _files_api_active(self) -> bool:
        return self.transport is not None and not bool(
            getattr(self.transport, "disabled", False)
        )

    def _transport_supports(self, kind: str) -> bool:
        if self.transport is None:
            return False
        supports = getattr(self.transport, "supports", None)
        if callable(supports):
            try:
                return bool(supports(kind))
            except Exception:  # noqa: BLE001 - 旧测试替身 / 未知 transport 不算支持
                return False
        return True

    def _availability(self, kind: str) -> tuple[bool, str]:
        return media_kind_support(
            kind,
            media_options=self.media_options,
            model_input_modalities=self.media_capabilities,
            api_format=self.api_format,
        )

    def _supports_media(self, kind: str) -> bool:
        return self._availability(kind)[0]

    @staticmethod
    def _openai_audio_format(mime: str) -> str:
        normalized = normalize_mime(mime)
        if normalized == "audio/wav":
            return "wav"
        if normalized == "audio/mpeg":
            return "mp3"
        return ""

    def _needs_audio_transcode(self, mime: str) -> bool:
        """当前 API 格式是否原生不接受该音频 MIME。"""
        if self.api_format in _OPENAI_FORMATS:
            return not self._openai_audio_format(mime)
        if self.api_format in _GOOGLE_FORMATS:
            return normalize_mime(mime) not in _GEMINI_MEDIA_MIME["audio"]
        return False

    async def _ensure_audio_format(self, data: bytes, mime: str) -> tuple[bytes, str]:
        """格式不被原生接受时用 ffmpeg 转成 WAV；失败保留原字节，交给上层显式降级。"""
        if not self._needs_audio_transcode(mime):
            return data, mime
        normalized = normalize_mime(mime)
        key = (normalized, hashlib.sha256(data).hexdigest())
        cached = self._transcoded_audio.get(key)
        if cached is not None:
            return cached, TARGET_MIME
        converted = await asyncio.to_thread(transcode_to_wav, data, normalized)
        if not converted:
            return data, mime
        if self._transcoded_audio_bytes + len(converted) <= _AUDIO_TRANSCODE_CACHE_MAX_BYTES:
            self._transcoded_audio[key] = converted
            self._transcoded_audio_bytes += len(converted)
        return converted, TARGET_MIME

    def _note_drop(
        self, uri: str, budget: _RequestBudget, reason: str, kind: str = "image"
    ) -> None:
        del budget
        if uri in self._drop_notified:
            return
        self._drop_notified.add(uri)
        log.warning("%s被移出模型请求（%s，CacheEpoch +1）: %s", _MEDIA_LABELS.get(kind, kind), reason, uri)
        if self.on_media_dropped is not None:
            self.on_media_dropped(uri)

    async def _aresolve(self, messages: list[Any]) -> list[Any]:
        cache: dict[str, _RefResult] = {}
        budget = _RequestBudget(self.max_request_bytes)
        out: list[Any] = []
        extras: list[HumanMessage] = []
        for message in messages:
            if isinstance(message, HumanMessage) and isinstance(message.content, list):
                blocks = await self._resolve_blocks(message.content, cache, budget)
                if blocks is not message.content:
                    message = message.model_copy(update={"content": blocks})
            elif isinstance(message, ToolMessage):
                payload = self._parse_tool_payload(message)
                if payload is not None and any(
                    payload.get(field) for _kind, field in _TOOL_REF_FIELDS
                ):
                    extras.append(await self._refs_message(payload, cache, budget))
            out.append(message)
        return [*out, *extras]

    async def _resolve_blocks(
        self,
        blocks: list[Any],
        cache: dict[str, _RefResult],
        budget: _RequestBudget,
    ) -> list[Any]:
        resolved: list[Any] = []
        changed = False
        for block in blocks:
            kind, uri = _media_ref(block)
            if not uri:
                resolved.append(block)
                continue
            changed = True
            result = await self._resolve_ref(uri, cache, budget, kind=kind)
            if result.block:
                resolved.append(result.block)
            else:
                resolved.append({"type": "text", "text": result.notice})
        return resolved if changed else blocks

    async def _refs_message(
        self,
        payload: dict[str, Any],
        cache: dict[str, _RefResult],
        budget: _RequestBudget,
    ) -> HumanMessage:
        """工具结果的 ``*_refs`` → 本次请求专用 user 消息（不重复 payload.text）。"""
        blocks: list[dict[str, Any]] = []
        for kind, field in _TOOL_REF_FIELDS:
            for uri in payload.get(field) or ():
                result = await self._resolve_ref(str(uri), cache, budget, kind=kind)
                if result.block:
                    blocks.append(result.block)
                else:
                    blocks.append({"type": "text", "text": result.notice})
        return HumanMessage(content=blocks)

    def _file_media(self, uri: str, kind: str) -> tuple[bytes, str] | None:
        """解析 ``file://`` 引用；每次校验签名 / 类型 / 大小，允许文件变化后降级。"""
        path = _file_uri_to_path(uri)
        if path is None:
            return None
        try:
            stat = path.stat()
        except OSError:
            self._file_cache.pop(uri, None)
            return None
        if not path.is_file() or stat.st_size <= 0:
            self._file_cache.pop(uri, None)
            return None
        if stat.st_size > media_limit(kind):  # type: ignore[arg-type]
            self._file_cache.pop(uri, None)
            return None
        stamp = (stat.st_size, stat.st_mtime_ns)
        cached = self._file_cache.get(uri)
        if cached is not None and cached[0] == stamp:
            data, mime = cached[1], cached[2]
            if media_kind_for_mime(mime) == kind and detect_signature(data[:4096], mime):
                return data, mime
            self._file_cache.pop(uri, None)
        try:
            if stat.st_size <= _FILE_CACHE_MAX_BYTES:
                data = path.read_bytes()
                head = data[:4096]
            else:
                with path.open("rb") as handle:
                    head = handle.read(4096)
                data = b""
        except OSError:
            return None
        mime = extension_mime(path) or detect_media_mime(head) or ""
        if media_kind_for_mime(mime) != kind or detect_signature(head, mime) is None:
            return None
        if not data:
            try:
                data = path.read_bytes()
            except OSError:
                return None
        if stat.st_size <= _FILE_CACHE_MAX_BYTES:
            self._file_cache[uri] = (stamp, data, mime)
        return data, normalize_mime(mime)

    async def _load_media_async(self, uri: str, kind: str) -> tuple[bytes, str] | None:
        if uri.lower().startswith("file://"):
            return self._file_media(uri, kind)
        if self.vfs is None:
            return None
        try:
            content: Any = self.vfs.read(_vfs_path_for_ref(uri))
            if hasattr(content, "__await__"):
                content = await content
        except Exception:  # noqa: BLE001 - 读取失败 / 不存在都走不可读
            return None
        cls_map = {"image": Image, "video": Video, "audio": Audio}
        expected = cls_map.get(kind)
        if isinstance(content, (Image, Video, Audio)):
            if expected is None or not isinstance(content, expected):
                return None
            mime = normalize_mime(content.mime)
            if media_kind_for_mime(mime) != kind:
                return None
            data = bytes(content.data)
            if not data or len(data) > media_limit(kind):  # type: ignore[arg-type]
                return None
            return data, mime
        if isinstance(content, Binary):
            mime = normalize_mime(content.mime)
            if media_kind_for_mime(mime) == kind and content.data:
                data = bytes(content.data)
                if len(data) > media_limit(kind):  # type: ignore[arg-type]
                    return None
                return data, mime
        return None

    async def _resolve_ref(
        self,
        uri: str,
        cache: dict[str, _RefResult],
        budget: _RequestBudget,
        *,
        kind: str = "image",
    ) -> _RefResult:
        """按 URI 取媒体 → provider 原生块；失败 / 关闭 / 不支持 / 超预算都显式降级。"""
        key = f"{kind}:{uri}"
        if key in cache:
            return cache[key]
        mutable_file = uri.lower().startswith("file://")
        if not mutable_file and key in self._resolved:
            return self._resolved[key]

        available, reason = self._availability(kind)
        if not available:
            notice = DISABLED_TEXT[kind] if reason == "disabled" else _UNSUPPORTED_TEXT[kind]
            result = _RefResult(None, f"{notice} {uri}")
            self._note_drop(uri, budget, reason, kind)
            cache[key] = result
            return result

        result = _RefResult(None, f"{_UNAVAILABLE_TEXT[kind]} {uri}")
        loaded = await self._load_media_async(uri, kind)
        if loaded is None:
            cache[key] = result
            return result
        data, mime = loaded
        if kind == "audio":
            data, mime = await self._ensure_audio_format(data, mime)

        if kind == "image":
            verified = _verify_image(data)
            if verified is None:
                result = _RefResult(None, f"{IMAGE_UNSUPPORTED_TEXT} {uri}")
                cache[key] = result
                return result
            if not verified:
                cache[key] = result
                return result

        if self._is_gemini and kind in ("video", "audio") and mime not in _GEMINI_MEDIA_MIME[kind]:
            result = _RefResult(
                None, f"（当前模型不支持该{_MEDIA_LABELS[kind]}格式: {mime}） {uri}"
            )
            self._note_drop(uri, budget, "unsupported_mime", kind)
            cache[key] = result
            return result
        if self.api_format in _OPENAI_FORMATS and kind == "audio":
            if not self._openai_audio_format(mime):
                result = _RefResult(
                    None, f"（当前模型不支持该音频格式: {mime}） {uri}"
                )
                self._note_drop(uri, budget, "unsupported_mime", kind)
                cache[key] = result
                return result

        options = getattr(self.media_options, kind)
        allow_files_api = bool(getattr(options, "file_api", True))
        files_api = (
            allow_files_api
            and self._transport_supports(kind)
            and self._files_api_active()
        )
        block: dict[str, Any] | None = None
        if files_api:
            try:
                block = await self.transport.resolve(data, mime, kind=kind, uri=uri)
            except Exception:  # noqa: BLE001 - 上传 / 等待 ACTIVE 失败回退 inline
                block = None
            if block is not None:
                result = _RefResult(block, "")
                if block.get("type") != "image_url" and not mutable_file:
                    self._resolved[key] = result
                cache[key] = result
                return result

        # 回退 inline；Files API 成功时已在上方返回，这里统一计入请求体预算。
        encoded = base64.b64encode(data).decode("ascii")
        if kind == "image":
            url = _data_url(data, mime)
            resized = self._maybe_resize_image_url(url)
            if not resized or not budget.allow_inline(resized):
                result = _RefResult(None, f"[{_MEDIA_LABELS[kind]}超出请求预算: {uri}]")
                self._note_drop(uri, budget, "request_body", kind)
                cache[key] = result
                return result
            block = {"type": "image_url", "image_url": {"url": resized}}
        elif kind == "audio" and self.api_format in _OPENAI_FORMATS:
            audio_format = self._openai_audio_format(mime)
            if not audio_format:
                result = _RefResult(
                    None, f"（当前模型不支持该音频格式: {mime}） {uri}"
                )
                cache[key] = result
                return result
            if not budget.allow_bytes(len(encoded)):
                result = _RefResult(None, f"[音频超出请求预算: {uri}]")
                self._note_drop(uri, budget, "request_body", kind)
                cache[key] = result
                return result
            block = {
                "type": "input_audio",
                "input_audio": {"data": encoded, "format": audio_format},
            }
        elif kind == "video" and self.api_format == "openai_chat":
            url = _data_url(data, mime)
            if not budget.allow_inline(url):
                result = _RefResult(None, f"[视频超出请求预算: {uri}]")
                self._note_drop(uri, budget, "request_body", kind)
                cache[key] = result
                return result
            block = {"type": "video_url", "video_url": {"url": url}}
        else:
            if not budget.allow_bytes(len(encoded)):
                result = _RefResult(None, f"[{_MEDIA_LABELS[kind]}超出请求预算: {uri}]")
                self._note_drop(uri, budget, "request_body", kind)
                cache[key] = result
                return result
            block = {"type": kind, "base64": encoded, "mime_type": mime}

        result = _RefResult(block, "")
        cache[key] = result
        return result

    @property
    def _is_gemini(self) -> bool:
        return self.api_format in _GOOGLE_FORMATS

    @property
    def _is_openai(self) -> bool:
        return self.api_format in _OPENAI_FORMATS

    # ── 幂等键 / payload 识别 ────────────────────────────────────────────

    @staticmethod
    def _bridged_source_keys(messages: list[Any]) -> set[str]:
        keys: set[str] = set()
        for message in messages:
            kwargs = getattr(message, "additional_kwargs", None) or {}
            source = kwargs.get(SOURCE_KEY_FIELD)
            if source:
                keys.add(str(source))
        return keys

    @staticmethod
    def _parse_tool_payload(message: ToolMessage) -> dict[str, Any] | None:
        content = message.content
        if isinstance(content, dict):
            data = content
        elif isinstance(content, str):
            try:
                data = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                return None
        else:
            return None
        if not isinstance(data, dict) or data.get("kind") != "multimodal_tool_result":
            return None
        return data

    @staticmethod
    def _tool_message_key(message: ToolMessage) -> str:
        if message.id is not None:
            return str(message.id)
        digest = hashlib.sha256(str(message.content).encode("utf-8")).hexdigest()[:16]
        return f"fallback:{message.tool_call_id}:{digest}"

    # ── 旧兼容：payload → HumanMessage ─────────────────────────────────

    def _payload_to_mm_message(
        self, payload: dict[str, Any], source_key: str
    ) -> HumanMessage | None:
        blocks: list[dict[str, Any]] = []
        if payload.get("text"):
            blocks.append({"type": "text", "text": str(payload["text"])})
        for url in self._image_urls(payload):
            resized = self._maybe_resize_image_url(url)
            if resized:
                blocks.append({"type": "image_url", "image_url": {"url": resized}})
        if not any(block["type"] == "image_url" for block in blocks):
            return None
        return HumanMessage(
            content=blocks,
            additional_kwargs={
                GENERATED_FIELD: True,
                SOURCE_KEY_FIELD: source_key,
            },
        )

    def _image_urls(self, payload: dict[str, Any]) -> list[str]:
        urls = _collect_urls(payload.get("images"))
        if urls:
            return urls
        artifact_id = str(payload.get("artifact") or "").strip()
        for prefix in ("artifacts://", "artifact://"):
            if artifact_id.startswith(prefix):
                artifact_id = artifact_id[len(prefix) :]
                break
        artifact_id = artifact_id.strip("/")
        if not artifact_id or self.artifacts is None:
            return []
        artifact = self.artifacts.get(artifact_id)
        if artifact is None:
            return []
        media = list(getattr(artifact, "media", []) or [])
        reader = getattr(self.artifacts, "read_media_bytes", None)
        for index, item in enumerate(media):
            if not isinstance(item, Mapping) or str(item.get("kind") or "image") != "image":
                continue
            data: bytes | None = None
            mime = str(item.get("mime") or DEFAULT_IMAGE_MIME)
            if callable(reader):
                found = reader(artifact_id, index)
                if found is not None:
                    raw, mime, kind = found
                    if kind == "image":
                        data = raw
            elif isinstance(item.get("data"), (bytes, bytearray)):
                data = bytes(item["data"])
            if data:
                urls.append(_data_url(data, mime))
        return urls

    def _maybe_resize_image_url(self, url: str) -> str | None:
        if not url or self.max_pixels <= 0:
            return url or None
        if not url.startswith("data:"):
            return url
        try:
            header, separator, encoded = url.partition(",")
            if not separator or ";base64" not in header:
                return url
            from PIL import Image  # noqa: PLC0415 - 可选依赖，用到才导入

            raw = base64.b64decode(encoded)
            image = Image.open(io.BytesIO(raw))
            width, height = image.size
            if width * height <= self.max_pixels:
                return url
            scale = math.sqrt(self.max_pixels / float(width * height))
            new_width = max(1, int(width * scale))
            new_height = max(1, int(height * scale))
            resized = image.resize((new_width, new_height), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            if len(raw) > 1_500_000:
                resized.convert("RGB").save(buffer, format="JPEG", quality=82)
                mime = "image/jpeg"
            else:
                image_format = resized.format or "PNG"
                if image_format.upper() not in ("PNG", "JPEG", "WEBP"):
                    image_format = "PNG"
                resized.save(buffer, format=image_format)
                mime = header[len("data:") :].replace(";base64", "")
            return f"data:{mime};base64,{base64.b64encode(buffer.getvalue()).decode('ascii')}"
        except Exception:  # noqa: BLE001 - 缺 Pillow / 坏图片都原样透传
            return url


__all__ = [
    "AUDIO_UNAVAILABLE_TEXT",
    "AUDIO_UNSUPPORTED_TEXT",
    "DEFAULT_MAX_PIXELS",
    "GENERATED_FIELD",
    "IMAGE_UNAVAILABLE_TEXT",
    "IMAGE_UNSUPPORTED_TEXT",
    "SOURCE_KEY_FIELD",
    "VIDEO_UNAVAILABLE_TEXT",
    "VIDEO_UNSUPPORTED_TEXT",
    "MultimodalBridgeMiddleware",
]
