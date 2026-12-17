"""VAD 分块回归：禁止按 0.5s 音频块逐块调用 ASR。"""

from __future__ import annotations

import numpy as np
from liorium.video.audio_vad import VadChunker


def _tone(ms: int, *, amplitude: float = 0.2) -> np.ndarray:
    count = 16_000 * ms // 1000
    wave = np.sin(2 * np.pi * 440 * np.arange(count) / 16_000)
    return (wave * amplitude).astype(np.float32)


def _feed_blocks(chunker: VadChunker, samples: np.ndarray, block_ms: int = 500):
    chunks = []
    step = 16_000 * block_ms // 1000
    for start in range(0, len(samples), step):
        part = samples[start : start + step]
        if part.size:
            chunks.extend(chunker.feed(part, start_ms=start * 1000 // 16_000))
    chunks.extend(chunker.finish())
    return chunks


def test_vad_does_not_emit_every_audio_block() -> None:
    samples = np.concatenate([_tone(3_000), np.zeros(16_000 * 2, dtype=np.float32), _tone(3_000)])
    chunks = _feed_blocks(VadChunker(), samples)
    assert 1 <= len(chunks) <= 3
    assert all(chunk.duration_ms >= 1_000 for chunk in chunks)
    assert sum(chunk.duration_ms for chunk in chunks) >= 6_000


def test_vad_long_speech_is_capped_at_max_block() -> None:
    samples = _tone(25_000)
    chunks = _feed_blocks(VadChunker(), samples)
    assert len(chunks) >= 2
    assert all(1_000 <= chunk.duration_ms <= 20_000 for chunk in chunks)


def test_vad_pause_creates_sentence_aligned_chunk() -> None:
    samples = np.concatenate(
        [_tone(1_000), np.zeros(16_000 * 3, dtype=np.float32), _tone(1_000)]
    )
    chunks = _feed_blocks(VadChunker(), samples)
    assert chunks
    assert all(chunk.duration_ms >= 500 for chunk in chunks)
    assert all(chunk.duration_ms <= 20_000 for chunk in chunks)


def test_vad_one_hour_does_not_create_per_block_calls() -> None:
    chunker = VadChunker(keep_samples=False)
    block = _tone(500)
    chunks = []
    for index in range(7_200):
        chunks.extend(chunker.feed(block, start_ms=index * 500))
    chunks.extend(chunker.finish())
    assert 170 <= len(chunks) <= 190
    assert all(chunk.duration_ms <= 20_000 for chunk in chunks)
