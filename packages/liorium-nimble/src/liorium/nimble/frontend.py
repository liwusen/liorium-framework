"""``NimbleFrontend``：把进程级 hub 接到一条会话上。

它不拥有窗口数据，也不决定唤醒；只做三件事：

1. 启动时把配置登记给 hub，并按 ``(agent_id, inbox_dir)`` 认领页面消息；
2. 页面消息 → ``send_to_realm("nimble", "nimble.message", ...)``；
3. 订阅 ``nimble`` realm 的帧，把 ``nimble.message`` 转发给 hub 的 WS。

前端停止只解除认领；窗口仍在时 hub 继续服务（页面会暂时拿到 503，直到新的 frontend
认领同一 owner）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from liorium.frontend import (
    ConversationHandle,
    FrontendBase,
    FrontendSpec,
    unregister_index_links,
)

from .config import NimbleFrontendConfig
from .hub import NimbleHub, get_hub

__all__ = ["NimbleFrontend"]

_LOG = logging.getLogger("liorium.nimble.frontend")


class NimbleFrontend(FrontendBase):
    """一条会话的灵动窗口通道。"""

    id = "nimble"
    Config = NimbleFrontendConfig

    def __init__(self, spec: FrontendSpec) -> None:
        super().__init__(spec)
        self._config = NimbleFrontendConfig.model_validate(spec.config)
        self._hub: NimbleHub | None = None
        self._owner: tuple[str, str] | None = None

    async def on_start(self, handle: ConversationHandle) -> None:
        hub = get_hub()
        hub.configure(self._config)
        owner = (handle.status().agent_id, str(handle.inbox_dir))
        self._hub = hub
        self._owner = owner
        hub.register_frontend(owner, self._on_page_message)
        self._sync_index_links()
        self.spawn(self._pump(handle), name=f"nimble:{handle.conversation}:out")
        _LOG.info(
            "nimble frontend started conversation=%s owner=%s",
            handle.conversation,
            owner,
        )

    def describe(self) -> dict[str, object]:
        hub, owner = self._hub, self._owner
        windows = hub.list_windows(owner) if hub is not None and owner is not None else []
        return {
            "public_base": str(getattr(hub, "public_base", "") or "") if hub is not None else "",
            "windows": len(windows),
            "tunnel": bool(self._config.tunnel),
        }

    async def on_stop(self) -> None:
        hub, owner = self._hub, self._owner
        self._hub = None
        self._owner = None
        if hub is not None and owner is not None:
            await hub.unregister_frontend(owner)

    def _sync_index_links(self) -> None:
        """把当前 owner 的灵动窗口登记到主索引；窗口增删后重算。"""
        hub, owner = self._hub, self._owner
        if hub is None or owner is None:
            return
        # 同一前端可能有多条窗口链接；先清掉本前端的旧链接再重建。
        unregister_index_links(self.spec.conversation, self.spec.id)
        for window in hub.list_windows(owner):
            self.add_index_link(
                window.title or window.window_id,
                hub.window_link(window),
                description=f"灵动窗口 · {window.window_id}",
                order=30,
            )

    # -- 页面 → Agent ---------------------------------------------------

    async def _on_page_message(
        self, window_id: str, payload: Any, wake: bool
    ) -> bool:
        try:
            result = await self.handle.send_to_realm(
                "nimble",
                "nimble.message",
                {"window_id": window_id, "payload": payload, "wake": wake},
            )
        except Exception as exc:  # noqa: BLE001 - realm 停止 / Agent 关闭：返回失败给页面
            _LOG.warning("nimble 页面消息投递失败 %s: %s", window_id, exc)
            return False
        return bool(result) if result is not None else True

    # -- Agent → 页面 ---------------------------------------------------

    async def _pump(self, handle: ConversationHandle) -> None:
        async for item in handle.outbound(
            sources=("realm",),
            kinds=("realm",),
            realms=("nimble",),
        ):
            hub = self._hub
            if hub is None:
                return
            owner = item.data.get("owner")
            if owner is not None and self._owner is not None:
                if isinstance(owner, Mapping):
                    owner_pair = (
                        str(owner.get("agent_id") or ""),
                        str(owner.get("inbox_dir") or ""),
                    )
                else:
                    owner_pair = tuple(str(part) for part in owner)
                if owner_pair != self._owner:
                    continue
            if item.name == "nimble.created":
                self._sync_index_links()
            elif item.name == "nimble.message":
                await hub.publish(
                    str(item.data.get("window_id") or ""),
                    item.data.get("payload"),
                )
            elif item.name == "nimble.closed":
                window_id = str(item.data.get("window_id") or "")
                if window_id:
                    await hub.close_window(
                        window_id,
                        reason=str(item.data.get("reason") or "closed"),
                    )
                self._sync_index_links()

    def __repr__(self) -> str:  # pragma: no cover - 调试
        return f"<NimbleFrontend conversation={self.spec.conversation!r}>"
