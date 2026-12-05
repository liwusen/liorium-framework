"""ASR 音频解码：soundfile 读文件，librosa 重采样到 16 kHz 单声道 float32。

两个库都按需惰性 import：没装时只在真正解码时抛 :class:`SpeechUnavailableError`，
不影响 ``import liorium.speech`` 或云端 ASR。
"""

from __future__ import annotations

import io
import logging

import numpy as np

from ..errors import SpeechError, SpeechUnavailableError

log = logging.getLogger("liorium.speech.asr.audio")

#: ASR 统一采样率
SAMPLE_RATE = 16000

_AUDIO_EXTRA = "pip install 'liorium-speech[audio]'"


def _import_soundfile():
    try:
        import soundfile
    except ModuleNotFoundError as exc:
        raise SpeechUnavailableError(
            f"本地 ASR 需要 soundfile 解码音频：pip install soundfile（或 {_AUDIO_EXTRA}）"
        ) from exc
    return soundfile


def _import_librosa():
    try:
        import librosa
    except ModuleNotFoundError as exc:
        raise SpeechUnavailableError(
            f"音频重采样需要 librosa：pip install librosa（或 {_AUDIO_EXTRA}）"
        ) from exc
    return librosa


def _read_audio(data: bytes) -> tuple[np.ndarray, int]:
    """读成 ``(frames, channels)`` float32；测试可 monkeypatch。"""
    soundfile = _import_soundfile()
    try:
        samples, sample_rate = soundfile.read(
            io.BytesIO(data),
            dtype="float32",
            always_2d=True,
        )
    except Exception as exc:  # soundfile 的异常类型跨版本不稳定
        raise SpeechError(
            f"无法解码音频（支持 wav/flac/ogg；mp3 需要较新的 libsndfile）: {exc}"
        ) from exc
    return np.asarray(samples, dtype=np.float32), int(sample_rate)


def _resample(samples: np.ndarray, sample_rate: int, target: int = SAMPLE_RATE) -> np.ndarray:
    """单声道重采样；测试可 monkeypatch。"""
    librosa = _import_librosa()
    resampled = librosa.resample(samples, orig_sr=int(sample_rate), target_sr=int(target))
    return np.asarray(resampled, dtype=np.float32)


def decode_audio(data: bytes, filename: str = "audio.wav") -> np.ndarray:
    """把音频字节解码成 16 kHz 单声道 float32 一维数组。"""
    raw = bytes(data or b"")
    if not raw:
        raise SpeechError(f"ASR 音频不能为空: {filename}")

    try:
        samples, sample_rate = _read_audio(raw)
    except SpeechUnavailableError:
        raise
    except SpeechError as exc:
        raise SpeechError(f"{exc}（文件: {filename}）") from exc
    if samples.ndim != 2 or samples.shape[0] == 0:
        raise SpeechError(f"音频没有有效采样: {filename}")
    mono = samples.mean(axis=1) if samples.shape[1] > 1 else samples[:, 0]
    mono = np.asarray(mono, dtype=np.float32)
    if sample_rate != SAMPLE_RATE:
        if sample_rate <= 0:
            raise SpeechError(f"音频采样率非法: {sample_rate} ({filename})")
        mono = _resample(mono, sample_rate)
    if mono.size == 0:
        raise SpeechError(f"音频重采样后为空: {filename}")
    return np.ascontiguousarray(mono, dtype=np.float32)


__all__ = ["SAMPLE_RATE", "decode_audio"]
