"""帧协议：roundtrip、上限、异常快照。"""

from __future__ import annotations

import asyncio

import pytest
from liorium.processor import protocol as proto
from liorium.processor.errors import ProcessorFrameError


async def test_frame_roundtrip_over_tcp() -> None:
    received: list[object] = []
    done = asyncio.Event()

    async def _handler(reader, writer):
        received.append(await proto.recv_frame(reader))
        writer.close()
        done.set()

    server = await asyncio.start_server(_handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    await proto.send_frame(writer, proto.InvokeOp(req_id=7, data={"audio": b"\x00\x01", "n": 3}))
    await asyncio.wait_for(done.wait(), 5)
    writer.close()
    server.close()
    await server.wait_closed()

    got = received[0]
    assert isinstance(got, proto.InvokeOp)
    assert got.req_id == 7
    assert got.data == {"audio": b"\x00\x01", "n": 3}


def test_stream_frames_roundtrip() -> None:
    async def _roundtrip(frame: object) -> object:
        reader = asyncio.StreamReader()
        reader.feed_data(proto.pack_frame(frame))
        reader.feed_eof()
        return await proto.recv_frame(reader)

    async def _run() -> None:
        invite = proto.InvokeOp(req_id=11, data={"x": 1}, stream=True)
        cancel = proto.CancelOp(req_id=11)
        item = proto.StreamItem(req_id=11, sequence=0, value={"i": 0})
        done = proto.StreamDone(req_id=11)
        for frame in (invite, cancel, item, done):
            assert await _roundtrip(frame) == frame
        assert proto.InvokeOp(req_id=1, data=None).stream is False

    asyncio.run(_run())


def test_frame_size_limit_is_enforced(monkeypatch) -> None:
    monkeypatch.setattr(proto, "MAX_FRAME_BYTES", 16)
    with pytest.raises(ProcessorFrameError):
        proto.pack_frame(b"x" * 64)


async def test_recv_frame_rejects_oversized_declared_length(monkeypatch) -> None:
    """非法帧（声明长度超限）必须解码失败，而不是分配 256MB。"""
    reader = asyncio.StreamReader()
    reader.feed_data(proto._HEADER.pack(1 << 30))
    reader.feed_eof()
    with pytest.raises(ProcessorFrameError):
        await proto.recv_frame(reader)


async def test_recv_frame_rejects_broken_payload() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(proto._HEADER.pack(5) + b"not-a-pickle")
    reader.feed_eof()
    with pytest.raises(ProcessorFrameError):
        await proto.recv_frame(reader)


def test_error_info_from_exception_keeps_type_and_traceback() -> None:
    try:
        raise ValueError("坏输入")
    except ValueError as exc:
        info = proto.ErrorInfo.from_exception(exc)

    assert info.type == "ValueError"
    assert info.message == "坏输入"
    assert "ValueError: 坏输入" in info.traceback


def test_exception_hierarchy_and_payloads() -> None:
    from liorium.processor import errors

    for exc in (
        errors.ProcessorNotFoundError,
        errors.ProcessorStartError,
        errors.ProcessorNotReadyError,
        errors.ProcessorTimeoutError,
        errors.ProcessorCrashedError,
        errors.ProcessorConfigMismatchError,
        errors.ProcessorInvokeError,
        errors.ProcessorLeaseError,
        errors.ProcessorFrameError,
    ):
        assert issubclass(exc, errors.ProcessorError)

    not_found = errors.ProcessorNotFoundError("ECHO")
    assert not_found.name == "ECHO"
    assert "ECHO" in str(not_found)

    start_error = errors.ProcessorStartError(
        "启动失败",
        last_error="ModuleNotFoundError: torch",
        logs=[{"level": "ERROR", "message": "boom"}],
    )
    assert start_error.last_error == "ModuleNotFoundError: torch"
    assert start_error.logs == [{"level": "ERROR", "message": "boom"}]

    timeout = errors.ProcessorTimeoutError("start 超时", phase="start")
    assert timeout.phase == "start"

    crashed = errors.ProcessorCrashedError("worker 退出了", exit_code=7)
    assert crashed.exit_code == 7

    invoke_error = errors.ProcessorInvokeError(
        "调用失败", error_type="ValueError", traceback_text="Traceback ..."
    )
    assert invoke_error.error_type == "ValueError"
    assert invoke_error.traceback_text == "Traceback ..."
