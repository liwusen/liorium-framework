"""多模态桥：把消息里的 ``artifact://<id>`` 引用还原成图片块。

计划 §4.1：位于基座链最外层（紧贴 realm），**永远打开**。
详细规格见 ``docs/design/vfs-output-mw.md`` §5。

三条硬约束（其中前两条是历史事故的回归）：

1. **永不删除历史消息**：不产生 ``RemoveMessage``、不动源 ``ToolMessage``。
   删掉 ``ToolMessage`` 会让它的 ``AIMessage(tool_calls)`` 悬空，上游立刻
   400（``An assistant message with 'tool_calls' must be followed by tool
   messages``）。图片收敛交给压缩中间件连 tool 组一起整理。
2. **注入幂等**：桥接消息带 ``_mm_bridge_source`` 标记（源 ``ToolMessage`` 的
   稳定 key），同一源最多一条桥接消息；进程重启、重复扫描、压缩后重注入都
   不会重复。
3. **扫描范围 = 请求全量消息**（没有「回看 N 条」上限），只处理
   ``ToolMessage``。

与既有实现的设计差异：缩放阈值不再从产品配置读，改为构造参数
``max_pixels``（默认 ``2_000_000``，``0`` 关闭缩放）；Pillow 是可选依赖，
不可用或解码失败时原样透传，绝不因此报错。

一等图片引用（计划 §8.2）：历史里只有私有 ``image_ref`` / 工具结果里的
``image_refs``，**本模块在那一次模型请求里**才读 VFS、校验、缩放、base64。
引用读不到 / 图片坏掉 / 没有 Pillow 无法校验时，一律换成显式替代文本
（``IMAGE_UNAVAILABLE_TEXT`` / ``IMAGE_UNSUPPORTED_TEXT``），绝不把未校验的
bytes 或私有块交给 provider，也绝不改写源消息与 graph state。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage, ToolMessage
from liorium.core.log import get_logger
from liorium.core.types import (
    AUDIO_REF_BLOCK,
    AUDIO_REF_URI,
    IMAGE_REF_BLOCK,
    IMAGE_REF_URI,
    VIDEO_REF_BLOCK,
    VIDEO_REF_URI,
    Binary,
    Image,
)
from liorium.core.uri import resource_vfs_path

log = get_logger("liorium.agent.mm_bridge")

#: 桥接消息上标记源 ``ToolMessage`` 的 ``additional_kwargs`` 键（幂等去重依据）。
SOURCE_KEY_FIELD = "_mm_bridge_source"
#: 桥接消息自身的标记（测试 / 诊断用）。
GENERATED_FIELD = "_mm_bridge_generated"
#: 缩放阈值默认值（``vfs-output-mw.md`` §5.1：2_000_000 像素）。
DEFAULT_MAX_PIXELS = 2_000_000
#: 图片未声明 MIME 时的回退值。
DEFAULT_IMAGE_MIME = "image/png"
#: 引用读不到（过期 / 删除 / 解码失败）时的文本替代；原 segment 文本原样保留。
IMAGE_UNAVAILABLE_TEXT = "（图片已过期或不可读）"
#: 没装 Pillow ⇒ 无法校验图片字节：显式降级，**不**把未校验的 bytes 发给 provider。
IMAGE_UNSUPPORTED_TEXT = "（图片无法校验：未安装 Pillow）"
VIDEO_UNAVAILABLE_TEXT = "（视频已过期或不可读）"
AUDIO_UNAVAILABLE_TEXT = "（音频已过期或不可读）"
VIDEO_UNSUPPORTED_TEXT = "（当前模型不支持原生视频）"
AUDIO_UNSUPPORTED_TEXT = "（当前模型不支持原生音频）"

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
_UNSUPPORTED_TEXT = {"video": VIDEO_UNSUPPORTED_TEXT, "audio": AUDIO_UNSUPPORTED_TEXT}
_GEMINI_MEDIA_MIME = {
    "audio": {
        "audio/aac", "audio/flac", "audio/mp3", "audio/m4a", "audio/mpeg",
        "audio/mpga", "audio/mp4", "audio/ogg", "audio/opus", "audio/pcm",
        "audio/raw", "audio/wav", "audio/x-wav", "audio/webm",
    },
    "video": {
        "video/mp4", "video/mpeg", "video/mpg", "video/quicktime",
        "video/x-msvideo", "video/x-flv", "video/webm", "video/x-ms-wmv",
        "video/3gpp",
    },
}


def _collect_urls(images: Any) -> list[str]:
    """把 ``images`` 字段规范成 data/URL 字符串列表。

    支持三种元素形态：非空字符串、``{"url": ...}``、
    ``{"data": bytes, "mime": ...}``（Liorium 的规范形态）。
    """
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
    """图片引用 → VFS 绝对路径（``artifact://id`` 落在 ``/artifacts/id``）。

    与 ``read`` 共用 :func:`liorium.core.uri.resource_vfs_path`：``memory://`` 与
    ``memories://`` 都落在 ``/memories``，``skill://`` 落在 ``/skills``，不能按
    scheme 字面拼路径（否则引用永远读不到，只能降级成文本）。
    """
    return resource_vfs_path(uri)


def _data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _verify_image(data: bytes) -> bool | None:
    """用 Pillow 校验图片字节：``True`` 可解码 / ``False`` 坏图 / ``None`` 没装 Pillow。

    校验只在那一次模型请求内发生（bytes 不落 state / checkpoint）。没有 Pillow
    时返回 ``None``：调用方按"无法校验"**显式降级**，绝不假装校验通过把坏字节
    发给 provider。
    """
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


@dataclass(frozen=True, slots=True)
class _RefResult:
    """一次图片引用解析的结果：provider 原生图片块，或替代文本（含原因）。"""

    block: dict[str, Any] | None
    notice: str


@dataclass(slots=True)
class _RequestBudget:
    """没有 Files API 时的请求体兜底；每删一张图都要报 WARNING + 失效缓存。"""

    max_bytes: int
    used_bytes: int = 0

    def allow_inline(self, url: str) -> bool:
        size = len(url.encode("utf-8"))
        if self.used_bytes + size > self.max_bytes:
            return False
        self.used_bytes += size
        return True


class MultimodalBridgeMiddleware(AgentMiddleware):
    """把工具结果里的 artifact 引用还原成 ``image_url`` 块。

    ``images`` 引用（``image_ref`` 块 / 工具结果里的 ``image_refs``）走
    :meth:`wrap_model_call`：只在**那一次模型请求**里读取 VFS + 缩放 + base64，
    不改写 graph state / checkpoint，也不写 ``OutputStore``。
    """

    def __init__(
        self,
        artifacts: Any,
        *,
        max_pixels: int = DEFAULT_MAX_PIXELS,
        vfs: Any = None,
        image_options: Any = None,
        transport: Any = None,
        on_image_dropped: Callable[[str], None] | None = None,
        api_format: str | None = None,
    ) -> None:
        super().__init__()
        self.artifacts = artifacts
        self.max_pixels = max(0, int(max_pixels))
        self.vfs = vfs
        self.transport = transport
        self.max_request_bytes = max(
            1, int(getattr(image_options, "max_request_bytes", 64 * 1024 * 1024))
        )
        self.on_image_dropped = on_image_dropped
        self.api_format = str(api_format or "").strip()
        self.native_audio = getattr(image_options, "native_audio", None)
        self.native_video = getattr(image_options, "native_video", None)
        self._resolved: dict[str, _RefResult] = {}
        self._drop_notified: set[str] = set()

    # ── 入口（同步 / 异步都支持；异步直接委托同步实现）─────────────────

    def before_model(self, state: Any, runtime: Any = None) -> dict[str, Any] | None:
        messages = list(state.get("messages") or [])
        if not messages:
            return None

        bridged = self._bridged_source_keys(messages)
        additions: list[HumanMessage] = []

        # 始终扫描全量消息：较早的图片也要有机会进入模型上下文。
        # 幂等去重让已桥接的源几乎零成本跳过，昂贵的取图/缩放只发生在未桥接项上。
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
        # reversed 扫描得到的是时间倒序，这里恢复成时间顺序。
        additions.reverse()
        return {"messages": additions}

    async def abefore_model(self, state: Any, runtime: Any = None) -> dict[str, Any] | None:
        return self.before_model(state, runtime)

    # ── 请求期解析（image_ref / image_refs）──────────────────────────────
    #
    # 历史消息只留 ``image_ref`` 引用；这里在模型请求**发出前**临时解析成
    # ``image_url`` 块。返回的是 ``ModelRequest.override(messages=...)``，
    # 因此 bytes 不会写回 graph state / checkpoint / OutputStore。

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        """同步路径（``graph.invoke``）：没有图片引用 ⇒ 直接透传，零成本。"""
        messages = list(getattr(request, "messages", None) or ())
        if not self._has_refs(messages):
            return handler(request)
        try:
            resolved = asyncio.run(self._aresolve(messages))
        except RuntimeError:
            # 已经在事件循环里（同步钩子拿不到 await 点）：退化为文本替代，
            # 绝不把私有块交给 provider。
            resolved = self._degrade(messages)
        return handler(request.override(messages=resolved))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        """异步路径（``astream_events``）：本次请求内解析全部图片引用。"""
        messages = list(getattr(request, "messages", None) or ())
        if not self._has_refs(messages):
            return await handler(request)
        resolved = await self._aresolve(messages)
        return await handler(request.override(messages=resolved))

    @classmethod
    def _has_refs(cls, messages: list[Any]) -> bool:
        """请求里是否有待解析的图片引用（快速路径只看形状，不碰 IO）。"""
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

    def _degrade(self, messages: list[Any]) -> list[Any]:
        """把私有块换成文本替代（读不到 / 无法同步解析时用；不动源消息）。"""
        out: list[Any] = []
        for message in messages:
            blocks = getattr(message, "content", None)
            if isinstance(message, HumanMessage) and isinstance(blocks, list):
                replaced: list[Any] = []
                for block in blocks:
                    kind, uri = _media_ref(block)
                    if uri:
                        notice = (
                            _UNAVAILABLE_TEXT[kind]
                            if kind == "image" or self._supports_media(kind)
                            else _UNSUPPORTED_TEXT[kind]
                        )
                        replaced.append({"type": "text", "text": f"{notice} {uri}"})
                    else:
                        replaced.append(block)
                if replaced != blocks:
                    message = message.model_copy(update={"content": replaced})
            out.append(message)
        return out

    def _files_api_active(self) -> bool:
        """当前 transport 是否真的提供 Files API（探测失败后按无 Files API 处理）。"""
        return self.transport is not None and not bool(
            getattr(self.transport, "disabled", False)
        )

    @property
    def _is_gemini(self) -> bool:
        return self.api_format in {"google_gemini", "google_genai", "google"}

    @property
    def _is_openai(self) -> bool:
        return self.api_format in {"openai_chat", "openai_responses"}

    def _supports_media(self, kind: str) -> bool:
        """只信已知 provider 矩阵或显式覆盖；未知模型不猜音视频能力。"""
        override = self.native_audio if kind == "audio" else self.native_video
        if override is not None:
            return bool(override)
        if self._is_gemini:
            return True
        if self._is_openai:
            return kind == "audio"
        return False

    @staticmethod
    def _openai_audio_format(mime: str) -> str:
        normalized = mime.partition(";")[0].strip().lower()
        if normalized in {"audio/wav", "audio/x-wav", "audio/wave"}:
            return "wav"
        if normalized in {"audio/mpeg", "audio/mp3"}:
            return "mp3"
        return ""

    def _note_drop(
        self, uri: str, budget: _RequestBudget, reason: str, kind: str = "image"
    ) -> None:
        """媒体被移出请求：只报一次 WARNING，并让 Agent 的 CacheEpoch +1。"""
        if uri in self._drop_notified:
            return
        self._drop_notified.add(uri)
        log.warning("%s被移出模型请求（%s，CacheEpoch +1）: %s", _MEDIA_LABELS[kind], reason, uri)
        if self.on_image_dropped is not None:
            self.on_image_dropped(uri)

    async def _aresolve(self, messages: list[Any]) -> list[Any]:
        """解析请求里全部引用：HumanMessage 块内联，ToolMessage 补一条临时 user 消息。"""
        cache: dict[str, _RefResult] = {}
        # Files API 真正可用时预算完全不生效；transport 探测失败后按“无 Files API”
        # 兜底，才使用请求体上限。预算对象始终存在，但只有无 Files API 时才计数。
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
        # ToolMessage 不能携带图片块（OpenAI 的 tool 角色只吃文本）：补的 user 消息
        # 只存在于本次请求，回合并发后即消失。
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
        """``image_refs`` 的工具结果 → 本次请求专用的 user 消息。

        ``ToolMessage`` 不能携带图片块（OpenAI 的 tool 角色只吃文本），所以解析结果
        临时补一条 user 消息：能读的给图片块；读不到 / 坏图 / 无法校验的每个 URI
        都留一句替代文本（``IMAGE_UNAVAILABLE_TEXT`` / ``IMAGE_UNSUPPORTED_TEXT``），
        绝不静默丢图。源 ``ToolMessage`` 与 graph state 都不改。
        """
        blocks: list[dict[str, Any]] = []
        if payload.get("text"):
            blocks.append({"type": "text", "text": str(payload["text"])})
        for kind, field in _TOOL_REF_FIELDS:
            for uri in payload.get(field) or ():
                uri = str(uri)
                result = await self._resolve_ref(uri, cache, budget, kind=kind)
                if result.block:
                    blocks.append(result.block)
                else:
                    blocks.append({"type": "text", "text": result.notice})
        return HumanMessage(content=blocks)

    async def _resolve_ref(
        self,
        uri: str,
        cache: dict[str, _RefResult],
        budget: _RequestBudget,
        *,
        kind: str = "image",
    ) -> _RefResult:
        """按 URI 取媒体 → provider 原生块；失败时给显式文本替代。"""
        if kind != "image":
            return await self._resolve_media_ref(uri, cache, budget, kind=kind)
        if uri in cache:
            return cache[uri]
        if uri in self._resolved:
            return self._resolved[uri]
        result = _RefResult(None, f"{IMAGE_UNAVAILABLE_TEXT} {uri}")
        files_api = self._files_api_active()
        content: Any = None
        if self.vfs is not None:
            try:
                content = await self.vfs.read(_vfs_path_for_ref(uri))
            except Exception:  # noqa: BLE001 - 过期 / 删除 / 读失败都走文本替代
                content = None
        if isinstance(content, Image) and content.data:
            verified = _verify_image(content.data)
            if verified is True:
                block: dict[str, Any] | None = None
                if self.transport is not None:
                    try:
                        block = await self.transport.resolve(
                            bytes(content.data), content.mime, uri=uri
                        )
                    except Exception:  # noqa: BLE001 - 文件传输失败回退 inline
                        block = None
                    files_api = self._files_api_active()
                if block is None:
                    url = self._maybe_resize_image_url(
                        _data_url(content.data, content.mime)
                    )
                    if url and (files_api or budget.allow_inline(url)):
                        block = {"type": "image_url", "image_url": {"url": url}}
                    elif url:
                        result = _RefResult(None, f"[图片超出请求预算: {uri}]")
                        if not files_api:
                            self._note_drop(uri, budget, "request_body")
                        cache[uri] = result
                        return result
                if block is not None:
                    result = _RefResult(block, "")
                    # 只缓存 file_id 块；inline data URL 不能跨请求绕过请求体上限。
                    if block.get("type") != "image_url":
                        self._resolved[uri] = result
            elif verified is None:
                result = _RefResult(None, f"{IMAGE_UNSUPPORTED_TEXT} {uri}")
        if result.block is None and not files_api:
            self._note_drop(uri, budget, "unavailable")
        cache[uri] = result
        return result

    async def _resolve_media_ref(
        self,
        uri: str,
        cache: dict[str, _RefResult],
        budget: _RequestBudget,
        *,
        kind: str,
    ) -> _RefResult:
        """解析音视频引用；不支持 / 过期 / 超预算都变成显式文本。"""
        cache_key = f"{kind}:{uri}"
        if cache_key in cache:
            return cache[cache_key]
        if cache_key in self._resolved:
            return self._resolved[cache_key]

        label = _MEDIA_LABELS[kind]
        if not self._supports_media(kind):
            result = _RefResult(None, f"{_UNSUPPORTED_TEXT[kind]} {uri}")
            self._note_drop(uri, budget, "unsupported", kind)
            cache[cache_key] = result
            return result

        result = _RefResult(None, f"{_UNAVAILABLE_TEXT[kind]} {uri}")
        content: Any = None
        if self.vfs is not None:
            try:
                content = await self.vfs.read(_vfs_path_for_ref(uri))
            except Exception:  # noqa: BLE001 - 过期 / 删除 / 读失败都走文本替代
                content = None

        if isinstance(content, Binary) and content.data:
            mime = content.mime.partition(";")[0].strip().lower()
            if mime.startswith(f"{kind}/"):
                if self._is_gemini and mime not in _GEMINI_MEDIA_MIME[kind]:
                    result = _RefResult(
                        None, f"（当前模型不支持该{label}格式: {mime}） {uri}"
                    )
                    self._note_drop(uri, budget, "unsupported_mime", kind)
                    cache[cache_key] = result
                    return result
                block: dict[str, Any] | None = None
                # Gemini 的 Files API 同时承载音视频；OpenAI transport 是图片专用，
                # 绝不能把音频上传后伪装成 input_image。
                if self._is_gemini and self._files_api_active():
                    try:
                        block = await self.transport.resolve(
                            bytes(content.data), mime, uri=uri
                        )
                    except Exception:  # noqa: BLE001 - 上传 / ACTIVE 等待失败回退 inline
                        block = None

                if block is None:
                    encoded = base64.b64encode(bytes(content.data)).decode("ascii")
                    if self._is_openai and kind == "audio":
                        audio_format = self._openai_audio_format(mime)
                        if not audio_format:
                            result = _RefResult(
                                None, f"（当前模型不支持该音频格式: {mime}） {uri}"
                            )
                            self._note_drop(uri, budget, "unsupported_mime", kind)
                            cache[cache_key] = result
                            return result
                        native_block: dict[str, Any] = {
                            "type": "input_audio",
                            "input_audio": {"data": encoded, "format": audio_format},
                        }
                    else:
                        native_block = {
                            "type": kind,
                            "base64": encoded,
                            "mime_type": mime,
                        }
                    if budget.allow_inline(encoded):
                        block = native_block
                    else:
                        result = _RefResult(None, f"[{label}超出请求预算: {uri}]")
                        self._note_drop(uri, budget, "request_body", kind)
                        cache[cache_key] = result
                        return result

                if block is not None:
                    result = _RefResult(block, "")
                    if block.get("type") == "file":
                        self._resolved[cache_key] = result

        if result.block is None:
            self._note_drop(uri, budget, "unavailable", kind)
        cache[cache_key] = result
        return result

    # ── 幂等键 / payload 识别 ────────────────────────────────────────────

    @staticmethod
    def _bridged_source_keys(messages: list[Any]) -> set[str]:
        """上下文里已存在的桥接消息对应的源 key（遍历全部消息、不限类型）。"""
        keys: set[str] = set()
        for message in messages:
            kwargs = getattr(message, "additional_kwargs", None) or {}
            source = kwargs.get(SOURCE_KEY_FIELD)
            if source:
                keys.add(str(source))
        return keys

    @staticmethod
    def _parse_tool_payload(message: ToolMessage) -> dict[str, Any] | None:
        """工具消息内容 → 多模态 payload；不是该形态返回 ``None``。"""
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
        """源 ``ToolMessage`` 的稳定 key（幂等去重依据）。

        优先用消息 id；缺 id 时用 ``tool_call_id + 内容 sha256``（跨进程稳定，
        因此进程重启后仍能识别「这张图已经桥接过了」）。
        """
        if message.id is not None:
            return str(message.id)
        digest = hashlib.sha256(str(message.content).encode("utf-8")).hexdigest()[:16]
        return f"fallback:{message.tool_call_id}:{digest}"

    # ── payload → HumanMessage ──────────────────────────────────────────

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
            # 一张可用图片都没有 → 不注入（ToolMessage 里已有描述文本）。
            return None
        return HumanMessage(
            content=blocks,
            additional_kwargs={
                GENERATED_FIELD: True,
                SOURCE_KEY_FIELD: source_key,
            },
        )

    def _image_urls(self, payload: dict[str, Any]) -> list[str]:
        """收集 payload 里的图片 URL；工具只带引用时从 store 取回图片本体。

        ``artifact`` 字段既接受裸 id（``read`` 的产物），也接受
        ``artifact://<id>`` / ``artifacts://<id>`` 两种写法。
        """
        urls = _collect_urls(payload.get("images"))
        if urls:
            return urls
        artifact_id = str(payload.get("artifact") or "").strip()
        for prefix in ("artifacts://", "artifact://"):
            if artifact_id.startswith(prefix):
                artifact_id = artifact_id[len(prefix) :]
                break
        artifact_id = artifact_id.strip("/")
        if not artifact_id:
            return []
        artifact = self.artifacts.get(artifact_id)
        if artifact is None:
            # artifact 已被清理（新对话/重启）：安静跳过，Agent 仍可 read 复看。
            return []
        for image in artifact.images:
            data = image.get("data")
            if isinstance(data, (bytes, bytearray)):
                mime = str(image.get("mime") or DEFAULT_IMAGE_MIME)
                urls.append(
                    f"data:{mime};base64,{base64.b64encode(bytes(data)).decode('ascii')}"
                )
        if urls:
            return urls
        if artifact.content_base64:
            mime = artifact.mime_type or DEFAULT_IMAGE_MIME
            return [f"data:{mime};base64,{artifact.content_base64}"]
        return []

    def _maybe_resize_image_url(self, url: str) -> str | None:
        """``data:`` URL 超过 ``max_pixels`` 时缩放；其它情况原样返回。

        只支持 ``data:;base64`` URL；``http``/``file`` 一律透传。Pillow 不可用
        或任何解码/缩放异常 → 原样返回，绝不让桥接失败。
        """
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
                # 大截图不保留 PNG：JPEG 82 在视觉上够用，base64 体积显著更小。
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
    "DEFAULT_MAX_PIXELS",
    "GENERATED_FIELD",
    "IMAGE_UNAVAILABLE_TEXT",
    "IMAGE_UNSUPPORTED_TEXT",
    "SOURCE_KEY_FIELD",
    "MultimodalBridgeMiddleware",
]
