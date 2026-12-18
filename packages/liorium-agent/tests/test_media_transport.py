"""Files API transports：provider 原生块、缓存、关闭开关。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from liorium.agent.runtime.media_transport import (
    AnthropicFileTransport,
    GeminiFileTransport,
    OpenAIResponsesTransport,
    build_media_transport,
)
from liorium.agent.spec import ImageModalityOptions, MediaOptions


class _OpenAIFiles:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(id="file-openai-1")


class _OpenAIClient:
    def __init__(self) -> None:
        self.files = _OpenAIFiles()


class _AnthropicFiles:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def upload(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(id="file-anthropic-1")


class _AnthropicClient:
    def __init__(self) -> None:
        self.files = _AnthropicFiles()


class _GeminiFiles:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def upload(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(uri="https://generativelanguage.test/files/1")


class _GeminiAio:
    def __init__(self) -> None:
        self.files = _GeminiFiles()


class _GeminiClient:
    def __init__(self) -> None:
        self.aio = _GeminiAio()


@pytest.mark.asyncio
async def test_openai_file_transport_uploads_once_and_returns_input_image(
    tmp_path: Path,
) -> None:
    client = _OpenAIClient()
    transport = OpenAIResponsesTransport(
        client,
        options=MediaOptions(image=ImageModalityOptions(detail="low")),
        cache_path=tmp_path / "cache.json",
        namespace="openai:test",
    )
    first = await transport.resolve(b"png-bytes", "image/png", kind="image")
    second = await transport.resolve(b"png-bytes", "image/png", kind="image")

    assert first == {
        "type": "input_image",
        "file_id": "file-openai-1",
        "detail": "low",
    }
    assert second == first
    assert len(client.files.calls) == 1


@pytest.mark.asyncio
async def test_anthropic_file_transport_returns_image_file_block(
    tmp_path: Path,
) -> None:
    client = _AnthropicClient()
    transport = AnthropicFileTransport(
        client,
        options=MediaOptions(),
        cache_path=tmp_path / "cache.json",
        namespace="anthropic:test",
    )
    block = await transport.resolve(b"png-bytes", "image/png", kind="image")

    assert block == {"type": "image", "file_id": "file-anthropic-1"}
    assert len(client.files.calls) == 1


@pytest.mark.asyncio
async def test_gemini_file_transport_returns_file_block(tmp_path: Path) -> None:
    client = _GeminiClient()
    transport = GeminiFileTransport(
        client,
        options=MediaOptions(),
        cache_path=tmp_path / "cache.json",
        namespace="gemini:test",
    )
    block = await transport.resolve(b"png-bytes", "image/png", kind="image")

    assert block == {
        "type": "file",
        "file_id": "https://generativelanguage.test/files/1",
        "mime_type": "image/png",
    }
    assert len(client.aio.files.calls) == 1


@pytest.mark.asyncio
async def test_gemini_audio_uses_file_api(tmp_path: Path) -> None:
    client = _GeminiClient()
    transport = GeminiFileTransport(
        client,
        options=MediaOptions(),
        cache_path=tmp_path / "cache.json",
        namespace="gemini:audio",
    )
    block = await transport.resolve(b"wav", "audio/wav", kind="audio")
    assert block == {
        "type": "file",
        "file_id": "https://generativelanguage.test/files/1",
        "mime_type": "audio/wav",
    }
    assert client.aio.files.calls[0]["config"]["display_name"].endswith(".wav")


@pytest.mark.asyncio
async def test_gemini_video_waits_for_active_before_returning_file_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import liorium.agent.runtime.media_transport as transport_module

    class ProcessingFiles:
        def __init__(self) -> None:
            self.get_names: list[str] = []

        async def upload(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                uri="https://generativelanguage.test/files/video-1",
                name="files/video-1",
                state="PROCESSING",
            )

        async def get(self, *, name: str) -> Any:
            self.get_names.append(name)
            return SimpleNamespace(
                uri="https://generativelanguage.test/files/video-1",
                name=name,
                state=SimpleNamespace(name="ACTIVE"),
            )

    files = ProcessingFiles()
    client = SimpleNamespace(aio=SimpleNamespace(files=files))
    monkeypatch.setattr(transport_module, "_GEMINI_POLL_INTERVAL_SECONDS", 0)
    transport = GeminiFileTransport(
        client,
        options=MediaOptions(),
        cache_path=tmp_path / "cache.json",
        namespace="gemini:video",
    )

    block = await transport.resolve(b"mp4", "video/mp4", kind="video")
    assert files.get_names == ["files/video-1"]
    assert block == {
        "type": "file",
        "file_id": "https://generativelanguage.test/files/video-1",
        "mime_type": "video/mp4",
    }


def test_build_media_transport_formats_and_cache_keys(tmp_path: Path) -> None:
    chat = type("ChatOpenAI", (), {"use_responses_api": False})()
    assert (
        build_media_transport(
            chat,
            MediaOptions(),
            cache_path=tmp_path / "cache.json",
        )
        is None
    )

    response_model = type(
        "ChatOpenAI",
        (),
        {"use_responses_api": True, "root_async_client": _OpenAIClient()},
    )()
    transport = build_media_transport(
        response_model,
        MediaOptions(image=ImageModalityOptions(file_api=False)),
        cache_path=tmp_path / "cache.json",
    )
    assert isinstance(transport, OpenAIResponsesTransport)


@pytest.mark.asyncio
async def test_cache_key_separates_kind_and_mime(tmp_path: Path) -> None:
    client = _GeminiClient()
    transport = GeminiFileTransport(
        client,
        options=MediaOptions(),
        cache_path=tmp_path / "cache.json",
        namespace="gemini:key",
    )
    await transport.resolve(b"same-bytes", "image/png", kind="image")
    await transport.resolve(b"same-bytes", "audio/wav", kind="audio")
    await transport.resolve(b"same-bytes", "audio/wav", kind="audio")
    assert len(client.aio.files.calls) == 2
