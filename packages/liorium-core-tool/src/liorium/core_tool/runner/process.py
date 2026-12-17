"""子进程公共工具：解码 / 进程树终止。"""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Mapping

from liorium.core.log import get_logger

logger = get_logger("core_tool.runner.process")


_UTF8_ENV = {
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
}


def ensure_utf8_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """返回强制 UTF-8 的环境变量副本；覆盖用户/宿主的旧编码设置。"""

    merged = dict(env or {})
    merged.update(_UTF8_ENV)
    return merged


def decode_output(raw: bytes) -> str:
    """统一按 UTF-8 解码；非法字节用 U+FFFD，绝不按系统代码页猜测。"""

    return raw.decode("utf-8", errors="replace") if raw else ""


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


__all__ = ["decode_output", "ensure_utf8_env", "terminate_process"]
