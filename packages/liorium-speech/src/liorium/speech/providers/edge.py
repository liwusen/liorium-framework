"""Edge TTS provider：本地 ``edge-tts`` 库，主进程合成到临时 mp3。"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path

from ..config import EdgeTtsConfig, SpeechConfig
from ..errors import (
    SpeechConfigError,
    SpeechNetworkError,
    SpeechRateLimitError,
    SpeechUnavailableError,
)
from ..types import AudioResult
from . import base

log = logging.getLogger("liorium.speech.providers.edge")

_SYNTHESIS_TIMEOUT = 120.0


def _normalize_rate(value: str) -> str:
    """edge-tts 要求 ``+0%`` 形式。"""
    text = str(value or "0%").strip()
    if re.fullmatch(r"[+-]\d+%", text):
        return text
    if re.fullmatch(r"\d+%", text):
        return "+" + text
    raise SpeechConfigError(f"Edge TTS rate 格式非法: {text!r}（示例: +0% / -10%）")


def _normalize_pitch(value: str) -> str:
    """edge-tts 要求 ``+0Hz``；配置默认的 ``0%`` 视为 0Hz。"""
    text = str(value or "0%").strip()
    if re.fullmatch(r"[+-]\d+Hz", text):
        return text
    if re.fullmatch(r"\d+Hz", text):
        return "+" + text
    if re.fullmatch(r"[+-]?\d+%", text):
        sign = "" if text[0] in "+-" else "+"
        return f"{sign}{text.rstrip('%')}Hz"
    raise SpeechConfigError(f"Edge TTS pitch 格式非法: {text!r}（示例: +0Hz / -10Hz）")


def _is_rate_limited(exc: BaseException) -> bool:
    for attr in ("status", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value == 429
    return "429" in str(exc)


class EdgeProvider:
    """使用 ``edge_tts.Communicate`` 合成；429 指数退避重试。"""

    name = "edge"

    def __init__(self, cfg: EdgeTtsConfig, *, speech: SpeechConfig) -> None:
        self.cfg = cfg
        self.speech = speech

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult:
        payload = base.require_text(text)
        try:
            import edge_tts
        except ImportError as exc:
            raise SpeechUnavailableError(
                "未安装 edge-tts；请执行 pip install liorium[speech]"
            ) from exc

        voice = self.cfg.voice.strip() or "zh-CN-XiaoxiaoNeural"
        rate = _normalize_rate(self.cfg.rate)
        pitch = _normalize_pitch(self.cfg.pitch)

        fd, tmp_name = tempfile.mkstemp(suffix=".mp3", prefix="liorium-edge-")
        os.close(fd)
        try:

            async def synthesize_once() -> None:
                # 每次重试都新建 Communicate，避免复用失败连接的状态。
                communicate = edge_tts.Communicate(payload, voice, rate=rate, pitch=pitch)
                try:
                    await _save_with_timeout(communicate, tmp_name)
                except SpeechRateLimitError:
                    raise
                except TimeoutError as exc:
                    raise SpeechNetworkError(f"Edge TTS 超时 ({_SYNTHESIS_TIMEOUT:.0f}s)") from exc
                except Exception as exc:
                    if _is_rate_limited(exc):
                        raise SpeechRateLimitError(f"Edge TTS 429: {base.snippet(exc)}") from exc
                    raise

            try:
                await base.with_rate_limit_retry(synthesize_once, label="Edge TTS")
            except (SpeechRateLimitError, SpeechNetworkError, SpeechConfigError):
                raise
            except Exception as exc:
                raise SpeechNetworkError(f"Edge TTS 合成失败: {exc}") from exc

            audio = Path(tmp_name).read_bytes()
            if not audio:
                raise SpeechNetworkError("Edge TTS 未生成音频内容")
            return audio, "audio/mpeg"
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


async def _save_with_timeout(communicate: object, path: str) -> None:
    import asyncio

    save = getattr(communicate, "save")
    await asyncio.wait_for(save(path), timeout=_SYNTHESIS_TIMEOUT)


__all__ = ["EdgeProvider"]
