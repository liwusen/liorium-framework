"""``audio_convert``：ffmpeg 转码到 WAV 与不可用时的降级。"""

from __future__ import annotations

import io
import wave

import pytest
from liorium.agent.runtime.audio_convert import find_ffmpeg, transcode_to_wav


def _silent_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\x00\x00" * 1600)
    return buffer.getvalue()


def test_transcode_empty_or_missing_ffmpeg(monkeypatch) -> None:
    assert transcode_to_wav(b"", "audio/amr") is None
    monkeypatch.setattr("liorium.agent.runtime.audio_convert.find_ffmpeg", lambda: None)
    assert transcode_to_wav(_silent_wav(), "audio/wav") is None


def test_transcode_produces_wav_when_ffmpeg_available() -> None:
    if find_ffmpeg() is None:
        pytest.skip("ffmpeg 不在 PATH（可设置 LIORIUM_FFMPEG）")
    converted = transcode_to_wav(_silent_wav(), "audio/wav")
    assert converted is not None
    assert converted.startswith(b"RIFF") and converted[8:12] == b"WAVE"
    assert len(converted) > 44
    with wave.open(io.BytesIO(converted), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getframerate() == 16000


def test_transcode_invalid_bytes_returns_none() -> None:
    if find_ffmpeg() is None:
        pytest.skip("ffmpeg 不在 PATH（可设置 LIORIUM_FFMPEG）")
    assert transcode_to_wav(b"not an audio stream", "audio/amr") is None
