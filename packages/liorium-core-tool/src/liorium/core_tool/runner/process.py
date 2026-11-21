"""子进程公共工具：解码 / 进程树终止。"""

from __future__ import annotations

import asyncio
import locale
import os
import signal

from liorium.core.log import get_logger

logger = get_logger("core_tool.runner.process")


def decode_output(raw: bytes) -> str:
    """UTF-8 → 本地区域编码 → replace。"""
    if not raw:
        return ""
    for encoding in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


async def terminate_process(proc: asyncio.subprocess.Process) -> None:
    """杀掉整个进程树并回收（Windows ``taskkill /T /F``；POSIX 进程组）。"""
    if proc.returncode is not None:
        return
    try:
        if os.name == "nt" and proc.pid:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=10)
            except (TimeoutError, asyncio.TimeoutError):
                killer.kill()
                await asyncio.wait_for(killer.wait(), timeout=5)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, AttributeError):
                proc.kill()
    except Exception as exc:  # pragma: no cover - 终止失败只能记录
        logger.warning("终止子进程失败: %s", exc)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("子进程回收超时（pid=%s）", proc.pid)


__all__ = ["decode_output", "terminate_process"]
