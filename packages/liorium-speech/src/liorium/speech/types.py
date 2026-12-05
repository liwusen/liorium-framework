"""语音公共数据类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: TTS 合成结果：``(音频字节, MIME 类型)``。
AudioResult = tuple[bytes, str]


@dataclass(slots=True)
class Transcript:
    """ASR 转写结果。``text`` 已去首尾空白；无语音时为 ``""``。"""

    text: str
    language: str | None = None
    raw: Any = field(default=None)
