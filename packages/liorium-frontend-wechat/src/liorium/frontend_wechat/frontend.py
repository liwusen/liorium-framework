"""每会话的微信前端：把某个人（peer）的消息投给 Agent，把回复发回去。

职责边界（``docs/design/pool.md`` §8.5）：

- 入站过滤/去重/游标在客户端；本对象只管“我这个 peer 的收发”；
- 出站用 ``outbound(kinds=("reply", "error", "notice"), streaming=False, max_chars=...)``；
- typing 走原始事件（``events()``），回合开始置 1、终态置 2、中途每 15s 续 1。
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from liorium.frontend import (
    Attachment,
    ConversationHandle,
    FrontendBase,
    FrontendSpec,
    Inbound,
)

from .cache import get_client, release_client
from .client import ClientConfig, NeedsRelogin, WechatClient, WechatError
from .crypto import MediaUnavailable
from .protocol import BASE_URL

__all__ = ["WechatConfig", "WechatFrontend", "make_wechat_frontend"]

_LOG = logging.getLogger("liorium.frontend.wechat")

_HELP = """微信命令：
/status   查看 Agent 状态
/clear    清空对话（保留 system prompt）
/compact  手动压缩上下文
/stop     中断当前回合
/help     显示本帮助
其他文字直接发给模型。"""


class WechatConfig(BaseModel):
    """一条微信 frontend 条目的配置。"""

    model_config = ConfigDict(extra="forbid")

    account: str = "default"
    base_url: str = BASE_URL
    peer: str | None = None
    """可选自检：必须与池注入的 ``conversation`` 一致（一般直接省略）。"""
    max_chars: int = Field(default=2000, ge=1)
    typing: bool = True
    outbox: str = "outbox"
    """回合结束后扫描工作区里的这个目录并发送其中的文件；空串 = 关闭。"""
    replay_backlog: bool = False
    request_timeout: float = Field(default=40.0, gt=0)
    token_check_interval: float = Field(default=300.0, gt=0)


class WechatFrontend(FrontendBase):
    """一条微信会话（一个 peer）的前端实例。"""

    id = "wechat"
    Config = WechatConfig

    def __init__(self, spec: FrontendSpec) -> None:
        super().__init__(spec)
        self._config = WechatConfig.model_validate(spec.config)
        self._peer = spec.conversation
        self._client: WechatClient | None = None
        self._tokens: dict[str, str] = {}
        self._typing = self._config.typing
        self._outbox_failed: dict[str, tuple[int, int]] = {}
        self._commands = asyncio.Lock()

    # -- 生命周期 -------------------------------------------------------

    async def on_start(self, handle: ConversationHandle) -> None:
        cfg = self._config
        if cfg.peer and cfg.peer != self._peer:
            raise ValueError(
                f"配置里的 peer={cfg.peer!r} 与池注入的 conversation={self._peer!r} 不一致"
            )
        self._client = await get_client(
            ClientConfig(
                account=cfg.account,
                base_url=cfg.base_url,
                replay_backlog=cfg.replay_backlog,
                request_timeout=cfg.request_timeout,
                token_check_interval=cfg.token_check_interval,
                typing=cfg.typing,
            )
        )
        self._client.subscribe(self._peer, self._on_inbound)
        self.spawn(self._pump(handle), name=f"wechat:{cfg.account}:{self._peer}:out")
        if cfg.outbox:
            self.spawn(
                self._outbox_loop(handle),
                name=f"wechat:{cfg.account}:{self._peer}:outbox",
            )
        if cfg.typing:
            self.spawn(
                self._typing_loop(handle),
                name=f"wechat:{cfg.account}:{self._peer}:typing",
            )

    async def on_stop(self) -> None:
        await self._cancel_tasks()
        client = self._client
        if client is None:
            return
        client.unsubscribe(self._peer, self._on_inbound)
        self._client = None
        await release_client(client)

    # -- 入站 -----------------------------------------------------------

    async def _on_inbound(self, inbound: Inbound) -> None:
        token = inbound.meta.get("context_token")
        if isinstance(token, str) and token:
            self._tokens[inbound.conversation] = token
        text = inbound.text.strip()
        if not inbound.attachments and text.startswith("/"):
            self.spawn(
                self._run_command(text),
                name=f"wechat:{self._config.account}:{self._peer}:cmd",
            )
            return
        await self.handle.deliver(inbound)

    # -- 斜杠命令 -------------------------------------------------------

    async def _run_command(self, line: str) -> None:
        parts = line.split(maxsplit=1)
        command = parts[0].lower()
        async with self._commands:
            try:
                if command == "/help":
                    await self._reply(_HELP)
                elif command == "/status":
                    await self._reply(self._status_text())
                elif command == "/clear":
                    await self.handle.reset_dialog()
                    await self._reply("已清空对话（system prompt 保留）")
                elif command == "/compact":
                    await self._reply("正在压缩上下文…")
                    changed = await self.handle.compact()
                    await self._reply(
                        "压缩完成" if changed else "没有可压缩的历史轮次"
                    )
                elif command == "/stop":
                    stopped = await self.handle.interrupt()
                    await self._reply(
                        "已请求中断" if stopped else "当前没有运行中的回合"
                    )
                else:
                    await self._reply(f"未知命令：{command}\n{_HELP}")
            except Exception as exc:  # noqa: BLE001 - 命令失败要回话，不能静默
                _LOG.error("命令 %s 失败: %s", command, exc, exc_info=exc)
                await self._reply(f"命令失败：{exc}")

    async def _reply(self, text: str) -> None:
        client = self._client
        if client is None:
            return
        try:
            await client.send_text(self._peer, text, self._tokens.get(self._peer))
        except NeedsRelogin as exc:
            _LOG.error("命令回复失败（等待重新登录）: %s", exc)
        except WechatError as exc:
            _LOG.error("命令回复失败: %s", exc)

    def _status_text(self) -> str:
        status = self.handle.status()
        lines = [
            f"agent：{status.agent_id}",
            f"状态：{'运行中' if status.running else '空闲'}",
            f"当前回合：{status.turn_id or '-'}",
            f"队列：{status.queue_depth} 条（待注入 {status.pending_context}）",
            f"消息数：{status.messages}",
            f"epoch：{status.epoch.value}",
        ]
        if status.realms:
            realms = ", ".join(f"{item.id}:{item.state}" for item in status.realms)
            lines.append(f"realm：{realms}")
        return "\n".join(lines)

    # -- 出站 -----------------------------------------------------------

    async def _pump(self, handle: ConversationHandle) -> None:
        client = self._client
        assert client is not None
        async for message in handle.outbound(
            kinds=("reply", "error", "notice"),
            streaming=False,
            max_chars=self._config.max_chars,
        ):
            token = self._tokens.get(self._peer)
            if message.text:
                try:
                    await client.send_text(self._peer, message.text, token)
                except NeedsRelogin as exc:
                    _LOG.error("发送失败（%s），等待重新登录: %s", message.kind, exc)
                    return
                except WechatError as exc:
                    _LOG.error("发送失败（%s）: %s", message.kind, exc)
            for attachment in message.attachments:
                try:
                    await self._send_attachment(client, attachment, token)
                except NeedsRelogin as exc:
                    _LOG.error("附件发送失败，等待重新登录: %s", exc)
                    return
                except (WechatError, MediaUnavailable, OSError) as exc:
                    _LOG.error("附件发送失败: %s", exc)

    async def _send_attachment(
        self, client: WechatClient, attachment: Attachment, token: str | None
    ) -> None:
        data = attachment.read()
        if data is None:
            _LOG.debug("附件没有内容，跳过: %r", attachment)
            return
        kind = attachment.kind if attachment.kind in ("image", "video", "audio", "file") else "file"
        name = attachment.name or f"{kind}-{int(time.time() * 1000)}"
        await client.send_media(
            self._peer,
            kind=kind,
            data=data,
            name=name,
            context_token=token,
            mime=attachment.mime,
        )

    # -- outbox ---------------------------------------------------------

    async def _outbox_loop(self, handle: ConversationHandle) -> None:
        """每回合 ``done`` 后把工作区 ``outbox/`` 里的文件发给这个 peer。"""
        async for event in handle.events():
            if event.type == "done":
                await self._flush_outbox(handle)

    async def _flush_outbox(self, handle: ConversationHandle) -> None:
        client = self._client
        if client is None:
            return
        token = self._tokens.get(self._peer)
        if token is None:
            return
        root = getattr(handle, "workspace", None)
        if root is None:
            return
        folder = Path(root) / self._config.outbox
        if not folder.is_dir():
            return
        for path in sorted(folder.iterdir()):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError as exc:
                _LOG.debug("outbox 读取 stat 失败 %s: %s", path, exc)
                continue
            signature = (stat.st_mtime_ns, stat.st_size)
            if self._outbox_failed.get(str(path)) == signature:
                continue
            try:
                data = await asyncio.to_thread(path.read_bytes)
            except OSError as exc:
                _LOG.warning("outbox 读取失败 %s: %s", path, exc)
                continue
            try:
                await client.send_media(
                    self._peer,
                    kind=_media_kind(path.name),
                    data=data,
                    name=path.name,
                    context_token=token,
                )
            except NeedsRelogin as exc:
                _LOG.error("outbox 发送失败，等待重新登录: %s", exc)
                return
            except (WechatError, MediaUnavailable, OSError) as exc:
                _LOG.error("outbox 发送失败 %s: %s", path, exc)
                self._outbox_failed[str(path)] = signature
                continue
            self._outbox_failed.pop(str(path), None)
            try:
                path.unlink()
            except OSError as exc:
                _LOG.warning("outbox 发送成功但删除失败 %s: %s", path, exc)

    # -- typing ---------------------------------------------------------

    async def _typing_loop(self, handle: ConversationHandle) -> None:
        client = self._client
        assert client is not None
        last = 0.0
        async for event in handle.events():
            token = self._tokens.get(self._peer)
            if event.type == "start":
                last = time.monotonic()
                await client.set_typing(self._peer, True, token)
            elif event.type in (
                "delta",
                "reasoning_delta",
                "tool_start",
                "tool_result",
            ):
                now = time.monotonic()
                if now - last >= 15.0:
                    last = now
                    await client.set_typing(self._peer, True, token)
            elif event.type in ("done", "interrupted", "error"):
                last = 0.0
                await client.set_typing(self._peer, False, token)

    @property
    def peer(self) -> str:
        return self._peer

    @property
    def account(self) -> str:
        return self._config.account

    def __repr__(self) -> str:  # pragma: no cover - 日志用
        return f"<WechatFrontend account={self._config.account!r} peer={self._peer!r}>"


def _media_kind(name: str) -> str:
    mime, _ = mimetypes.guess_type(name)
    if mime:
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("audio/"):
            return "audio"
    return "file"


def make_wechat_frontend(spec: FrontendSpec) -> WechatFrontend:
    """工厂入口（profile 里 ``source`` 可以指向它，也可以指向类）。"""
    return WechatFrontend(spec)


make_wechat_frontend.id = WechatFrontend.id  # type: ignore[attr-defined]
make_wechat_frontend.Config = WechatConfig  # type: ignore[attr-defined]
