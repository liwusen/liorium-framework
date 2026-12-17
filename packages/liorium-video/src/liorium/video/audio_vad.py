"""流式语音活动检测（VAD）分块。

pipeline 只负责时间轴；本模块把连续 16 kHz 单声道音频按语音停顿切成有界块：
- 语音开始后累计，优先在停顿处结束；
- 单块不超过 ``max_block_ms``，避免一次 ASR 超时；
- 块间不按固定 0.5s/1s 切，避免把词切成“并通过。”这类碎片；
- 只在当前块内保留 PCM，处理完立即释放。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

_EPS = 1e-9


@dataclass(slots=True)
class VadChunk:
    """一段已闭合的 ASR 音频；``samples`` 可在写盘后立即丢弃。"""

    start_ms: int
    end_ms: int
    samples: np.ndarray | None = None

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)


@dataclass(slots=True)
class VadChunker:
    """有界 PCM 的流式 VAD。

    语音阈值使用块内 10% 分位的自适应噪声底，并以绝对地板兜底。块在以下任一
    条件闭合：达到目标时长且遇到停顿、静音超过 ``max_silence_ms``、或达到
    ``max_block_ms``。块长始终受上限约束。
    """

    sample_rate: int = 16_000
    frame_ms: int = 20
    vad_floor_dbfs: float = -45.0
    vad_gain_db: float = 8.0
    min_speech_ms: int = 120
    sentence_gap_ms: int = 300
    padding_ms: int = 200
    target_ms: int = 10_000
    max_silence_ms: int = 2_000
    max_block_ms: int = 20_000
    min_chunk_ms: int = 500
    keep_samples: bool = True
    _samples: list[np.ndarray] = field(default_factory=list)
    _start_ms: int | None = None
    _last_speech_end_ms: int | None = None
    _speech_run_ms: int = 0
    _noise_db: float = -60.0
    _active: bool = False

    def __post_init__(self) -> None:
        if self.sample_rate != 16_000:
            raise ValueError("VAD 只接受 16 kHz 单声道音频")
        self.frame_ms = max(5, int(self.frame_ms))
        self.target_ms = max(self.min_chunk_ms, int(self.target_ms))
        self.max_block_ms = max(self.target_ms, int(self.max_block_ms))

    def feed(self, samples: np.ndarray, *, start_ms: int) -> list[VadChunk]:
        """喂入一块 PCM，返回本块内闭合的 VAD 块。"""

        array = np.asarray(samples, dtype=np.float32).reshape(-1)
        if array.size == 0:
            return []
        frame_size = max(1, int(self.sample_rate * self.frame_ms / 1000))
        count = array.size // frame_size
        if count == 0:
            return []
        frames = array[: count * frame_size].reshape(count, frame_size)
        db = 20.0 * np.log10(np.maximum(np.sqrt(np.mean(frames * frames, axis=1) + _EPS), 1e-7))
        noise = float(np.percentile(db, 10))
        self._noise_db = min(self._noise_db, noise)
        threshold = max(float(self.vad_floor_dbfs), self._noise_db + float(self.vad_gain_db))
        speech = db > threshold

        block_end = int(start_ms) + int(round(array.size * 1000 / self.sample_rate))
        # 允许从一个块中间开始；保留最多一个音频块的预卷。
        if not self._active:
            if not bool(speech.any()):
                return []
            self._active = True
            self._start_ms = int(start_ms)
            self._samples = []
            self._last_speech_end_ms = None
            self._speech_run_ms = 0

        self._samples.append(array)
        for index, is_speech in enumerate(speech):
            frame_start = int(start_ms) + index * self.frame_ms
            frame_end = min(block_end, frame_start + self.frame_ms)
            if is_speech:
                self._speech_run_ms += self.frame_ms
                if self._speech_run_ms >= self.min_speech_ms:
                    self._last_speech_end_ms = frame_end
            else:
                self._speech_run_ms = 0

        chunks: list[VadChunk] = []
        start = int(self._start_ms) if self._start_ms is not None else block_end
        if self._last_speech_end_ms is None:
            # 只有短促噪声：超过 max 就丢弃，避免无限累积。
            if block_end - start >= self.max_block_ms:
                self._reset()
            return chunks

        duration = block_end - start
        silence = block_end - self._last_speech_end_ms
        close_end: int | None = None
        if duration >= self.max_block_ms:
            close_end = min(
                block_end,
                max(start, self._last_speech_end_ms + self.padding_ms),
            )
        elif duration >= self.target_ms and silence >= self.sentence_gap_ms:
            close_end = min(block_end, self._last_speech_end_ms + self.padding_ms)
        elif silence >= self.max_silence_ms and duration >= self.min_chunk_ms:
            close_end = min(block_end, self._last_speech_end_ms + self.padding_ms)
        if close_end is not None and close_end > start:
            chunk = self._close(close_end)
            if chunk is not None:
                chunks.append(chunk)
        return chunks

    def finish(self) -> list[VadChunk]:
        """在当前片段结束处强制闭合未完成块。"""

        if not self._active or self._last_speech_end_ms is None:
            self._reset()
            return []
        end = int(self._last_speech_end_ms) + self.padding_ms
        if self._start_ms is not None:
            end = max(end, int(self._start_ms) + 1)
        chunk = self._close(end)
        self._reset()
        return [chunk] if chunk is not None else []

    def _close(self, end_ms: int) -> VadChunk | None:
        if self._start_ms is None or not self._samples:
            return None
        start = int(self._start_ms)
        merged = np.concatenate(self._samples) if len(self._samples) > 1 else self._samples[0]
        max_samples = int(round((end_ms - start) * self.sample_rate / 1000))
        if max_samples > 0:
            merged = merged[:max_samples]
        end = start + int(round(merged.size * 1000 / self.sample_rate))
        if end - start < self.min_chunk_ms:
            self._reset()
            return None
        chunk = VadChunk(
            start_ms=start,
            end_ms=end,
            samples=merged if self.keep_samples else None,
        )
        self._reset()
        return chunk

    def _reset(self) -> None:
        self._samples = []
        self._start_ms = None
        self._last_speech_end_ms = None
        self._speech_run_ms = 0
        self._active = False


def vad_options(config: Any) -> dict[str, Any]:
    """从 ResolvedConfig/options 生成 VAD 参数；保留旧配置兼容。"""

    asr = getattr(config, "options", config).asr
    return {
        "min_speech_ms": getattr(asr, "min_speech_ms", 120),
        "sentence_gap_ms": getattr(asr, "sentence_gap_ms", 300),
        "padding_ms": getattr(asr, "padding_ms", 200),
        "target_ms": getattr(asr, "target_ms", 10_000),
        "max_silence_ms": getattr(asr, "max_silence_ms", 2_000),
        "max_block_ms": getattr(asr, "max_block_ms", 20_000),
        "min_chunk_ms": getattr(asr, "min_chunk_ms", 500),
    }


__all__ = ["VadChunk", "VadChunker", "vad_options"]
