# 从 FaustBot backend/faust_backend/processors 迁移；MIT（见仓库 NOTICE）。
"""Processor worker 子进程入口。

只由 ``ProcessorHandle`` 以**脚本路径**拉起（``python <site-packages>/liorium/processor/worker.py``），
不要手工调用。职责：连回父进程 → 握手 → 按需 setup → start → 串行处理
``InvokeOp`` → 收到 ``StopOp``/EOF 后 stop 并退出。

同步钩子（setup/start/invoke/stop）统一放进 ``asyncio.to_thread``，保证日志
发送与父进程指令读取在钩子执行期间仍然通畅。
"""

from __future__ import annotations

import os
import sys

if __package__ in {None, ""}:
    # 以脚本方式启动（ProcessorManager 就是这么拉起的）。解释器不会把脚本所在
    # 包的根放进 sys.path，这里手工补上：源码布局是 ``<pkg>/src``，安装布局是
    # ``site-packages``，两者都正好是 worker.py 往上第三层目录。
    _PKG_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _PKG_ROOT not in sys.path:
        sys.path.insert(0, _PKG_ROOT)
    from liorium.processor.worker import main as _main

    raise SystemExit(_main())

import argparse
import asyncio
import importlib
import importlib.util
import logging
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import protocol as proto
from .base import Processor, ProcessorContext, write_setup_marker
from .errors import ProcessorNotFoundError
from .registry import get_processor, register_processor

log = logging.getLogger("liorium.processor.worker")

#: ``next(generator)`` 用完的哨兵：``StopIteration`` 不能穿过 ``asyncio.to_thread``。
_EXHAUSTED = object()


def _next_stream_item(iterator: Any) -> Any:
    try:
        return next(iterator)
    except StopIteration:
        return _EXHAUSTED


def _close_stream(iterator: Any) -> None:
    close = getattr(iterator, "close", None)
    if close is not None:
        close()


