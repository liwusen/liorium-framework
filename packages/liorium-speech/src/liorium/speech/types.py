"""语音公共数据类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: TTS 合成结果：``(音频字节, MIME 类型)``。
AudioResult = tuple[bytes, str]


@dataclass(slots=True, frozen=True)
class TranscriptSegment:
    """ASR 句段：时间相对本次输入音频，毫秒整数，``0 <= start_ms <= end_ms``。"""

    start_ms: int
    end_ms: int
    text: str

    def __post_init__(self) -> None:
        for name in ("start_ms", "end_ms"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"TranscriptSegment.{name} 必须是整数毫秒: {value!r}")
        if self.start_ms < 0:
            raise ValueError(f"TranscriptSegment.start_ms 不能为负: {self.start_ms}")
        if self.start_ms > self.end_ms:
            raise ValueError(
                f"TranscriptSegment 起点晚于终点: {self.start_ms} > {self.end_ms}"
            )
        if not isinstance(self.text, str):
            raise ValueError(f"TranscriptSegment.text 必须是 str: {self.text!r}")


@dataclass(slots=True)
class Transcript:
    """ASR 转写结果。``text`` 已去首尾空白；无语音时为 ``""``。

    ``segments`` 为 ``None`` 表示 Provider 无时间能力；``()`` 表示有能力但本次无片段。
    ``raw`` 保留 Provider 原始内容；``segments`` 为 keyword-only，保持既有位置参数兼容。
    """

    text: str
    language: str | None = None
    raw: Any = field(default=None)
    segments: tuple[TranscriptSegment, ...] | None = field(default=None, kw_only=True)
