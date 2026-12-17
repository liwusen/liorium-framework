"""``RealmHost`` 的 Agent 侧实现：realm 主动"推"的落点（2026-11-14）。

一个 realm 一份（绑定 ``realm_id``），由 :class:`~liorium.agent.realm.manager.RealmManager`
在 ``start()`` 时注入到 ``RealmContext.host``。契约在 ``liorium.realm_base.RealmHost``
（结构类型，本包不反向依赖）。

四个动作：

- ``emit``：往事件流发一帧 ``realm``。**不开回合、不是终态**、不落 checkpoint；
  从回合任务的上下文里发出时自动带 ``turn_id``（后台任务通常没有，符合"它不属于那个回合"）；
- ``push``：投一条入站条目，完全复用 ``LioriumAgent.push()``（``input.*`` 帧、timeout、
  同 id 覆盖语义全部一致），id 默认 ``realm:<realm_id>:<n>``，给 ``key`` 时是稳定 id；
- ``interrupt``：叫停当前回合（``worker.interrupt``，同步）；
- ``turn_info``：当前回合身份（没有回合时为 ``None``）。

刻意**没有**任何改请求的能力：这里不碰 ``ModelRequest``，也不给 realm 暴露 graph。

可选扩展（Agile 能力包用，``getattr`` 探测）：

- ``subscribe_events()``：只读事件流订阅（``EventHub`` 契约：独立队列、不阻塞、
  不改事件、不回放）；返回的迭代器在 ``async for`` 开始登记；
- ``set_push_gateway`` / ``on_mute`` / ``queues`` / ``push_internal`` 等入站闸门端口。
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from liorium.core.errors import RealmError
from liorium.core.types import ev_realm, normalize_audios, normalize_images, normalize_videos

from ..runtime.inbox import Bucket, Flag
from ..runtime.state import CURRENT_TURN_ID

if TYPE_CHECKING:  # pragma: no cover
    from liorium.realm_base import TurnInfo

    from ..agent import LioriumAgent


class RealmHostPort:
    """一个 realm 的宿主端口（构造一次，随 ``RealmContext`` 存活）。"""

    def __init__(self, agent: LioriumAgent, realm_id: str) -> None:
        self._agent = agent
        self._realm_id = realm_id
        self._seq = itertools.count(1)

    @property
    def realm_id(self) -> str:
        return self._realm_id

    # ------------------------------------------------------------------
    # RealmHost 协议
    # ------------------------------------------------------------------

    def emit(self, name: str, data: Mapping[str, Any]) -> None:
        """发一帧 ``realm`` 事件；``turn_id`` 取当前回合上下文（没有就不带）。"""
        self._agent._hub.publish(
            ev_realm(self._realm_id, name, dict(data), CURRENT_TURN_ID.get())
        )

    def push(
        self,
        text: str,
        *,
        bucket: str = "environment",
        auto: bool = False,
        origin: str = "",
        timeout: float | None = None,
        context: Any = (),
        images: Any = (),
        videos: Any = (),
        audios: Any = (),
        key: str = "",
    ) -> str:
        """投入站条目，返回条目 id（``context`` 可选附加 ContextItem）。

        ``key`` 非空时 id 是 ``realm:<realm_id>:<key>``（稳定：同 id 原位替换），
        缺省仍用计数器。``images`` 是图片引用，不是字节。
        """
        try:
            bucket_value = Bucket(bucket)
        except ValueError as exc:  # 枚举的报错信息对 realm 作者不够直观
            allowed = " / ".join(item.value for item in Bucket)
            raise RealmError(
                f"realm {self._realm_id!r} 的 push() 收到未知 bucket {bucket!r}（允许：{allowed}）"
            ) from exc
        if auto and bucket_value is not Bucket.MAJOR:
            raise RealmError(
                f"realm {self._realm_id!r} 的 push(auto=True) 只允许 bucket='major'"
            )
        entry_id = self._stable_id(key)
        self._agent.push(
            text,
            id=entry_id,
            bucket=bucket_value,
            flags=Flag.AUTO if auto else Flag.NONE,
            origin=origin or f"realm:{self._realm_id}",
            timeout=timeout,
            context=tuple(context or ()),
            images=normalize_images(images),
            videos=normalize_videos(videos),
            audios=normalize_audios(audios),
        )
        return entry_id

    def _stable_id(self, key: str = "") -> str:
        """带 realm 前缀的输入 id：给了 ``key`` 就稳定（同 id 原位替换），否则计数器。"""
        stable = str(key or "").strip()
        if stable:
            return f"realm:{self._realm_id}:{stable}"
        return f"realm:{self._realm_id}:{next(self._seq)}"

    def interrupt(self, reason: str = "realm") -> bool:
        """叫停当前回合；返回是否真的打断了。"""
        return self._agent._worker.interrupt(reason or "realm")

    def turn_info(self) -> TurnInfo | None:
        """当前回合身份；没有回合在跑时为 ``None``。"""
        return self._agent._worker.current_turn_info

    # ------------------------------------------------------------------
    # 队列 / 入站闸门（2026-12-04，Agile 能力包用；RealmHost 协议的**可选扩展**）
    #
    # 能力包通过 ``getattr(ctx.host, ...)`` 探测这些方法：独立宿主只实现四个主动推送
    # 动作时，AgileRealm 会明确报"宿主不支持"，而不是静默降级。
    # ------------------------------------------------------------------

    @property
    def closed(self) -> bool:
        """Agent 是否正在关闭（网关在取消 / 停用时据此决定要不要 fail-open 投递）。"""
        return bool(self._agent._closed)

    @property
    def queues(self) -> Any:
        """``AgentQueues``（``equeue.list()`` / ``equeue.mute()`` 的宿主实现）。"""
        return self._agent.queues

    def set_push_gateway(self, gateway: Any) -> None:
        """安装 ``agent.push()`` 的闸门（Agile onPush）。"""
        self._agent.set_push_gateway(gateway)

    def clear_push_gateway(self, gateway: Any) -> None:
        """摘除闸门；只有仍是同一个对象时才摘（避免误摘新装上的）。"""
        if self._agent.push_gateway is gateway:
            self._agent.set_push_gateway(None)

    def add_queue_source(self, source: Any) -> None:
        self._agent.add_queue_source(source)

    def remove_queue_source(self, name: str) -> None:
        self._agent.remove_queue_source(name)

    def on_mute(self, listener: Any) -> Any:
        """登记 mute 监听器；返回注销函数。"""
        return self._agent.on_mute(listener)

    def deliver_entry(self, entry: Any) -> None:
        """按原路径投递一条网关**已持有**的 Entry（Continue / Escalate 用）。"""
        self._agent._deliver_entry(entry)

    async def mark_muted(self, record: Any) -> None:
        """发布一条网关已持有条目的 mute（``input.muted`` + 审计帧）。"""
        await self._agent.queues.notify_recorded(record)

    def push_internal(
        self,
        text: str,
        *,
        id: str = "",
        bucket: str = "environment",
        flags: int = 0,
        auto: bool = False,
        origin: str = "agile",
        timeout: float | None = None,
        context: Any = (),
        images: Any = (),
        videos: Any = (),
        audios: Any = (),
        key: str = "",
    ) -> None:
        """宿主内部投递（绕过 onPush）；Agile 的 muted 摘要与实时视频用它。

        ``bucket`` / ``flags`` 显式表达投递语义（``auto=True`` 等价于追加
        ``Flag.AUTO``），因此 realm 能固定走 ``MAJOR + AUTO`` 而绕开 Agile 裁决。
        ``id`` 空时用 ``key``（稳定 id）或计数器。
        """
        entry_id = str(id or "").strip() or self._stable_id(key)
        self._agent.push_internal(
            text,
            id=entry_id,
            bucket=Bucket(bucket),
            flags=Flag(flags) | (Flag.AUTO if auto else Flag.NONE),
            origin=origin,
            timeout=timeout,
            context=tuple(context),
            images=normalize_images(images),
            videos=normalize_videos(videos),
            audios=normalize_audios(audios),
        )

    @property
    def allow_immediate_escalation(self) -> bool:
        """宿主是否授权 Agile Escalate 到 ``IMMEDIATE``（默认否）。"""
        return bool(getattr(self._agent, "agile_allow_immediate", False))

    def subscribe_events(self) -> Any:
        """订阅 Agent 出站事件流（只读；等效 ``agent.stream()``）。

        ``EventHub`` 保证：每个订阅者一条独立无界队列、发布永不等待 / 抛异常、
        不回放、订阅者抛错只影响自己。这里**不提供**改写事件或决定投递的端口。
        """
        return self._agent.stream()


__all__ = ["RealmHostPort"]
