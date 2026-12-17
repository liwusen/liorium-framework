"""Araya 维护运行器：空闲循环、单飞、合并待运行、水位与运行日志。"""

from __future__ import annotations

import asyncio
import contextvars
import json
import time
from typing import Any

from liorium.core.log import get_logger

from .agent import run_araya_agent
from .loop import MAX_STEPS, MAX_TIMEOUT_SECONDS
from .prompt import MAINTENANCE_SYSTEM_PROMPT, build_instruction
from .state import MaintenanceState, validate_idle_minutes
from .tools import ArayaToolContext, is_araya_path

MAX_OPERATIONS_IN_LOG = 200


def _stamp(ts: float | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


class ArayaMaintainer:
    """``MemoryRealm`` 内的 Araya 维护子系统。

    - 只在 profile 开关 ``maintenance_enabled`` 打开时启动空闲循环；
    - 运行单飞；运行中的空闲 / 手动触发只合并一个 ``pending_trigger``；
    - 成功把 ``watermark_ts`` 推进到本轮 ``scan_ts``（不吞运行期间的并发写入）；
    - 失败 / 取消不推进水位，写错误摘要（能写日志时）。
    """

    def __init__(self, realm: Any, ctx: Any) -> None:
        self.realm = realm
        self.ctx = ctx
        self.enabled = bool(getattr(realm.config, "maintenance_enabled", False))
        self.state = MaintenanceState(ctx.state)
        self.log = get_logger("liorium.memory.araya")
        self._closed = True
        self._loop_task: asyncio.Task[Any] | None = None
        self._task: asyncio.Task[Any] | None = None
        self._wake = asyncio.Event()
        self._schedule_lock = asyncio.Lock()
        self._current_info: dict[str, Any] | None = None
        self._current_tool_ctx: ArayaToolContext | None = None

    # ------------------------------------------------------------------
    # 生命周期 / 调度
    # ------------------------------------------------------------------

    async def start(self) -> None:
        await self.state.load()
        self._closed = False
        if self.enabled:
            self._loop_task = self._spawn(self._loop(), "araya:loop")

    async def stop(self) -> None:
        self._closed = True
        self._wake.set()
        tasks = [task for task in (self._loop_task, self._task) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._loop_task = None
        self._task = None
        # 兜底：若任务在取消前已进入 running 但取消钩子没来得及收尾。
        try:
            snap = await self.state.snapshot()
        except Exception:  # noqa: BLE001 - 停止路径不再放大异常
            return
        if snap.get("last_run_status") == "running" or snap.get("current_run"):
            current = snap.get("current_run") or self._current_info or {}
            info = {
                "run_id": str(current.get("run_id") or self._fallback_run_id()),
                "reason": str(current.get("reason") or "unknown"),
                "started_at": float(current.get("started_at") or time.time()),
                "window_start": float(current.get("window_start") or snap.get("watermark_ts") or 0.0),
                "scan_ts": float(current.get("scan_ts") or time.time()),
                "changes_count": int(current.get("changes_count") or 0),
            }
            await self._finalize(
                info, self._current_tool_ctx, status="interrupted", error="interrupted by stop"
            )
        self._current_info = None
        self._current_tool_ctx = None

    def _spawn(self, coro: Any, name: str) -> asyncio.Task[Any]:
        spawn = getattr(self.ctx, "spawn", None)
        if not callable(spawn):
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            raise RuntimeError("MemoryRealm 没有 ctx.spawn，不能启动 Araya 后台任务")
        try:
            task = spawn(coro, name=name, context=contextvars.Context())
        except TypeError:
            task = spawn(coro, name=name)
        if task is None:
            raise RuntimeError("ctx.spawn 没有返回任务")
        return task  # type: ignore[no-any-return]

    @property
    def is_running(self) -> bool:
        return (self._task is not None and not self._task.done()) or self._current_info is not None

    @property
    def current_run_id(self) -> str | None:
        if self._current_info is not None:
            return str(self._current_info.get("run_id") or "") or None
        return None

    async def _loop(self) -> None:
        while not self._closed:
            try:
                snap = await self.state.snapshot()
                idle_minutes = float(snap.get("idle_minutes") or 30.0)
            except Exception:  # noqa: BLE001
                idle_minutes = 30.0
            interval = max(1.0, min(60.0, idle_minutes * 60.0 / 4.0))
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=interval)
                self._wake.clear()
            except TimeoutError:
                pass
            if self._closed:
                break
            try:
                await self.check_idle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 轮询异常不杀后台循环
                self.log.error("Araya 空闲检查失败: %s: %s", type(exc).__name__, exc, exc_info=exc)

    async def on_user_turn_start(self) -> None:
        await self.state.update(user_turn_active=True)

    async def on_user_turn_end(self) -> None:
        await self.state.update(
            user_turn_active=False,
            last_user_activity_ts=time.time(),
        )
        self._wake.set()

    async def configure(self, idle_minutes: Any) -> float:
        minutes = validate_idle_minutes(idle_minutes)
        await self.state.update(idle_minutes=minutes)
        self._wake.set()
        return minutes

    async def trigger(self, reason: str = "manual") -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("maintenance disabled in profile")
        if self._closed:
            raise RuntimeError("maintenance stopped")
        clean_reason = str(reason or "manual").strip() or "manual"
        async with self._schedule_lock:
            if self._task is not None and not self._task.done():
                await self.state.update(
                    pending_trigger={"reason": clean_reason, "requested_at": time.time()}
                )
                return {"status": "queued_after_current"}
            await self.state.update(last_trigger_ts=time.time(), pending_trigger=None)
            self._task = self._spawn(
                self._worker(clean_reason, scan_ts=None, changes_count=None),
                "araya:maintenance",
            )
        return {"status": "scheduled"}

    async def check_idle(self, now: float | None = None) -> bool:
        """检查空闲条件；满足且有变更时启动一轮 idle 维护，返回是否启动。"""
        if not self.enabled or self._closed:
            return False
        stamp = time.time() if now is None else float(now)
        async with self._schedule_lock:
            if self._task is not None and not self._task.done():
                return False
            snap = await self.state.snapshot()
            if snap.get("user_turn_active"):
                return False
            last_activity = float(snap.get("last_user_activity_ts") or 0.0)
            last_trigger = float(snap.get("last_trigger_ts") or 0.0)
            if last_trigger >= last_activity:
                return False  # 同一空闲期不重复
            idle_minutes = float(snap.get("idle_minutes") or 30.0)
            if stamp - max(last_activity, last_trigger) < idle_minutes * 60.0:
                return False
            await self.state.update(last_trigger_ts=stamp)
            window_start = float(snap.get("watermark_ts") or 0.0)
            changes = await asyncio.to_thread(self._visible_changes, window_start)
            if not changes:
                await self.state.update(watermark_ts=max(window_start, stamp))
                return False
            self._task = self._spawn(
                self._worker("idle", scan_ts=stamp, changes_count=len(changes)),
                "araya:maintenance",
            )
            return True

    # ------------------------------------------------------------------
    # 单飞 worker / 单轮运行
    # ------------------------------------------------------------------

    async def _worker(
        self,
        initial_reason: str,
        *,
        scan_ts: float | None = None,
        changes_count: int | None = None,
    ) -> None:
        current: tuple[str, float | None, int | None] = (
            initial_reason,
            scan_ts,
            changes_count,
        )
        try:
            while True:
                try:
                    await self._run_round(*current)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 运行器外层兜底
                    self.log.error("Araya 维护运行异常: %s: %s", type(exc).__name__, exc, exc_info=exc)
                    await self._record_unexpected_failure(exc)
                async with self._schedule_lock:
                    pending = await self.state.take_pending()
                    if pending is None:
                        self._task = None
                        return
                    current = (str(pending.get("reason") or "manual"), None, None)
        except asyncio.CancelledError:
            if self._current_info is not None:
                try:
                    await self._finalize(
                        self._current_info,
                        self._current_tool_ctx,
                        status="interrupted",
                        error="interrupted by stop",
                    )
                except Exception:  # noqa: BLE001
                    pass
                self._current_info = None
                self._current_tool_ctx = None
            raise

    async def _record_unexpected_failure(self, exc: BaseException) -> None:
        try:
            snap = await self.state.snapshot()
        except Exception:  # noqa: BLE001
            return
        if snap.get("last_run_status") != "running" and not snap.get("current_run"):
            return
        current = snap.get("current_run") or self._current_info or {}
        info = {
            "run_id": str(current.get("run_id") or self._fallback_run_id()),
            "reason": str(current.get("reason") or "unknown"),
            "started_at": float(current.get("started_at") or time.time()),
            "window_start": float(current.get("window_start") or snap.get("watermark_ts") or 0.0),
            "scan_ts": float(current.get("scan_ts") or time.time()),
            "changes_count": int(current.get("changes_count") or 0),
        }
        await self._finalize(
            info, None, status="error", error=f"{type(exc).__name__}: {exc}"
        )

    async def _run_round(
        self,
        reason: str,
        scan_ts: float | None,
        changes_count: int | None,
    ) -> None:
        snap = await self.state.snapshot()
        started = time.time()
        window_start = float(snap.get("watermark_ts") or 0.0)
        scan = float(scan_ts) if scan_ts is not None else started
        run_seq = int(snap.get("run_seq") or 0) + 1
        run_id = self._new_run_id()
        if changes_count is None:
            changes_count = len(await asyncio.to_thread(self._visible_changes, window_start))
        info: dict[str, Any] = {
            "run_id": run_id,
            "reason": str(reason or "manual"),
            "started_at": started,
            "window_start": window_start,
            "scan_ts": scan,
            "changes_count": int(changes_count),
        }
        self._current_info = info
        await self.state.update(
            run_seq=run_seq,
            last_run_status="running",
            last_error="",
            current_run=dict(info),
            last_trigger_ts=started,
        )
        tool_ctx: ArayaToolContext | None = None
        try:
            tool_ctx = ArayaToolContext(
                realm=self.realm,
                run_id=run_id,
                window_start=window_start,
                scan_ts=scan,
                last_successful_ts=self._last_successful_ts(snap),
            )
            self._current_tool_ctx = tool_ctx
            instruction = build_instruction(
                run_id=run_id,
                reason=info["reason"],
                window_start=window_start,
                scan_ts=scan,
                changes_count=int(changes_count),
            )
            final = await run_araya_agent(
                self.ctx,
                tool_ctx,
                system_prompt=MAINTENANCE_SYSTEM_PROMPT,
                instruction=instruction,
                max_steps=MAX_STEPS,
                timeout=MAX_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            await self._finalize(
                self._current_info or info,
                self._current_tool_ctx or tool_ctx,
                status="interrupted",
                error="interrupted by stop",
            )
            self._current_info = None
            self._current_tool_ctx = None
            raise
        except Exception as exc:  # noqa: BLE001 - 模型 / 工具 / 超时失败都记为本轮 error
            await self._finalize(
                info,
                tool_ctx,
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )
            self._current_info = None
            self._current_tool_ctx = None
            return
        else:
            await self._finalize(info, tool_ctx, status="done", error="", final=final)
            self._current_info = None
            self._current_tool_ctx = None

    async def _finalize(
        self,
        info: dict[str, Any],
        tool_ctx: ArayaToolContext | None,
        *,
        status: str,
        error: str,
        final: str = "",
    ) -> None:
        ended = time.time()
        operations = list(tool_ctx.operations) if tool_ctx is not None else []
        run_record: dict[str, Any] = {
            "run_id": str(info.get("run_id") or ""),
            "reason": str(info.get("reason") or "manual"),
            "status": str(status),
            "started_at": float(info.get("started_at") or ended),
            "ended_at": ended,
            "window_start": float(info.get("window_start") or 0.0),
            "scan_ts": float(info.get("scan_ts") or ended),
            "changes_count": int(info.get("changes_count") or 0),
            "log_path": f"/araya/log/{info.get('run_id') or ''}.md",
            "operations": operations,
            "error": str(error or ""),
            "final": str(final or "")[:4000],
        }
        log_error = ""
        try:
            await asyncio.to_thread(self._write_log, run_record)
        except Exception as exc:  # noqa: BLE001 - 日志写失败不阻止水位 / 状态收尾
            log_error = f"{type(exc).__name__}: {exc}"
            self.log.error("Araya 运行日志写入失败: %s", log_error)
        changes: dict[str, Any] = {
            "last_run_status": status,
            "last_error": str(error or (f"log write failed: {log_error}" if log_error else "")),
            "last_run": run_record,
            "current_run": None,
        }
        if status == "done":
            changes["watermark_ts"] = float(info.get("scan_ts") or 0.0)
        await self.state.update(**changes)

    # ------------------------------------------------------------------
    # 日志 / 查询 helper
    # ------------------------------------------------------------------

    def _visible_changes(self, since_ts: float) -> list[dict[str, Any]]:
        store = getattr(self.realm, "store", None)
        if store is None:
            return []
        items = store.changed_nodes(float(since_ts), scope="/", include_entities=False, limit=None)
        return [item for item in items if not is_araya_path(item.get("path"))]

    @staticmethod
    def _last_successful_ts(snap: dict[str, Any]) -> float:
        last = snap.get("last_run")
        if isinstance(last, dict) and last.get("status") == "done":
            try:
                return float(last.get("ended_at") or last.get("scan_ts") or 0.0)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def _new_run_id(self) -> str:
        base = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        store = getattr(self.realm, "store", None)
        if store is None:
            return base
        candidate = base
        suffix = 2
        while store.node(f"/araya/log/{candidate}.md") is not None:
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    def _fallback_run_id(self) -> str:
        return time.strftime("%Y%m%d_%H%M%S", time.localtime())

    def _write_log(self, record: dict[str, Any]) -> None:
        store = getattr(self.realm, "store", None)
        if store is None:
            return
        run_id = str(record.get("run_id") or self._fallback_run_id())
        path = f"/araya/log/{run_id}.md"
        lines = [
            "# Araya Maintenance Log",
            "",
            f"- run_id: {run_id}",
            f"- reason: {record.get('reason') or 'manual'}",
            f"- status: {record.get('status') or 'error'}",
            f"- started_at: {_stamp(record.get('started_at'))}",
            f"- ended_at: {_stamp(record.get('ended_at'))}",
            f"- window_start: {_stamp(record.get('window_start'))} ({float(record.get('window_start') or 0.0):.6f})",
            f"- scan_ts: {_stamp(record.get('scan_ts'))} ({float(record.get('scan_ts') or 0.0):.6f})",
            f"- changes_count: {int(record.get('changes_count') or 0)}",
            f"- error: {record.get('error') or '-'}",
            "",
            "## Operations",
        ]
        operations = list(record.get("operations") or [])
        if operations:
            for item in operations[:MAX_OPERATIONS_IN_LOG]:
                lines.append(
                    "- " + json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                )
            if len(operations) > MAX_OPERATIONS_IN_LOG:
                lines.append(f"- ... 其余 {len(operations) - MAX_OPERATIONS_IN_LOG} 条已截断")
        else:
            lines.append("- (none)")
        final = str(record.get("final") or "").strip()
        if final:
            lines.extend(["", "## Final", final])
        if record.get("error"):
            lines.extend(["", "## Error", str(record.get("error"))])
        text = "\n".join(lines) + "\n"
        store.write(
            path,
            text,
            description=f"Araya maintenance {record.get('status')} ({run_id})",
            declared_by="araya",
            index=False,
        )
        try:
            self.realm._revision = store.revision()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            pass


__all__ = ["ArayaMaintainer"]
