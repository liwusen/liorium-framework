"""共享媒体类型识别、签名校验与大小上限（只依赖标准库）。

``read``、``/uploads`` 投影、桥服务与 ``mm_bridge`` 共用这一张表，避免每个
入口各写一套后缀 / MIME / 文件头判断。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

MediaKind = Literal["image", "video", "audio"]

MEDIA_KINDS: tuple[MediaKind, ...] = ("image", "video", "audio")

GOOGLE_API_FORMATS = frozenset({"google_gemini", "google_genai", "google"})
OPENAI_API_FORMATS = frozenset({"openai_chat", "openai_responses"})

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_AUDIO_BYTES = 64 * 1024 * 1024
MAX_VIDEO_BYTES = 256 * 1024 * 1024

_EXTENSION_MIME: dict[str, str] = {
    # image
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    # audio
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".amr": "audio/amr",
    ".silk": "audio/silk",
    ".webm": "video/webm",
    # video
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

_MIME_EXTENSION: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/svg+xml": "svg",
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/opus": "opus",
    "audio/amr": "amr",
    "audio/silk": "silk",
    "audio/webm": "webm",
    "video/webm": "webm",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
    "video/x-msvideo": "avi",
}

_MIME_ALIASES: dict[str, str] = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/x-png": "image/png",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "audio/x-mp3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/x-aac": "audio/aac",
    "audio/x-flac": "audio/flac",
    "audio/opus": "audio/opus",
    "audio/x-amr": "audio/amr",
    "audio/amr-wb": "audio/amr",
    "audio/x-silk": "audio/silk",
    "video/x-m4v": "video/mp4",
    "video/mp4v-es": "video/mp4",
}

_SVG_TAG_RE = re.compile(rb"<svg[\s>]", re.IGNORECASE)


def normalize_mime(mime: str | None) -> str:
    """去参数、小写并合并常见 MIME 别名；空值返回 ``""``。"""
    value = str(mime or "").partition(";")[0].strip().lower()
    return _MIME_ALIASES.get(value, value)


def media_kind_for_mime(mime: str | None) -> MediaKind | None:
    normalized = normalize_mime(mime)
    if normalized.startswith("image/"):
        return "image"
    if normalized.startswith("video/"):
        return "video"
    if normalized.startswith("audio/"):
        return "audio"
    return None


def extension_mime(path: str | Path) -> str | None:
    """按后缀返回规范 MIME；不认识返回 ``None``。"""
    suffix = Path(str(path)).suffix.lower()
    mime = _EXTENSION_MIME.get(suffix)
    return normalize_mime(mime) if mime else None


def extension_for_mime(mime: str | None) -> str:
    """按规范 MIME 返回不带点的扩展名；未知回退 ``bin``。"""
    normalized = normalize_mime(mime)
    if normalized in _MIME_EXTENSION:
        return _MIME_EXTENSION[normalized]
    kind = media_kind_for_mime(normalized)
    if kind == "image":
        return "img"
    if kind == "video":
        return "vid"
    if kind == "audio":
        return "aud"
    return "bin"


def media_limit(kind: MediaKind) -> int:
    if kind == "image":
        return MAX_IMAGE_BYTES
    if kind == "audio":
        return MAX_AUDIO_BYTES
    if kind == "video":
        return MAX_VIDEO_BYTES
    raise ValueError(f"未知媒体类型: {kind!r}")


def capability_kinds_from_modalities(
    values: Sequence[str] | None,
) -> set[MediaKind] | None:
    """把 ``/models`` 的输入模态列表归一成媒体 kind 集合。

    空 / 未提供返回 ``None``（让调用方回退到 ``api_format`` 矩阵）；只含 text
    视为「模型明确没有媒体输入」返回空集合。
    """
    if not values:
        return None
    kinds: set[MediaKind] = set()
    for raw in values:
        item = normalize_mime(str(raw))
        if not item or item == "text":
            continue
        kind = media_kind_for_mime(item)
        if kind is None and item in MEDIA_KINDS:
            kind = item  # type: ignore[assignment]
        if kind is not None:
            kinds.add(kind)
    return kinds


def format_capability_kinds(api_format: str | None) -> set[MediaKind]:
    """``api_format`` 的内置媒体能力矩阵（模型元数据缺失时的回退）。"""
    fmt = str(api_format or "").strip()
    if fmt in GOOGLE_API_FORMATS:
        return {"image", "video", "audio"}
    if fmt in OPENAI_API_FORMATS:
        return {"image", "audio"}
    return {"image"}


def media_kind_support(
    kind: MediaKind | str,
    media_options: Any = None,
    model_input_modalities: Sequence[str] | None = None,
    api_format: str | None = None,
) -> tuple[bool, str]:
    """判定一个 Agent 当前能否向模型发送某模态。

    返回 ``(available, reason)``；``reason`` 是 ``""`` / ``"disabled"`` / ``"unsupported"``。
    顺序：``media.<kind>.enabled=false`` 先行；否则 ``native`` 显式覆盖；否则
    ``/models`` 输入模态；最后回退到 ``api_format`` 矩阵。
    """
    options = getattr(media_options, str(kind), None) if media_options is not None else None
    if options is not None and not bool(getattr(options, "enabled", True)):
        return False, "disabled"
    native = getattr(options, "native", None) if options is not None else None
    if native is not None:
        return (True, "") if bool(native) else (False, "unsupported")
    kinds = capability_kinds_from_modalities(model_input_modalities)
    if kinds is not None:
        return (True, "") if kind in kinds else (False, "unsupported")
    available = kind in format_capability_kinds(api_format)
    return (True, "") if available else (False, "unsupported")


def supported_media_kinds(
    media_options: Any = None,
    model_input_modalities: Sequence[str] | None = None,
    api_format: str | None = None,
) -> tuple[MediaKind, ...]:
    """当前 Agent 实际可发送给模型的媒体 kind（按 image/video/audio 固定顺序）。"""
    return tuple(
        kind
        for kind in MEDIA_KINDS
        if media_kind_support(
            kind,
            media_options=media_options,
            model_input_modalities=model_input_modalities,
            api_format=api_format,
        )[0]
    )


def _detect_ftyp(data: bytes) -> str | None:
    if len(data) < 12 or data[4:8] != b"ftyp":
        return None
    brand = data[8:12]
    if brand in (b"qt  ",):
        return "video/quicktime"
    if brand in (b"M4A ", b"M4B ", b"F4A ", b"F4B "):
        return "audio/mp4"
    return "video/mp4"


def _detect_ebml(data: bytes) -> str | None:
    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return None
    head = data[:64]
    if b"webm" in head:
        return "video/webm"
    if b"matroska" in head:
        return "video/x-matroska"
    return "video/webm"


def _detect_mp3_or_aac(data: bytes) -> str | None:
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if len(data) < 2 or data[0] != 0xFF:
        return None
    second = data[1]
    # ADTS AAC: sync word 12 bits, layer bits 00.
    if (second & 0xF6) == 0xF0:
        return "audio/aac"
    # MPEG audio frame sync: 11 bits + layer bits not 00.
    if (second & 0xE0) == 0xE0 and (second & 0x06) != 0x00:
        return "audio/mpeg"
    return None


def detect_media_mime(data: bytes) -> str | None:
    """按文件头签名返回实际 MIME；无已知签名返回 ``None``。"""
    head = bytes(data[:4096] if len(data) > 4096 else data)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF":
        form = head[8:12]
        if form == b"WEBP":
            return "image/webp"
        if form == b"WAVE":
            return "audio/wav"
        if form == b"AVI ":
            return "video/x-msvideo"
    if head.startswith(b"BM"):
        return "image/bmp"
    if _SVG_TAG_RE.search(head[:2048]):
        return "image/svg+xml"
    if head.startswith(b"fLaC"):
        return "audio/flac"
    if head.startswith(b"OggS"):
        if len(head) >= 36 and b"OpusHead" in head[:96]:
            return "audio/opus"
        return "audio/ogg"
    if head.startswith(b"OpusHead"):
        return "audio/opus"
    if head.startswith((b"#!AMR\n", b"#!AMR-WB\n", b"#!AMR-MC\n")):
        return "audio/amr"
    if head.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        return "audio/silk"
    ftyp = _detect_ftyp(head)
    if ftyp is not None:
        return ftyp
    ebml = _detect_ebml(head)
    if ebml is not None:
        return ebml
    return _detect_mp3_or_aac(head)


def _signature_compatible(detected: str, declared: str, data: bytes) -> bool:
    if detected == declared:
        return True
    # RIFF / ftyp / EBML / Ogg 容器可承载相邻 MIME，但必须仍与字节大类一致。
    if declared == "audio/mp4" and detected == "video/mp4" and b"ftyp" in data[:12]:
        return True
    if declared == "video/mp4" and detected == "audio/mp4" and b"ftyp" in data[:12]:
        return False
    if declared == "video/quicktime" and detected == "video/mp4" and b"ftyp" in data[:12]:
        brand = data[8:12] if len(data) >= 12 else b""
        return brand == b"qt  "
    if declared == "video/mp4" and detected == "video/quicktime" and b"ftyp" in data[:12]:
        return False
    if declared in ("video/webm", "video/x-matroska") and detected in (
        "video/webm",
        "video/x-matroska",
    ):
        return data.startswith(b"\x1a\x45\xdf\xa3")
    if declared == "audio/webm" and detected == "video/webm":
        return b"webm" in data[:64]
    if declared == "audio/ogg" and detected == "audio/opus":
        return True
    if declared == "audio/opus" and detected == "audio/ogg":
        return b"OpusHead" in data[:96]
    if declared == "image/jpeg" and detected in ("image/jpeg",):
        return True
    return False


def detect_signature(data: bytes, declared_mime: str | None = None) -> str | None:
    """校验签名；返回可用的实际 MIME，无签名或与声明不符返回 ``None``。

    ``declared_mime`` 为空时只要求存在可识别的媒体签名，并返回检测到的 MIME。
    """
    detected = detect_media_mime(data)
    if detected is None:
        return None
    if declared_mime is None or not str(declared_mime).strip():
        return detected
    declared = normalize_mime(declared_mime)
    if _signature_compatible(detected, declared, bytes(data[:4096])):
        return declaration_return(declared, detected, data)
    return None


def declaration_return(declared: str, detected: str, data: bytes) -> str:
    """声明合法时返回应记录的规范 MIME（音频 M4A / WebM 以声明为准）。"""
    if declared in ("audio/mp4", "audio/webm", "video/webm", "video/x-matroska"):
        return declared
    del data
    return detected


__all__ = [
    "GOOGLE_API_FORMATS",
    "MAX_AUDIO_BYTES",
    "MAX_IMAGE_BYTES",
    "MAX_VIDEO_BYTES",
    "MEDIA_KINDS",
    "OPENAI_API_FORMATS",
    "MediaKind",
    "capability_kinds_from_modalities",
    "detect_media_mime",
    "detect_signature",
    "extension_for_mime",
    "extension_mime",
    "format_capability_kinds",
    "media_kind_for_mime",
    "media_kind_support",
    "media_limit",
    "normalize_mime",
    "supported_media_kinds",
]
