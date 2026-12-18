"""``liorium.core.media`` 共享媒体识别表与签名校验。"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

from liorium.core.media import (
    MAX_AUDIO_BYTES,
    MAX_IMAGE_BYTES,
    MAX_VIDEO_BYTES,
    capability_kinds_from_modalities,
    detect_media_mime,
    detect_signature,
    extension_for_mime,
    extension_mime,
    format_capability_kinds,
    media_kind_for_mime,
    media_kind_support,
    media_limit,
    normalize_mime,
    supported_media_kinds,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
GIF = b"GIF89a" + b"\x00" * 16
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 16
BMP = b"BM" + b"\x00" * 16
SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16
AVI = b"RIFF\x24\x00\x00\x00AVI LIST" + b"\x00" * 16
OGG = b"OggS" + b"\x00" * 28 + b"\x01OpusHead" + b"\x00" * 16
FLAC = b"fLaC" + b"\x00" * 16
MP3 = b"ID3\x04\x00\x00" + b"\x00" * 16
MP3_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 16
AAC = b"\xff\xf1\x50\x80" + b"\x00" * 16
AMR = b"#!AMR\n" + b"\x00" * 16
SILK = b"\x02#!SILK_V3" + b"\x00" * 16
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16
MOV = b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 16
M4A = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 16
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 8 + b"webm" + b"\x00" * 16
MKV = b"\x1a\x45\xdf\xa3" + b"\x00" * 8 + b"matroska" + b"\x00" * 16


@pytest.mark.parametrize(
    ("path", "mime"),
    [
        ("a.png", "image/png"),
        ("a.JPG", "image/jpeg"),
        ("a.jpeg", "image/jpeg"),
        ("a.gif", "image/gif"),
        ("a.webp", "image/webp"),
        ("a.bmp", "image/bmp"),
        ("a.svg", "image/svg+xml"),
        ("a.wav", "audio/wav"),
        ("a.mp3", "audio/mpeg"),
        ("a.ogg", "audio/ogg"),
        ("a.flac", "audio/flac"),
        ("a.m4a", "audio/mp4"),
        ("a.aac", "audio/aac"),
        ("a.opus", "audio/opus"),
        ("a.amr", "audio/amr"),
        ("a.silk", "audio/silk"),
        ("a.webm", "video/webm"),
        ("a.mp4", "video/mp4"),
        ("a.mov", "video/quicktime"),
        ("a.mkv", "video/x-matroska"),
        ("a.avi", "video/x-msvideo"),
        ("a.bin", None),
    ],
)
def test_extension_mime_table(path: str, mime: str | None) -> None:
    assert extension_mime(path) == mime


def test_mime_normalization_and_kind() -> None:
    assert normalize_mime("image/jpg") == "image/jpeg"
    assert normalize_mime("audio/x-wav; charset=binary") == "audio/wav"
    assert normalize_mime("audio/mp3") == "audio/mpeg"
    assert media_kind_for_mime("video/mp4") == "video"
    assert media_kind_for_mime("audio/webm") == "audio"
    assert media_kind_for_mime("text/plain") is None
    assert extension_for_mime("video/quicktime") == "mov"
    assert extension_for_mime("application/octet-stream") == "bin"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (GIF, "image/gif"),
        (WEBP, "image/webp"),
        (BMP, "image/bmp"),
        (SVG, "image/svg+xml"),
        (WAV, "audio/wav"),
        (AVI, "video/x-msvideo"),
        (OGG, "audio/opus"),
        (FLAC, "audio/flac"),
        (MP3, "audio/mpeg"),
        (MP3_FRAME, "audio/mpeg"),
        (AAC, "audio/aac"),
        (AMR, "audio/amr"),
        (SILK, "audio/silk"),
        (MP4, "video/mp4"),
        (MOV, "video/quicktime"),
        (M4A, "audio/mp4"),
        (WEBM, "video/webm"),
        (MKV, "video/x-matroska"),
    ],
)
def test_detect_media_mime(raw: bytes, expected: str) -> None:
    assert detect_media_mime(raw) == expected


@pytest.mark.parametrize(
    ("raw", "declared", "expected"),
    [
        (PNG, "image/png", "image/png"),
        (PNG, None, "image/png"),
        (WAV, "audio/wav", "audio/wav"),
        (MP4, "video/mp4", "video/mp4"),
        (M4A, "audio/mp4", "audio/mp4"),
        (WEBM, "video/webm", "video/webm"),
        (WEBM, "audio/webm", "audio/webm"),
        (PNG, "image/jpeg", None),
        (MP4, "audio/wav", None),
        (AMR, "audio/amr", "audio/amr"),
        (SILK, "audio/silk", "audio/silk"),
        (SILK, "audio/amr", None),
        (b"plain text", "image/png", None),
        (b"plain text", None, None),
    ],
)
def test_detect_signature(raw: bytes, declared: str | None, expected: str | None) -> None:
    assert detect_signature(raw, declared) == expected


def test_media_limits() -> None:
    assert media_limit("image") == MAX_IMAGE_BYTES == 8 * 1024 * 1024
    assert media_limit("audio") == MAX_AUDIO_BYTES == 64 * 1024 * 1024
    assert media_limit("video") == MAX_VIDEO_BYTES == 256 * 1024 * 1024
    with pytest.raises(ValueError):
        media_limit("binary")  # type: ignore[arg-type]


def test_capability_kinds_from_modalities() -> None:
    assert capability_kinds_from_modalities(None) is None
    assert capability_kinds_from_modalities([]) is None
    assert capability_kinds_from_modalities(["text"]) == set()
    assert capability_kinds_from_modalities(
        ["text", "image/png", "video/mp4", "audio/wav"]
    ) == {"image", "video", "audio"}
    assert capability_kinds_from_modalities(["Image", "text; charset=utf-8"]) == {"image"}


def test_format_capability_kinds_matrix() -> None:
    assert format_capability_kinds("google_gemini") == {"image", "video", "audio"}
    assert format_capability_kinds("google_genai") == {"image", "video", "audio"}
    assert format_capability_kinds("openai_chat") == {"image", "audio"}
    assert format_capability_kinds("openai_responses") == {"image", "audio"}
    assert format_capability_kinds("anthropic_messages") == {"image"}
    assert format_capability_kinds("unknown") == {"image"}


def test_media_kind_support_precedence_and_fallback() -> None:
    enabled = SimpleNamespace(enabled=True, native=None)
    disabled = SimpleNamespace(enabled=False, native=None)
    forced_on = SimpleNamespace(enabled=True, native=True)
    forced_off = SimpleNamespace(enabled=True, native=False)

    assert media_kind_support("video", None, ["text", "video/mp4"]) == (True, "")
    assert media_kind_support("video", None, ["text"], "google_gemini") == (False, "unsupported")
    assert media_kind_support("video", None, None, "openai_chat") == (False, "unsupported")
    assert media_kind_support("audio", None, None, "openai_chat") == (True, "")
    assert media_kind_support("video", SimpleNamespace(video=disabled)) == (False, "disabled")
    assert media_kind_support(
        "video", SimpleNamespace(video=forced_on), ["text"]
    ) == (True, "")
    assert media_kind_support(
        "video", SimpleNamespace(video=forced_off), ["video/mp4"]
    ) == (False, "unsupported")
    assert media_kind_support("image", SimpleNamespace(image=enabled), None, "unknown") == (
        True,
        "",
    )


def test_supported_media_kinds_preserves_order_and_omits_disabled() -> None:
    options = SimpleNamespace(
        image=SimpleNamespace(enabled=True, native=None),
        video=SimpleNamespace(enabled=True, native=None),
        audio=SimpleNamespace(enabled=False, native=None),
    )
    assert supported_media_kinds(
        options, ["text", "audio/wav", "video/mp4", "image/png"], "openai_chat"
    ) == ("image", "video")


def test_data_url_helper_not_needed_beyond_stdlib() -> None:
    # 防止有人把 base64 常量误判成需要外部依赖；仅验证模块可离线导入。
    assert base64.b64encode(PNG[:4]).decode("ascii")
