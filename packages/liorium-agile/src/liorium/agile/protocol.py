"""host ↔ worker 控制通道：loopback TCP + 长度帧 + pickle + token 握手。

为什么是 pickle：worker 与宿主处于**同一信任域**（完整 Python，与 ``execute`` 同级），
控制通道只承载宿主自己造的对象；这不是恶意代码沙箱（见计划 §11）。

帧格式：``4 字节大端长度 + pickle 载荷``。长度上限 ``MAX_FRAME`` 防止一个坏帧
把父进程内存吃光。
"""

from __future__ import annotations

import asyncio
import pickle
import struct
from typing import Any

MAX_FRAME = 64 * 1024 * 1024
_HEADER = struct.Struct(">I")


class ProtocolError(RuntimeError):
    """帧非法 / 对端关闭 / 版本不一致。"""


async def write_frame(writer: asyncio.StreamWriter, payload: Any) -> None:
    """发送一帧；序列化失败直接抛（调用方决定是错误帧还是断连）。"""
    data = pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > MAX_FRAME:
        raise ProtocolError(f"帧过大: {len(data)} > {MAX_FRAME}")
    writer.write(_HEADER.pack(len(data)) + data)
    await writer.drain()


async def read_frame(
    reader: asyncio.StreamReader, *, timeout: float | None = None
) -> Any:
    """读一帧；对端关闭抛 :class:`ProtocolError`（``EOFError`` 语义）。"""

    async def _read() -> Any:
        header = await reader.readexactly(_HEADER.size)
        (size,) = _HEADER.unpack(header)
        if size > MAX_FRAME:
            raise ProtocolError(f"帧过大: {size} > {MAX_FRAME}")
        data = await reader.readexactly(size)
        try:
            return pickle.loads(data)  # noqa: S301 - 同信任域控制通道
        except Exception as exc:  # noqa: BLE001 - 坏帧要变成协议错误
            raise ProtocolError(f"帧反序列化失败: {type(exc).__name__}: {exc}") from exc

    if timeout is None:
        return await _read()
    try:
        return await asyncio.wait_for(_read(), timeout)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise ProtocolError(f"读帧超时（{timeout}s）") from exc


async def read_frame_or_none(reader: asyncio.StreamReader) -> Any:
    """读到 EOF 返回 ``None``（读循环用；坏帧仍抛 ``ProtocolError``）。"""
    try:
        return await read_frame(reader)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None


def error_payload(exc: BaseException) -> dict[str, Any]:
    """异常 → 可传输的错误描述（不带 traceback，细节走日志）。"""
    return {
        "type": type(exc).__name__,
        "message": str(exc),
    }


def exception_from(payload: dict[str, Any] | None) -> RuntimeError:
    """错误描述 → 异常（host / worker 都只需 ``RuntimeError`` 语义）。"""
    data = payload or {}
    name = str(data.get("type") or "AgileError")
    message = str(data.get("message") or "")
    return RuntimeError(f"{name}: {message}" if message else name)


__all__ = [
    "MAX_FRAME",
    "ProtocolError",
    "error_payload",
    "exception_from",
    "read_frame",
    "read_frame_or_none",
    "write_frame",
]
