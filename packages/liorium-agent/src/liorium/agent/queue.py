"""入站队列的**受控查询 / 撤回**（``equeue`` 的宿主侧实现，2026-12-04）。

三个位置各自持有 pending：

1. Inbox（``MAJOR`` / ``IMMEDIATE`` / ``BATCHED`` / ``ENVIRONMENT`` 条目）；
2. ContextChannel（``AUTO`` 忙碌注入 + ``inject()`` 的待物化项）；
3. 可插拔的 ``QueueSource``（Agile 的 push gateway：等待裁决 / 正在处理的事件）。

``AgentQueues`` 把三处统一成 ``QueueItem`` 列表，并提供按 ID 的**原子撤回**：

- 只撤回真正还 pending 的东西；已物化 / 已进 ``start.inputs`` ⇒ ``already_delivered``；
- 撤回成功才发 ``input.muted`` 与审计帧，绝不伪造成功；
- ``QueueSource`` 的撤回优先于 Inbox / ContextChannel：Agile 的 handler 完成与手工
  mute 竞争时，手工 mute 在最终仲裁中优先（gateway 看到 ``muted`` 标记就不投递）。
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from liorium.core.types import ev_input, ev_realm

from .runtime.inbox import Entry

if TYPE_CHECKING:  # pragma: no cover - 只为类型
    from .agent import LioriumAgent


@dataclass(frozen=True)
class QueueItem:
    """一个 pending 入站条目的只读快照（``equeue.list()`` 的元素）。"""

    id: str
    source: str
    """``inbox`` / ``context`` / 自定义 ``QueueSource.name``（如 ``agile``）。"""
    state: str = "pending"
    """``pending``（还没开始处理）或 ``processing``（handler 在跑、尚未投递）。"""
    origin: str = ""
    bucket: str = ""
    text: str = ""
    pushed_at: float = 0.0
    deadline: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "state": self.state,
            "origin": self.origin,
            "bucket": self.bucket,
            "text": self.text,
            "pushed_at": self.pushed_at,
            "deadline": self.deadline,
            "extra": dict(self.extra),
        }


@dataclass(frozen=True)
class MutedRecord:
    """一条被 mute 的入站记录（写 VFS / 摘要 / 审计的共同形状）。"""

    id: str
    text: str
    origin: str
    bucket: str
    source: str
    reason: str = ""
    group: str = "manual"
    at: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "origin": self.origin,
            "bucket": self.bucket,
            "source": self.source,
            "reason": self.reason,
            "group": self.group,
            "at": self.at,
            "extra": dict(self.extra),
        }


@runtime_checkable
class QueueSource(Protocol):
    """可插拔的 pending 来源（Agile push gateway 用）。

    - ``name``：出现在 ``QueueItem.source`` 里；
    - ``pending()``：返回当前 pending / processing 的快照（同步、廉价）；
    - ``mute(id, reason, group)``：撤回一条；成功返回 ``{"ok": True, "record": MutedRecord}``，
      否则 ``{"ok": False, "status": "not_found"|"already_delivered"}``。**来源自己负责**
      写记录并发布 ``input.muted``（它持有 Entry，AgentQueues 不重复发布）。
    """

    name: str

    def pending(self) -> list[QueueItem]: ...

    async def mute(self, entry_id: str, reason: str, group: str) -> dict[str, Any]: ...


@runtime_checkable
class PushGateway(Protocol):
    """``agent.push()`` 的可选闸门（在投递逻辑**之前**调用）。

    ``submit(entry)`` 同步返回：

    - ``True``：网关接管这条 Entry（之后自己按决策调 ``agent._deliver_entry`` 或 mute）；
    - ``False``：不接管，Agent 立刻按原路径投递（等价于没有网关）。
    """

    def submit(self, entry: Entry) -> bool: ...


class AgentQueues:
    """``equeue.list()`` / ``equeue.mute()`` 的宿主实现（一个 Agent 一份）。"""

    def __init__(self, agent: LioriumAgent) -> None:
        self._agent = agent

    # ------------------------------------------------------------------
    # list
    # ------------------------------------------------------------------

    def items(self) -> list[QueueItem]:
        """所有 pending 位置（Agile 来源优先，其次 Inbox，最后 Context 通道）。"""
        agent = self._agent
        out: list[QueueItem] = []
        for source in agent._queue_sources.values():  # noqa: SLF001 - 同一包内端口
            try:
                out.extend(source.pending())
            except Exception as exc:  # noqa: BLE001 - 一个来源坏了不影响列举
                agent._hub.publish(  # noqa: SLF001
                    ev_realm("agent", "queue.source_error", {"source": source.name, "error": str(exc)})
                )
        for entry in agent._inbox.entries():  # noqa: SLF001
            out.append(_from_entry(entry, source="inbox"))
        for item in agent.context_channel.peek_pending():
            input_id = str(item.meta.get("input_id") or "")
            if not input_id:  # inject() 的普通 Context 不属于入站条目，不列出
                continue
            out.append(
                QueueItem(
                    id=input_id,
                    source="context",
                    state="pending",
                    origin=str(item.source or ""),
                    bucket="environment",
                    text=str(item.text or ""),
                    extra={
                        "meta": dict(item.meta),
                        **({"images": list(item.images)} if item.images else {}),
                        **({"videos": list(item.videos)} if item.videos else {}),
                        **({"audios": list(item.audios)} if item.audios else {}),
                    },
                )
            )
        return out

    def list(self) -> list[dict[str, Any]]:
        return [item.as_dict() for item in self.items()]

    # ------------------------------------------------------------------
    # mute
    # ------------------------------------------------------------------

    async def mute(
        self, entry_id: str, *, reason: str = "", group: str = "manual"
    ) -> dict[str, Any]:
        """按 ID 撤回一条 pending；返回 ``{"ok": bool, "status": str, ...}``。"""
        target = str(entry_id or "").strip()
        if not target:
            return {"ok": False, "status": "invalid_id", "message": "mute 需要非空条目 ID"}
        agent = self._agent

        # 1) 可插拔来源（Agile）：手工 mute 在决策竞争中优先
        for source in agent._queue_sources.values():  # noqa: SLF001
            result = await source.mute(target, reason, group)
            if result.get("ok") or result.get("status") in (
                "already_delivered",
                "processing",
                "muted",
            ):
                return result

        # 2) Inbox
        entry = agent._inbox.remove(target)  # noqa: SLF001
        if entry is not None:
            record = MutedRecord(
                id=entry.id,
                text=entry.text,
                origin=entry.origin,
                bucket=entry.bucket.value,
                source="inbox",
                reason=reason,
                group=group,
                at=time.time(),
                extra={
                    "context": len(entry.context),
                    "flags": int(entry.flags),
                    "images": list(entry.images),
                    "videos": list(entry.videos),
                    "audios": list(entry.audios),
                },
            )
            await self._publish_muted(record)
            return {"ok": True, "status": "muted", "record": record.as_dict()}

        # 3) Context 通道（AUTO 忙碌注入 / 手工 inject 带入站 id）
        item = agent.context_channel.remove_input(target)  # noqa: SLF001
        if item is not None:
            record = MutedRecord(
                id=target,
                text=item.text,
                origin=item.source,
                bucket="environment",
                source="context",
                reason=reason,
                group=group,
                at=0.0,
                extra={
                    "meta": dict(item.meta),
                    **({"images": list(item.images)} if item.images else {}),
                    **({"videos": list(item.videos)} if item.videos else {}),
                    **({"audios": list(item.audios)} if item.audios else {}),
                },
            )
            await self._publish_muted(record)
            return {"ok": True, "status": "muted", "record": record.as_dict()}

        if agent._worker.was_delivered(target):  # noqa: SLF001
            return {
                "ok": False,
                "status": "already_delivered",
                "message": f"{target} 已物化进入回合，不能撤回",
            }
        return {"ok": False, "status": "not_found", "message": f"没有 pending 条目: {target}"}

    async def notify_recorded(self, record: MutedRecord) -> None:
        """网关已把 VFS 记录写好：只发布 ``input.muted`` + 审计帧（不再跑记录监听器）。"""
        agent = self._agent
        agent._hub.publish(ev_input(record.id, "muted"))  # noqa: SLF001
        self._publish_audit(record.as_dict())

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    async def _publish_muted(self, record: MutedRecord) -> None:
        """手工 mute：先让监听器写记录（Synapse/Agile），再发 ``input.muted`` + 审计。

        监听器失败只记事件，不回滚：条目已经从队列里摘掉了，假装没 mute 更糟。
        """
        agent = self._agent
        await self._run_mute_listeners(record)
        agent._hub.publish(ev_input(record.id, "muted"))  # noqa: SLF001
        self._publish_audit(record.as_dict())

    async def _run_mute_listeners(self, record: MutedRecord) -> None:
        agent = self._agent
        for listener in list(agent._mute_listeners):  # noqa: SLF001
            try:
                result = listener(record)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - 记录失败不能回滚一次已完成的撤回
                agent._hub.publish(  # noqa: SLF001
                    ev_realm(
                        "agent",
                        "queue.mute_record_failed",
                        {"id": record.id, "error": str(exc)},
                    )
                )

    def _publish_audit(self, payload: dict[str, Any]) -> None:
        self._agent._hub.publish(  # noqa: SLF001
            ev_realm("agent", "queue.muted", dict(payload))
        )


def _from_entry(entry: Entry, *, source: str) -> QueueItem:
    return QueueItem(
        id=entry.id,
        source=source,
        state="pending",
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
        },
    )


__all__ = [
    "AgentQueues",
    "MutedRecord",
    "PushGateway",
    "QueueItem",
    "QueueSource",
]
