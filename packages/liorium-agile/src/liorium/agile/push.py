"""``onPush`` 网关：把所有 ``agent.push()`` 交给一个 Agile 模块裁决。

用户可见的语义（计划 §6）：

- ``Continue``：原 Entry 的 id / text / bucket / flags / origin / timeout / context 完全不变；
- ``Mute``：原文写 VFS，不产生即时 LLM 回合（``input.muted``）；
- ``Escalate``：只提高 bucket，默认上限 ``MAJOR``（``IMMEDIATE`` 需宿主授权）；
- 异常 / 超时 / worker 崩溃 ⇒ **fail-open**（按原值投递），不静默吞事件；
- 同一 id 有更新 pending 时旧裁决标 ``superseded``；手工 mute 在最终仲裁中优先。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from liorium.agent.queue import MutedRecord, QueueItem
from liorium.agent.runtime.inbox import Bucket, Entry
from liorium.core.log import get_logger
from liorium.core.types import ContextItem

from .models import (
    Decision,
    Escalate,
    Mute,
    PushEntry,
    bucket_rank,
    decision_from_payload,
    stronger_bucket,
)

if TYPE_CHECKING:  # pragma: no cover - 只为类型
    from .realm import AgileRealm
    from .runtime import AgileRuntime

log = get_logger("liorium.agile.push")


@dataclass
class _Pending:
    entry: Entry
    token: int
    state: str = "processing"
    started: float = 0.0


class AgilePushGateway:
    """``PushGateway`` + ``QueueSource`` 的实现（一个 AgileRealm 一份）。"""

    name = "agile"

    def __init__(self, runtime: "AgileRuntime", realm: "AgileRealm") -> None:
        self._runtime = runtime
        self._realm = realm
        # 捕获宿主端口：realm 停用后 ctx 会被拆，但**已经接管的条目**仍要能 fail-open。
        ctx = getattr(realm, "ctx", None)
        self._host_obj = getattr(ctx, "host", None) if ctx is not None else None
        self._pending: dict[str, _Pending] = {}
        self._muted: set[str] = set()
        self._muted_order: deque[str] = deque(maxlen=1000)
        self._seq = itertools.count(1)

    # ------------------------------------------------------------------
    # PushGateway
    # ------------------------------------------------------------------

    def submit(self, entry: Entry) -> bool:
        """接管一条 Entry；没有 onPush 模块 / 宿主不可用 ⇒ ``False``（走原路径）。"""
        owner = self._runtime.push_owner
        if owner is None:
            return False
        worker = self._runtime.workers.get(owner)
        if worker is None or not worker.alive:
            return False
        ctx = self._realm.ctx
        if ctx is None:
            return False
        token = next(self._seq)
        self._muted.discard(entry.id)
        if not entry.pushed_at:
            entry.pushed_at = time.time()
        self._pending[entry.id] = _Pending(
            entry=entry, token=token, state="processing", started=time.monotonic()
        )
        try:
            ctx.spawn(
                self._decide(entry, token, owner),
                name=f"agile-push:{entry.id}",
            )
        except Exception as exc:  # noqa: BLE001 - 调度失败 == 没有网关（fail-open）
            self._pending.pop(entry.id, None)
            log.error("agile push gateway 调度失败，按原路径投递: %s: %s", entry.id, exc)
            return False
        return True

    # ------------------------------------------------------------------
    # QueueSource
    # ------------------------------------------------------------------

    def pending(self) -> list[QueueItem]:
        out: list[QueueItem] = []
        for item in self._pending.values():
            entry = item.entry
            out.append(
                QueueItem(
                    id=entry.id,
                    source=self.name,
                    state=item.state,
                    origin=entry.origin,
                    bucket=entry.bucket.value,
                    text=entry.text,
                    pushed_at=entry.pushed_at,
                    deadline=entry.deadline,
                    extra={
                        "flags": int(entry.flags),
                        "context": len(entry.context),
                        "images": list(entry.images),
                        "videos": list(entry.videos),
                        "audios": list(entry.audios),
                        "module": self._runtime.push_owner or "",
                    },
                )
            )
        return out

    async def mute(self, entry_id: str, reason: str, group: str) -> dict[str, Any]:
        target = str(entry_id or "")
        item = self._pending.get(target)
        if item is None:
            return {"ok": False, "status": "not_found"}
        item.state = "muted"
        self._pending.pop(target, None)
        self._mark_muted(target)
        record = self._record_for(item.entry, reason=reason, group=group)
        recorded = await self._realm.record_muted(record)
        host = self._host()
        if host is not None:
            await host.mark_muted(record)
        return {
            "ok": True,
            "status": "muted",
            "recorded": bool(recorded),
            "record": record,
        }

    # ------------------------------------------------------------------
    # 裁决
    # ------------------------------------------------------------------

    async def _decide(self, entry: Entry, token: int, owner: str) -> None:
        try:
            await self._decide_inner(entry, token, owner)
        except asyncio.CancelledError:
            item = self._pending.pop(entry.id, None)
            host = self._host()
            if item is not None and item.state != "muted" and not getattr(host, "closed", True):
                self._deliver(entry)
            raise

    async def _decide_inner(self, entry: Entry, token: int, owner: str) -> None:
        worker = self._runtime.workers.get(owner)
        started = time.monotonic()
        payload: dict[str, Any]
        if worker is None or not worker.alive:
            payload = {"kind": "continue"}
            self._audit("agile.push.worker_unavailable", entry, owner, {"reason": "worker 不可用"})
        else:
            try:
                payload = await worker.call_push(
                    PushEntry.from_payload(self._payload(entry)), timeout=entry.timeout
                )
            except Exception as exc:  # noqa: BLE001 - 失败开放是契约
                payload = {"kind": "continue"}
                self._audit(
                    "agile.push.failed",
                    entry,
                    owner,
                    {"error": f"{type(exc).__name__}: {exc}"},
                )
        decision = decision_from_payload(payload)
        item = self._pending.get(entry.id)
        if item is None:
            if entry.id in self._muted:
                return
            self._audit("agile.push.superseded", entry, owner, {"decision": payload})
            return
        if item.token != token:
            self._audit("agile.push.superseded", entry, owner, {"decision": payload})
            return
        if item.state == "muted":
            # 手工 mute 已完成仲裁：裁决不再投递（记录已由 mute 写 VFS）
            return
        try:
            elapsed = time.monotonic() - started
            # handler 排队 + 执行时间计入原始消费 timeout：必须在投递**之前**扣减。
            remaining = self._remaining(entry, elapsed)
            try:
                await self._apply(entry, decision, owner)
            except Exception as exc:  # noqa: BLE001 - 应用决策失败也要 fail-open
                self._audit(
                    "agile.push.apply_failed",
                    entry,
                    owner,
                    {"error": f"{type(exc).__name__}: {exc}"},
                )
                self._deliver(entry)
            else:
                self._audit(
                    "agile.push.decision",
                    entry,
                    owner,
                    {
                        "decision": payload,
                        "elapsed_ms": int(elapsed * 1000),
                        **remaining,
                    },
                )
        finally:
            pending = self._pending.get(entry.id)
            if pending is not None and pending.token == token:
                self._pending.pop(entry.id, None)

    async def _apply(self, entry: Entry, decision: Decision, owner: str) -> None:
        if isinstance(decision, Mute):
            record = self._record_for(entry, reason=decision.reason, group=decision.group)
            host = self._host()
            if host is None:
                self._deliver(entry)
                return
            recorded = await self._realm.record_muted(record)
            if not recorded:
                # VFS 写入失败 ⇒ 回退 Continue（计划 §7.1）
                self._audit(
                    "agile.push.mute_record_failed",
                    entry,
                    owner,
                    {"reason": decision.reason, "group": decision.group},
                )
                self._deliver(entry)
                return
            self._pending.pop(entry.id, None)
            await host.mark_muted(record)
            return
        if isinstance(decision, Escalate):
            ceiling = self._ceiling()
            if bucket_rank(decision.bucket) > bucket_rank(ceiling):
                self._audit(
                    "agile.push.policy_denied",
                    entry,
                    owner,
                    {"requested": decision.bucket, "ceiling": ceiling},
                )
            else:
                entry.bucket = Bucket(stronger_bucket(entry.bucket.value, decision.bucket, ceiling=ceiling))
                self._audit(
                    "agile.push.escalated",
                    entry,
                    owner,
                    {"bucket": entry.bucket.value, "reason": decision.reason},
                )
        self._deliver(entry)

    def _remaining(self, entry: Entry, elapsed: float) -> dict[str, Any]:
        """把 handler 排队 / 执行时间计入原始消费 timeout（剩余值交给 Inbox 重算）。"""
        if entry.timeout is None:
            return {}
        remaining = max(0.0, float(entry.timeout) - elapsed)
        entry.timeout = remaining
        return {"remaining_timeout": remaining}

    def _deliver(self, entry: Entry) -> None:
        host = self._host()
        if host is None or getattr(host, "closed", False):
            return  # Agent 已关闭：队列马上丢弃，投递没有意义
        with contextlib.suppress(Exception):
            host.deliver_entry(entry)

    def _ceiling(self) -> str:
        ceiling = self._runtime.max_escalate_bucket
        host = self._host()
        if host is not None and getattr(host, "allow_immediate_escalation", False):
            return "immediate"
        return ceiling if bucket_rank(ceiling) >= bucket_rank("major") else "major"

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    def _host(self) -> Any:
        host = self._host_obj
        if host is not None:
            return host
        ctx = self._realm.ctx
        return getattr(ctx, "host", None) if ctx is not None else None

    def _record_for(self, entry: Entry, *, reason: str, group: str) -> MutedRecord:
        return MutedRecord(
            id=entry.id,
            text=entry.text,
            origin=entry.origin,
            bucket=entry.bucket.value,
            source=self.name,
            reason=reason,
            group=group or "muted",
            at=entry.pushed_at or time.time(),
            extra={
                "flags": int(entry.flags),
                "context": [self._context_dict(item) for item in entry.context],
                "timeout": entry.timeout,
                "images": list(entry.images),
                "videos": list(entry.videos),
                "audios": list(entry.audios),
            },
        )

    def _payload(self, entry: Entry) -> dict[str, Any]:
        return {
            "id": entry.id,
            "text": entry.text,
            "bucket": entry.bucket.value,
            "flags": int(entry.flags),
            "origin": entry.origin,
            "timeout": entry.timeout,
            "context": [self._context_dict(item) for item in entry.context],
            "images": list(entry.images),
            "videos": list(entry.videos),
            "audios": list(entry.audios),
        }

    @staticmethod
    def _context_dict(item: ContextItem) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": item.source,
            "text": item.text,
            "meta": dict(item.meta),
        }
        if item.images:  # 普通（无媒体）条目的载荷形状保持不变
            payload["images"] = list(item.images)
        if item.videos:
            payload["videos"] = list(item.videos)
        if item.audios:
            payload["audios"] = list(item.audios)
        return payload

    def _mark_muted(self, entry_id: str) -> None:
        if entry_id in self._muted:
            return
        self._muted.add(entry_id)
        if len(self._muted_order) == self._muted_order.maxlen:
            self._muted.discard(self._muted_order[0])
        self._muted_order.append(entry_id)

    def _audit(
        self, name: str, entry: Entry, owner: str, data: dict[str, Any]
    ) -> None:
        host = self._host()
        if host is None:
            return
        with contextlib.suppress(Exception):
            host.emit(
                name,
                {
                    "id": entry.id,
                    "module": owner,
                    "origin": entry.origin,
                    "bucket": entry.bucket.value,
                    **data,
                },
            )


__all__ = ["AgilePushGateway"]
