"""JobManager：有限后台任务的创建、等待、终止、记录与通知。"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import replace
from typing import Callable, TYPE_CHECKING

from liorium.core.log import get_logger

from ..runner.process import ensure_utf8_env
from .models import JobRecord, JobSpec, TERMINAL_STATES
from .process import JobProcess, PythonJobProcess, ShellJobProcess

if TYPE_CHECKING:  # pragma: no cover - 避免运行时循环导入
    from ..runtime import ToolRuntime

logger = get_logger("core_tool.jobs")

DEFAULT_DEADLINE = 300.0
MAX_DEADLINE = 3600.0
MAX_RUNNING = 8
MAX_TERMINAL_RECORDS = 64
TAIL_BYTES = 256 * 1024

JobNotifier = Callable[[JobRecord], None]


class JobManager:
    """每个 ToolRuntime / Agent 一份；不跨 Agent 生命周期。"""

    def __init__(
        self,
        runtime: "ToolRuntime",
        *,
        notifier: JobNotifier | None = None,
        max_running: int = MAX_RUNNING,
        max_terminal_records: int = MAX_TERMINAL_RECORDS,
        tail_bytes: int = TAIL_BYTES,
    ) -> None:
        self._runtime = runtime
        self._notifier = notifier
        self._max_running = max_running
        self._max_terminal_records = max_terminal_records
        self._tail_bytes = tail_bytes
        self._jobs: dict[str, JobRecord] = {}
        self._seq = 0
        self._closed = False
        self._closing = False
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def records(self) -> list[JobRecord]:
        return sorted(self._jobs.values(), key=lambda item: item.created_at)

    def get(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def snapshot(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    # ------------------------------------------------------------------
    # 创建
    # ------------------------------------------------------------------

    async def create(self, spec: JobSpec) -> JobRecord:
        if self._closed:
            raise RuntimeError("JobManager 已关闭")
        async with self._lock:
            running = sum(1 for item in self._jobs.values() if not item.terminal)
            if running >= self._max_running:
                raise RuntimeError(
                    f"同时运行的后台任务已达上限 {self._max_running}；先等待或终止一个"
                )
            self._seq += 1
            job_id = f"job_{self._seq}"
            record = JobRecord(id=job_id, spec=spec)
            self._jobs[job_id] = record
            record.task = asyncio.create_task(self._run(record))
        return record

    async def _run(self, record: JobRecord) -> None:
        spec = record.spec
        waiter: asyncio.Task | None = None
        try:
            env = dict(os.environ)
            env.update(self._runtime.env or {})
            try:
                env.update(await self._runtime.bridge_env())
            except Exception as exc:  # noqa: BLE001 - 没有桥也能跑普通命令
                logger.warning("后台任务拿不到桥环境: %s", exc)
            env = ensure_utf8_env(env)
            if spec.language == "python":
                process: JobProcess = PythonJobProcess(
                    code=spec.command,
                    cwd=spec.cwd,
                    env=env,
                    workspace_root=self._runtime.workspace_root,
                    on_output=lambda stream, chunk: record.append_output(
                        stream, chunk, tail_bytes=self._tail_bytes
                    ),
                )
            else:
                process = ShellJobProcess(
                    command=spec.command,
                    shell=spec.shell,
                    cwd=spec.cwd,
                    env=env,
                    on_output=lambda stream, chunk: record.append_output(
                        stream, chunk, tail_bytes=self._tail_bytes
                    ),
                )
            record.process = process
            await process.start()
            record.ready.set()
            record.pid = process.pid
            record.started_at = time.monotonic()
            if record.cancel_requested:
                record.state = "cancelling"
                await process.terminate()
            else:
                record.state = "running"

            waiter = asyncio.create_task(process.wait())
            if spec.timeout is None:
                result = await waiter
            else:
                done, _pending = await asyncio.wait({waiter}, timeout=spec.timeout)
                if waiter in done:
                    result = waiter.result()
                else:
                    record.state = "timed_out"
                    await process.terminate()
                    try:
                        done_after, _ = await asyncio.wait({waiter}, timeout=5.0)
                        if waiter in done_after:
                            result = waiter.result()
                        else:
                            waiter.cancel()
                            await asyncio.gather(waiter, return_exceptions=True)
                            result = _empty_result()
                    except Exception:  # noqa: BLE001 - 回收失败仍按超时记录
                        result = _empty_result()
                    if not result.timed_out:
                        result = replace(result, returncode=124, timed_out=True)
            if record.cancel_requested or record.state == "cancelling":
                record.state = "cancelled"
                result = replace(result, returncode=130, cancelled=True)
            elif record.state == "timed_out" or result.timed_out:
                record.state = "timed_out"
                record.returncode = 124
            elif result.returncode == 0:
                record.state = "completed"
                record.returncode = 0
            else:
                record.state = "failed"
                record.returncode = result.returncode
            if record.state == "timed_out":
                record.returncode = 124
        except asyncio.CancelledError:
            record.cancel_requested = True
            record.state = "cancelled"
            record.returncode = 130
            if waiter is not None and not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            process = record.process
            if process is not None:
                try:
                    await process.terminate()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001 - 后台失败要变成记录
            record.state = "failed"
            record.error = f"{type(exc).__name__}: {exc}"
            record.returncode = 1
        finally:
            record.ready.set()
            process = record.process
            if process is not None:
                try:
                    await process.close()
                except Exception:  # noqa: BLE001
                    pass
            record.finished_at = time.monotonic()
            record.task = None
            await self._finalize(record)

    async def _finalize(self, record: JobRecord) -> None:
        if record.state not in TERMINAL_STATES:
            record.state = "failed"
            record.returncode = 1
        full = record.output_text()
        err = record.stderr_text()
        combined = full + (f"\n[stderr]\n{err}" if err else "")
        max_chars = int(getattr(self._runtime, "max_output_chars", 0) or 0)
        if len(combined) > max_chars:
            try:
                record.artifact_id = await asyncio.to_thread(
                    self._runtime.artifacts.put,
                    combined,
                    tool_name="job",
                    metadata={"job_id": record.id, "state": record.state},
                )
            except Exception as exc:  # noqa: BLE001 - artifact 失败不影响任务终态
                logger.warning("后台任务 %s 输出落 artifact 失败: %s", record.id, exc)
        record.done.set()
        if not record.notified and not self._closing:
            record.notified = True
            if self._notifier is not None:
                try:
                    self._notifier(record)
                except Exception as exc:  # noqa: BLE001 - 通知失败不能拖垮任务
                    logger.warning("后台任务 %s 通知失败: %s", record.id, exc)
        self._evict_terminal()

    def _evict_terminal(self) -> None:
        terminal = [item for item in self._jobs.values() if item.terminal]
        overflow = len(terminal) - self._max_terminal_records
        if overflow <= 0:
            return
        terminal.sort(key=lambda item: item.created_at)
        for item in terminal[:overflow]:
            self._jobs.pop(item.id, None)
            item.done.set()

    # ------------------------------------------------------------------
    # 等待 / 操作
    # ------------------------------------------------------------------

    async def wait(self, job_id: str, timeout: float | None) -> JobRecord | None:
        record = self._jobs.get(job_id)
        if record is None:
            return None
        if record.terminal or record.state == "cancelling" or timeout == 0:
            return record
        if timeout is None:
            await record.done.wait()
        else:
            try:
                await asyncio.wait_for(record.done.wait(), timeout=timeout)
            except (TimeoutError, asyncio.TimeoutError):
                pass
        return self._jobs.get(job_id)

    async def cancel(self, job_id: str) -> tuple[bool, str]:
        record = self._jobs.get(job_id)
        if record is None:
            return False, f"没有后台任务: {job_id}"
        if record.terminal:
            return True, "进程已结束"
        record.cancel_requested = True
        record.state = "cancelling"
        process = record.process
        if process is not None:
            try:
                await process.terminate()
            except Exception as exc:  # noqa: BLE001
                record.error = f"{type(exc).__name__}: {exc}"
        try:
            await asyncio.wait_for(record.done.wait(), timeout=5.0)
        except (TimeoutError, asyncio.TimeoutError):
            return True, "取消请求已发出（进程仍在回收）"
        return True, "已终止"

    async def remove_record(self, job_id: str) -> tuple[bool, str]:
        record = self._jobs.get(job_id)
        if record is None:
            return False, f"没有后台任务: {job_id}"
        if not record.terminal:
            return False, f"任务仍在运行；先 remove jobs://{job_id}/process"
        self._jobs.pop(job_id, None)
        record.done.set()
        return True, f"已删除任务记录 {job_id}"

    async def write_stdin(self, job_id: str, data: bytes) -> tuple[bool, str]:
        record = self._jobs.get(job_id)
        if record is None:
            return False, f"没有后台任务: {job_id}"
        if record.terminal:
            return False, "任务已结束，stdin 不可写"
        if record.stdin_closed:
            return False, "stdin 已关闭"
        if not record.ready.is_set():
            try:
                await asyncio.wait_for(record.ready.wait(), timeout=5.0)
            except (TimeoutError, asyncio.TimeoutError):
                return False, "stdin 尚未就绪"
        process = record.process
        if process is None:
            return False, "stdin 尚未就绪"
        try:
            await process.write_stdin(data)
        except (BrokenPipeError, OSError, TimeoutError, asyncio.TimeoutError) as exc:
            return False, f"stdin 不可写（{type(exc).__name__}: {exc}）"
        return True, "已写入 stdin"

    async def close_stdin(self, job_id: str) -> tuple[bool, str]:
        record = self._jobs.get(job_id)
        if record is None:
            return False, f"没有后台任务: {job_id}"
        if record.terminal:
            return False, "任务已结束，stdin 不可关闭"
        if record.stdin_closed:
            return True, "stdin 已关闭"
        if not record.ready.is_set():
            try:
                await asyncio.wait_for(record.ready.wait(), timeout=5.0)
            except (TimeoutError, asyncio.TimeoutError):
                return False, "stdin 尚未就绪"
        process = record.process
        if process is None:
            return False, "stdin 尚未就绪"
        await process.close_stdin()
        record.stdin_closed = True
        return True, "stdin 已关闭"

    async def aclose(self) -> None:
        self._closing = True
        self._closed = True
        records = list(self._jobs.values())
        for record in records:
            if record.terminal:
                continue
            record.cancel_requested = True
            record.state = "cancelling"
            process = record.process
            if process is not None:
                try:
                    await process.terminate()
                except Exception:  # noqa: BLE001
                    pass
        tasks = [record.task for record in records if record.task is not None]
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=10.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            del done
        for record in records:
            record.done.set()
        self._jobs.clear()


def _empty_result():
    from ..runner.models import ExecResult

    return ExecResult()


def clamp_deadline(value: float | None) -> float | None:
    """``None`` → 300s；``0`` → 无 deadline；正数夹 1..3600。"""
    if value is None:
        return DEFAULT_DEADLINE
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_DEADLINE
    if number == 0:
        return None
    return min(max(number, 1.0), MAX_DEADLINE)


def format_seconds(value: float) -> str:
    return f"{value:.1f}"


def format_timeout(value: float | None) -> str:
    return "none" if value is None else f"{value:g}s"


def _status_label(state: str) -> str:
    return {
        "starting": "starting",
        "running": "running",
        "completed": "completed",
        "failed": "failed",
        "timed_out": "timed_out",
        "cancelling": "cancelling",
        "cancelled": "cancelled",
    }.get(state, state)


def overview_text(record: JobRecord) -> str:
    spec = record.spec
    lines = [
        f"[Job: {record.id}]",
        f"[Status: {_status_label(record.state)}]",
        f"[Command: {spec.command.splitlines()[0] if spec.command else ''}]",
        f"[Language: {spec.language}]",
        f"[Shell: {spec.shell}]",
        f"[Cwd: {spec.cwd}]",
        f"[Timeout: {format_timeout(spec.timeout)}]",
        f"[Reminder: {spec.reminder}]",
    ]
    if record.pid is not None:
        lines.append(f"[PID: {record.pid}]")
    if record.started_at is not None:
        lines.append(f"[Duration: {format_seconds(record.duration)}s]")
    if record.returncode is not None:
        lines.append(f"[Exit: {record.returncode}]")
    if record.error:
        lines.append(f"[Error: {record.error}]")
    if record.artifact_id:
        lines.append(f"[Artifact: artifact://{record.artifact_id}]")
    return "\n".join(lines)


def summary_text(record: JobRecord) -> str:
    if record.state == "completed":
        head = f"{record.id} 已完成（exit {record.returncode}，{format_seconds(record.duration)}s）。"
    elif record.state == "timed_out":
        head = f"{record.id} 已超时（{format_timeout(record.spec.timeout)}，{format_seconds(record.duration)}s）。"
    elif record.state == "cancelled":
        head = f"{record.id} 已取消（{format_seconds(record.duration)}s）。"
    else:
        detail = f"：{record.error}" if record.error else ""
        head = (
            f"{record.id} 失败（exit {record.returncode}，"
            f"{format_seconds(record.duration)}s）{detail}"
        )
    lines = [head, f"输出：jobs://{record.id}/output.md"]
    if record.artifact_id:
        lines.append(f"完整输出：artifact://{record.artifact_id}")
    return "\n".join(lines)


def snapshot_text(record: JobRecord, *, include_tail: bool = True) -> str:
    if record.terminal:
        return summary_text(record)
    lines = [overview_text(record)]
    if include_tail:
        out = record.tail_text("stdout").strip()
        if out:
            lines.append("[stdout tail]")
            lines.append(out)
        err = record.tail_text("stderr").strip()
        if err:
            lines.append("[stderr tail]")
            lines.append(err)
    return "\n".join(lines)


__all__ = [
    "DEFAULT_DEADLINE",
    "JobManager",
    "MAX_DEADLINE",
    "MAX_RUNNING",
    "MAX_TERMINAL_RECORDS",
    "TAIL_BYTES",
    "clamp_deadline",
    "format_seconds",
    "format_timeout",
    "overview_text",
    "snapshot_text",
    "summary_text",
]
