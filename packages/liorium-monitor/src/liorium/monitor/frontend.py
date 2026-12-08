"""``MonitorFrontend``：一条会话的 Agent Monitor 页面（FastAPI + WebSocket）。

职责边界：

- 挂载 ``/api/rpc`` / ``/ws`` / 页面与静态资源；
- 直接订阅 ``handle.events()``，维护前端实例内的环形缓冲，WS 先 hello 再推 live；
- 不消费 realm 的 emit，也不写 Agent 事件流。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from liorium.frontend import (
    ConversationHandle,
    FrontendBase,
    FrontendSpec,
    get_frontend,
    list_frontends,
)
from liorium.frontend.http import get_registry

from .app import build_router
from .protocol import now_ms

__all__ = ["ClientConn", "MonitorConfig", "MonitorFrontend"]

_LOG = logging.getLogger("liorium.monitor.frontend")

CLIENT_CLOSE_TIMEOUT = 1.0


class MonitorConfig(BaseModel):
    """一条 ``monitor`` frontend 条目的配置。"""

    model_config = ConfigDict(extra="forbid")

    http_prefix: str = "/monitor/${conversation}"
    public_url: str = ""
    token: str = ""
    realm_id: str = "monitor"
    allowed_origins: list[str] = Field(default_factory=list)
    event_buffer: int = Field(default=2000, ge=1)
    event_buffer_bytes: int = Field(default=64 * 1024 * 1024, ge=1)
    client_queue: int = Field(default=256, ge=1)
    max_body_bytes: int = Field(default=16 * 1024 * 1024, ge=1)
    rpc_timeout: float = Field(default=30.0, gt=0)
    job_poll_ms: int = Field(default=500, ge=50)


@dataclass(eq=False)
class ClientConn:
    """一个 WS 客户端的广播出口。``eq=False`` 让集合按对象身份哈希。"""

    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    name: str = ""
    stop_code: int | None = None


class MonitorFrontend(FrontendBase):
    """单会话的 Agent Monitor 前端实例。"""

    id = "monitor"
    Config = MonitorConfig

    def __init__(self, spec: FrontendSpec) -> None:
        super().__init__(spec)
        cfg = MonitorConfig.model_validate(spec.config)
        prefix = cfg.http_prefix.replace("${conversation}", spec.conversation)
        if not prefix.startswith("/"):
            raise ValueError(f"http_prefix 必须以 / 开头：{prefix!r}")
        cfg.http_prefix = prefix.rstrip("/") or "/"
        self.config = cfg
        self.conversation = spec.conversation
        self.token = cfg.token
        self.clients: set[ClientConn] = set()
        self.seq = 0
        self._buffer: deque[tuple[dict[str, Any], int]] = deque()
        self._buffer_bytes = 0
        self._agent_id = ""
        self._mount_owner = f"{spec.id}:{spec.conversation}"
        self._mounted = False
        self._web_dir = self._resolve_web_dir()

    # -- 派生路径 / URL -------------------------------------------------

    @staticmethod
    def _resolve_web_dir() -> Path:
        override = os.environ.get("LIORIUM_MONITOR_WEB_DIST", "").strip()
        if override:
            return Path(override).expanduser()
        return Path(__file__).with_name("web")

    @property
    def web_dir(self) -> Path:
        return self._web_dir

    @property
    def prefix(self) -> str:
        return self.config.http_prefix

    def public_path(self) -> str:
        return get_registry().url_path(self.prefix)

    def page_url(self, *, origin: str | None = None) -> str:
        token = quote(self.token, safe="")
        public = self.config.public_url.strip()
        if public:
            if "token=" in public:
                return public
            separator = "&" if "?" in public else "?"
            return f"{public}{separator}token={token}"

        path = self.public_path()
        if origin:
            base = origin.rstrip("/") + path
        else:
            port = os.environ.get("LIORIUM_GATEWAY_PORT", "").strip()
            base = f"http://127.0.0.1:{port}{path}" if port else path
        return f"{base}/?token={token}"

    # -- 生命周期 -------------------------------------------------------

    async def on_start(self, handle: ConversationHandle) -> None:
        cfg = self.config
        self.token = cfg.token or secrets.token_urlsafe(24)
        status = handle.status()
        state = self._realm_state(status)
        if state != "running":
            raise RuntimeError(
                f"monitor realm 未运行（realm_id={cfg.realm_id!r}, state={state!r}）"
            )
        self._agent_id = self._agent_id_of(status)
        await get_registry().mount_router(
            cfg.http_prefix,
            build_router(self),
            owner=self._mount_owner,
        )
        self._mounted = True
        self.add_index_link(
            "Agent Monitor",
            self._index_url(),
            description="事件、工具、VFS、Realm / Frontend 状态",
            order=20,
        )
        self.spawn(
            self._pump_events(handle),
            name=f"monitor:{self.conversation}:events",
        )
        self._log_page_url()

    async def on_stop(self) -> None:
        await self.stop_clients()
        self.clients.clear()
        if not self._mounted:
            return
        self._mounted = False
        try:
            await get_registry().unmount_owner(self._mount_owner)
        except Exception:  # noqa: BLE001 - 停机阶段尽力而为
            _LOG.warning("卸载 monitor HTTP 挂载失败: %s", self._mount_owner, exc_info=True)

    def _index_url(self) -> str:
        """主索引在同一个 Gateway 上：没有 public_url 时用相对地址，换主机也能点开。"""
        if self.config.public_url.strip():
            return self.page_url()
        return f"{self.public_path()}/?token={quote(self.token, safe='')}"

    def describe(self) -> Mapping[str, Any]:
        """前端目录的二级详情（不返回 token）。"""
        path = self.public_path()
        return {
            "http_prefix": self.prefix,
            "page_path": path,
            "websocket_path": f"{path}/ws",
            "realm_id": self.config.realm_id,
            "clients": len(self.clients),
            "frames": len(self._buffer),
            "buffer_bytes": self._buffer_bytes,
            "seq": self.seq,
            "event_buffer": self.config.event_buffer,
            "event_buffer_bytes": self.config.event_buffer_bytes,
        }

    def _log_page_url(self) -> None:
        url = self.page_url()
        if url.startswith("/"):
            _LOG.info(
                "monitor 页面（会话 %s）：相对地址 %s"
                "（未设置 LIORIUM_GATEWAY_PORT，无法拼出主机端口）",
                self.conversation,
                url,
            )
        else:
            _LOG.info("monitor 页面（会话 %s）：%s", self.conversation, url)

    # -- 事件泵 / 环形缓冲 ----------------------------------------------

    async def _pump_events(self, handle: ConversationHandle) -> None:
        async for event in handle.events():
            self._append(event)

    def _append(self, event: Any) -> None:
        if hasattr(event, "to_dict"):
            payload = event.to_dict()
        elif isinstance(event, Mapping):
            payload = dict(event)
        else:
            payload = {"type": str(event)}
        self.seq += 1
        frame = {"seq": self.seq, "ts": now_ms(), "event": payload}
        size = len(json.dumps(frame, ensure_ascii=False, default=str).encode("utf-8"))
        if size <= self.config.event_buffer_bytes:
            self._buffer.append((frame, size))
            self._buffer_bytes += size
            while self._buffer and (
                len(self._buffer) > self.config.event_buffer
                or self._buffer_bytes > self.config.event_buffer_bytes
            ):
                _old, old_size = self._buffer.popleft()
                self._buffer_bytes -= old_size
        self.broadcast({"type": "event", **frame})

    def snapshot(self) -> list[dict[str, Any]]:
        return [frame for frame, _size in self._buffer]

    def hello(self) -> dict[str, Any]:
        agent_id = self._agent_id
        if not agent_id and self._handle is not None:
            agent_id = self._agent_id_of(self._handle.status())
        return {
            "type": "hello",
            "seq": self.seq,
            "conversation": self.conversation,
            "agent_id": agent_id,
            "job_poll_ms": self.config.job_poll_ms,
            "events": self.snapshot(),
        }

    # -- 只读详情 RPC ---------------------------------------------------

    def frontend_rpc(self, action: str, params: Mapping[str, Any]) -> Any:
        """``harness.frontends`` / ``harness.frontend``：只查当前会话的前端目录。"""
        if action == "harness.frontends":
            return {"frontends": list_frontends(self.conversation)}
        if action == "harness.frontend":
            frontend_id = str(params.get("id") or "").strip()
            if not frontend_id:
                raise ValueError("harness.frontend 需要非空 id")
            detail = get_frontend(self.conversation, frontend_id)
            if detail is None:
                raise ValueError(f"frontend 不存在: {frontend_id}")
            return {"frontend": detail}
        raise ValueError(f"unknown frontend action: {action!r}")

    # -- 客户端管理 -----------------------------------------------------

    def add_client(self, *, name: str = "") -> ClientConn:
        client = ClientConn(
            queue=asyncio.Queue(maxsize=self.config.client_queue),
            name=name,
        )
        self.clients.add(client)
        return client

    def remove_client(self, client: ClientConn) -> None:
        self.clients.discard(client)

    def broadcast(self, frame: Mapping[str, Any]) -> None:
        for client in list(self.clients):
            self._enqueue(client, frame)

    def _enqueue(self, client: ClientConn, frame: Mapping[str, Any]) -> None:
        try:
            client.queue.put_nowait(dict(frame))
        except asyncio.QueueFull:
            try:
                dropped = client.queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover - 单线程下不可达
                dropped = {}
            _LOG.warning(
                "monitor WS 客户端队列已满（%d），丢弃最旧帧 %r：%s",
                self.config.client_queue,
                dropped.get("type") if isinstance(dropped, Mapping) else None,
                self.conversation,
            )
            client.queue.put_nowait(dict(frame))

    async def stop_clients(self, *, text: str = "monitor stopped", code: int = 1001) -> None:
        if not self.clients:
            return
        frame = {"type": "closed", "reason": text}
        for client in list(self.clients):
            self._enqueue(client, frame)
            client.stop_code = code
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CLIENT_CLOSE_TIMEOUT
        while self.clients and loop.time() < deadline:
            await asyncio.sleep(0.02)

    # -- 状态辅助 -------------------------------------------------------

    def _realm_state(self, status: Any) -> str:
        realms = (
            status.get("realms", ())
            if isinstance(status, Mapping)
            else getattr(status, "realms", ())
        )
        for item in realms or ():
            realm_id = item.get("id") if isinstance(item, Mapping) else getattr(item, "id", "")
            if realm_id == self.config.realm_id:
                state = (
                    item.get("state")
                    if isinstance(item, Mapping)
                    else getattr(item, "state", "")
                )
                return str(state or "")
        return ""

    @staticmethod
    def _agent_id_of(status: Any) -> str:
        if isinstance(status, Mapping):
            return str(status.get("agent_id", "") or "")
        return str(getattr(status, "agent_id", "") or "")