class _Worker:
    """一个 worker 进程只承载一个 Processor 实例。"""

    def __init__(
        self,
        *,
        name: str,
        processor_cls: type[Processor],
        host: str,
        port: int,
        token: str,
        parent_pid: int,
    ) -> None:
        self.name = name
        self.processor = processor_cls()
        self.host = host
        self.port = port
        self.token = token
        self.parent_pid = parent_pid
        self.ctx: ProcessorContext | None = None
        self.active = False
        self.phase: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._log_queue: asyncio.Queue = asyncio.Queue()
        self._log_task: asyncio.Task | None = None
        self._stream_tasks: dict[int, asyncio.Task] = {}
        self._stream_cancels: dict[int, threading.Event] = {}

    # ── 日志 ──────────────────────────────────────────────

    def _sink(self, level: str, message: str) -> None:
        """``ctx.log`` 的落点。可能从 to_thread 的工作线程调用。"""
        loop = self._loop
        if loop is None:
            return
        message_obj = proto.LogMsg(
            ts=time.time(), level=str(level).upper(), message=str(message), source="ctx"
        )
        loop.call_soon_threadsafe(self._log_queue.put_nowait, message_obj)

    async def _log_writer(self) -> None:
        while True:
            msg = await self._log_queue.get()
            if msg is None:
                return
            await self._send(msg)

    async def _send(self, obj: Any) -> None:
        if self._writer is None:
            return
        await proto.send_frame(self._writer, obj)

    # ── 生命周期 ──────────────────────────────────────────

    def _make_ctx(self, op: proto.StartOp) -> ProcessorContext:
        data_dir = Path(op.data_dir).resolve() if op.data_dir else Path.cwd()
        data_dir.mkdir(parents=True, exist_ok=True)
        return ProcessorContext(
            name=self.name, data_dir=data_dir, config=op.config, log_sink=self._sink
        )

    async def _handle_start(self, op: proto.StartOp) -> None:
        ctx = self._make_ctx(op)
        self.ctx = ctx
        processor = self.processor
        if op.run_setup:
            self.phase = "setting_up"
            await self._send(proto.Phase(phase=self.phase))
            try:
                await asyncio.to_thread(processor.setup, ctx)
            except Exception as exc:  # noqa: BLE001 - 失败必须回到父进程
                await self._send(proto.StartFailed(error=proto.ErrorInfo.from_exception(exc)))
                return
            write_setup_marker(ctx.data_dir, processor.setup_fingerprint(dict(op.config)))
        self.phase = "starting"
        await self._send(proto.Phase(phase=self.phase))
        try:
            await asyncio.to_thread(processor.start, ctx)
        except Exception as exc:  # noqa: BLE001
            await self._send(proto.StartFailed(error=proto.ErrorInfo.from_exception(exc)))
            return
        self.active = True
        await self._send(
            proto.Started(
                setup_ran=bool(op.run_setup),
                fingerprint=processor.setup_fingerprint(dict(op.config)),
            )
        )

    async def _handle_invoke(self, op: proto.InvokeOp) -> None:
        if not self.active or self.ctx is None:
            await self._send(
                proto.Result(
                    req_id=op.req_id,
                    ok=False,
                    error=proto.ErrorInfo(
                        type="ProcessorNotReadyError", message="Processor 尚未 start 完成"
                    ),
                )
            )
            return
        try:
            value = await asyncio.to_thread(self.processor.invoke, self.ctx, op.data)
        except Exception as exc:  # noqa: BLE001
            await self._send(
                proto.Result(req_id=op.req_id, ok=False, error=proto.ErrorInfo.from_exception(exc))
            )
            return
        await self._send(proto.Result(req_id=op.req_id, ok=True, value=value))

    # ── 流式调用 ──────────────────────────────────────────

    async def _start_stream(self, op: proto.InvokeOp) -> None:
        """把流式请求变成受管 task：读循环立刻回来继续处理 CancelOp/StopOp。"""
        if not self.active or self.ctx is None:
            await self._send(
                proto.Result(
                    req_id=op.req_id,
                    ok=False,
                    error=proto.ErrorInfo(
                        type="ProcessorNotReadyError", message="Processor 尚未 start 完成"
                    ),
                )
            )
            return
        if op.req_id in self._stream_tasks:
            await self._send(
                proto.Result(
                    req_id=op.req_id,
                    ok=False,
                    error=proto.ErrorInfo(
                        type="ProcessorFrameError", message=f"流式请求 #{op.req_id} 重复"
                    ),
                )
            )
            return
        cancel = threading.Event()
        self._stream_cancels[op.req_id] = cancel
        task = asyncio.create_task(self._run_stream(op, cancel))
        self._stream_tasks[op.req_id] = task
        task.add_done_callback(lambda done: self._on_stream_done(op.req_id, done))

    def _on_stream_done(self, req_id: int, task: asyncio.Task) -> None:
        self._stream_tasks.pop(req_id, None)
        self._stream_cancels.pop(req_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._sink("ERROR", f"流式任务 #{req_id} 未处理异常: {exc}")

    def _cancel_stream(self, req_id: int) -> None:
        event = self._stream_cancels.get(int(req_id))
        if event is not None:
            event.set()

    async def _run_stream(self, op: proto.InvokeOp, cancel: threading.Event) -> None:
        ctx = self.ctx
        assert ctx is not None
        sequence = 0
        iterator: Any = None
        try:
            iterator = self.processor.invoke_stream(ctx, op.data, cancel)
            while True:
                item = await asyncio.to_thread(_next_stream_item, iterator)
                if item is _EXHAUSTED:
                    break
                if cancel.is_set():
                    break
                await self._send(
                    proto.StreamItem(req_id=op.req_id, sequence=sequence, value=item)
                )
                sequence += 1
            if cancel.is_set():
                await self._send(
                    proto.Result(
                        req_id=op.req_id,
                        ok=False,
                        error=proto.ErrorInfo(
                            type="ProcessorCancelledError", message="流式调用已取消"
                        ),
                    )
                )
            else:
                await self._send(proto.StreamDone(req_id=op.req_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 失败必须回到父进程
            try:
                await self._send(
                    proto.Result(
                        req_id=op.req_id, ok=False, error=proto.ErrorInfo.from_exception(exc)
                    )
                )
            except Exception:  # noqa: BLE001 - 通道已断，父进程会自行判定超时
                log.debug("流式请求 #%s 的错误帧发送失败: %s", op.req_id, exc)
        finally:
            if iterator is not None:
                try:
                    await asyncio.to_thread(_close_stream, iterator)
                except Exception:  # noqa: BLE001 - 关闭生成器失败不影响退出
                    log.debug("关闭流式生成器 #%s 失败", op.req_id, exc_info=True)

    async def _shutdown_streams(self) -> None:
        """StopOp/EOF 收尾：先置取消位让协作任务退出，再取消不听话的 task。"""
        for event in list(self._stream_cancels.values()):
            event.set()
        tasks = [task for task in self._stream_tasks.values() if not task.done()]
        if not tasks:
            return
        limit = float(getattr(self.processor, "STOP_TIMEOUT", 15.0) or 15.0)
        _done, pending = await asyncio.wait(tasks, timeout=limit)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _handle_stop(self) -> None:
        if self.ctx is None:
            return
        try:
            await asyncio.to_thread(self.processor.stop, self.ctx)
        except Exception as exc:  # noqa: BLE001 - stop 失败记日志但不阻断退出
            self._sink("ERROR", f"stop() 失败: {exc}")

    async def _watchdog(self) -> None:
        """父进程消失则立刻自杀，避免遗留孤儿 worker。"""
        import psutil

        while True:
            await asyncio.sleep(3.0)
            if not psutil.pid_exists(self.parent_pid):
                os._exit(3)

    async def run(self) -> int:
        self._loop = asyncio.get_running_loop()
        try:
            self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        except OSError as exc:
            log.critical("无法连接父进程 %s:%s: %s", self.host, self.port, exc)
            return 2
        await self._send(proto.Hello(token=self.token, pid=os.getpid(), name=self.name))
        self._log_task = asyncio.create_task(self._log_writer())
        watchdog = asyncio.create_task(self._watchdog())
        exit_code = 0
        try:
            while True:
                try:
                    frame = await proto.recv_frame(self._reader)
                except asyncio.IncompleteReadError:
                    log.info("父进程关闭了控制通道，worker 退出")
                    break
                except proto.ProcessorFrameError as exc:
                    log.critical("控制帧解码失败，worker 退出: %s", exc)
                    exit_code = 4
                    break
                if isinstance(frame, proto.StartOp):
                    await self._handle_start(frame)
                elif isinstance(frame, proto.InvokeOp):
                    if frame.stream:
                        await self._start_stream(frame)
                    else:
                        await self._handle_invoke(frame)
                elif isinstance(frame, proto.CancelOp):
                    self._cancel_stream(int(frame.req_id))
                elif isinstance(frame, proto.StopOp):
                    break
                else:
                    log.warning("收到未知帧: %r", frame)
        finally:
            await self._shutdown_streams()
            await self._handle_stop()
            watchdog.cancel()
            self._log_queue.put_nowait(None)
            if self._log_task is not None:
                try:
                    await asyncio.wait_for(self._log_task, 2.0)
                except Exception:  # noqa: BLE001 - 退出阶段日志丢失可接受
                    self._log_task.cancel()
            if self._writer is not None:
                self._writer.close()
        return exit_code


def _load_registry_module(spec: str) -> ModuleType:
    """加载注册模块（模块名或 ``.py`` 绝对路径），返回模块对象。"""
    if spec.endswith(".py"):
        path = Path(spec).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"registry module 文件不存在: {path}")
        module_name = f"liorium_processor_plugin_{path.stem}"
        module_spec = importlib.util.spec_from_file_location(module_name, str(path))
        if module_spec is None or module_spec.loader is None:
            raise ImportError(f"无法为 {path} 创建 import spec")
        module = importlib.util.module_from_spec(module_spec)
        sys.modules[module_name] = module
        module_spec.loader.exec_module(module)
        return module
    return importlib.import_module(spec)


def _resolve_processor_class(name: str, modules: list[ModuleType]) -> type[Processor]:
    """取本次要承载的 Processor 类。

    Processor 在 import 时自行注册；插件/测试用的 ``.py`` 模块只在**父进程**里登记过，
    子进程里没有那段登记代码时，在刚加载的模块里按 ``NAME`` 找同名子类并就地注册。
    找不到即报错。
    """
    try:
        return get_processor(name).cls
    except ProcessorNotFoundError:
        pass
    for module in modules:
        for obj in vars(module).values():
            if (
                isinstance(obj, type)
                and issubclass(obj, Processor)
                and obj is not Processor
                and getattr(obj, "NAME", "") == name
            ):
                register_processor(obj, name, owner="plugin")
                return obj
    raise ProcessorNotFoundError(name)


def main(argv: list[str] | None = None) -> int:
    """worker 入口。注册/连接失败一律显式打印并以非零码退出。"""
    parser = argparse.ArgumentParser(description="Liorium Processor worker")
    parser.add_argument("--name", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--registry-module", action="append", default=[], dest="registry_modules")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )
    try:
        modules = [_load_registry_module(spec) for spec in args.registry_modules]
        processor_cls = _resolve_processor_class(args.name, modules)
    except Exception as exc:  # noqa: BLE001 - 初始化失败必须显式退出
        log.critical("worker 初始化失败: %s", exc, exc_info=True)
        return 2

    worker = _Worker(
        name=args.name,
        processor_cls=processor_cls,
        host=args.host,
        port=args.port,
        token=args.token,
        parent_pid=args.parent_pid,
    )
    try:
        return asyncio.run(worker.run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
