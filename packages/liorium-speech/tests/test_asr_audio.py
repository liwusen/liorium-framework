"""ASR 音频解码：16 kHz 单声道、重采样与缺依赖错误。"""

from __future__ import annotations

import io
import sys
import wave

import numpy as np
import pytest

from liorium.speech.asr import audio as audio_mod
from liorium.speech.errors import SpeechError, SpeechUnavailableError

from _speech_fixtures import install_fake_module


def _wav_bytes(*, sample_rate: int = 8000, channels: int = 2, frames: int = 800) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        samples = (np.arange(frames * channels) % 1000).astype(np.int16)
        handle.writeframes(samples.tobytes())
    return buffer.getvalue()


def _fake_soundfile_read(data, dtype=None, always_2d=False):
    with wave.open(data, "rb") as handle:
        channels = handle.getnchannels()
        sample_rate = handle.getframerate()
        frames = handle.getnframes()
        payload = handle.readframes(frames)
    samples = np.frombuffer(payload, dtype=np.int16).astype(np.float32) / 32768.0
    samples = samples.reshape(-1, channels)
    return samples, sample_rate


def _install_fake_soundfile(monkeypatch: pytest.MonkeyPatch, read=_fake_soundfile_read) -> None:
    install_fake_module(monkeypatch, "soundfile", read=read)


def test_decode_resamples_8k_stereo_to_16k_mono(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int, int]] = []

    def fake_resample(samples: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
        calls.append((samples.ndim, orig_sr, target_sr))
        return np.repeat(samples, target_sr // orig_sr)

    _install_fake_soundfile(monkeypatch)
    install_fake_module(monkeypatch, "librosa", resample=fake_resample)

    decoded = audio_mod.decode_audio(_wav_bytes(), "voice.wav")

    assert decoded.dtype == np.float32
    assert decoded.ndim == 1
    assert decoded.shape == (1600,)
    assert calls == [(1, 8000, 16000)]


def test_decode_16k_mono_skips_resampling(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_read(data: bytes):
        return np.linspace(-0.5, 0.5, 16000, dtype=np.float32).reshape(-1, 1), 16000

    def no_resample(*args, **kwargs):
        raise AssertionError("16k 音频不应重采样")

    monkeypatch.setattr(audio_mod, "_read_audio", fake_read)
    monkeypatch.setattr(audio_mod, "_resample", no_resample)

    decoded = audio_mod.decode_audio(b"whatever")

    assert decoded.shape == (16000,)
    assert decoded.flags["C_CONTIGUOUS"]
    assert decoded.dtype == np.float32


def test_missing_soundfile_raises_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "soundfile", None)

    with pytest.raises(SpeechUnavailableError, match="pip install soundfile"):
        audio_mod.decode_audio(b"audio", "x.wav")


def test_missing_librosa_raises_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_read(data: bytes):
        return np.zeros((800, 1), dtype=np.float32), 8000

    monkeypatch.setattr(audio_mod, "_read_audio", fake_read)
    monkeypatch.setitem(sys.modules, "librosa", None)

    with pytest.raises(SpeechUnavailableError, match="pip install librosa"):
        audio_mod.decode_audio(b"audio", "x.wav")


def test_invalid_audio_wraps_backend_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_read(data, dtype=None, always_2d=False):
        raise ValueError("not a wav")

    _install_fake_soundfile(monkeypatch, broken_read)

    with pytest.raises(SpeechError, match="无法解码音频.*bad.wav"):
        audio_mod.decode_audio(b"not audio", "bad.wav")


def test_empty_audio_is_rejected() -> None:
    with pytest.raises(SpeechError, match="不能为空"):
        audio_mod.decode_audio(b"", "empty.wav")


def test_empty_samples_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        audio_mod,
        "_read_audio",
        lambda data: (np.zeros((0, 1), dtype=np.float32), 16000),
    )

    with pytest.raises(SpeechError, match="没有有效采样"):
        audio_mod.decode_audio(b"x", "silent.wav")
