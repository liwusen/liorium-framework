"""音频转码：把 provider 不原生支持的音频转成 WAV（单声道 16 kHz）。

只依赖系统 FFmpeg（``LIORIUM_FFMPEG`` 优先，其次 ``PATH`` 上的 ``ffmpeg``）。
找不到可执行文件 / 解码失败 / 输出为空返回 ``None``，由 ``mm_bridge`` 明确降级为
文本提示，不把原始字节盲发给 provider。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from liorium.core.log import get_logger
from liorium.core.media import extension_for_mime

log = get_logger("liorium.agent.audio_convert")

TARGET_MIME = "audio/wav"
TARGET_FORMAT = "wav"
TARGET_SAMPLE_RATE = 16000
_TIMEOUT_SECONDS = 60.0


def find_ffmpeg() -> str | None:
    """定位 ffmpeg；``LIORIUM_FFMPEG`` 显式指定优先，否则查 ``PATH``。"""
    override = os.environ.get("LIORIUM_FFMPEG", "").strip()
    if override:
        candidate = shutil.which(override) or override
        return candidate if Path(candidate).is_file() else None
    return shutil.which("ffmpeg")


def transcode_to_wav(data: bytes, mime: str = "") -> bytes | None:
    """把任意 FFmpeg 可解码的音频字节转成 WAV；失败返回 ``None``。"""
    if not data:
        return None
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        log.warning("音频转码不可用：找不到 ffmpeg（可设置 LIORIUM_FFMPEG）")
        return None
    suffix = f".{extension_for_mime(mime)}" if mime else ".bin"
    try:
        with tempfile.TemporaryDirectory(prefix="liorium-audio-") as td:
            source = Path(td) / f"input{suffix}"
            target = Path(td) / "output.wav"
            source.write_bytes(data)
            command = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(TARGET_SAMPLE_RATE),
                "-f",
                TARGET_FORMAT,
                str(target),
            ]
            kwargs: dict[str, object] = {"stderr": subprocess.PIPE, "stdout": subprocess.DEVNULL}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                command,
                timeout=_TIMEOUT_SECONDS,
                check=False,
                **kwargs,  # type: ignore[arg-type]
            )
            if proc.returncode != 0 or not target.is_file():
                stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()[-240:]
                log.warning("ffmpeg 转码音频失败 mime=%s rc=%s: %s", mime, proc.returncode, stderr)
                return None
            converted = target.read_bytes()
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("ffmpeg 转码音频出错 mime=%s: %s", mime, exc)
        return None
    if len(converted) <= 44:
        log.warning("ffmpeg 转码音频输出为空 mime=%s", mime)
        return None
    return converted


__all__ = [
    "TARGET_FORMAT",
    "TARGET_MIME",
    "TARGET_SAMPLE_RATE",
    "find_ffmpeg",
    "transcode_to_wav",
]
