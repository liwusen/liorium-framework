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
/usage [reset]  Token 用量与当前上下文
/status     Agent 状态、模型、上下文
/todo       待办清单
/subagents [名字]  子代理列表 / 查看概览
/tools      当前装配的工具
/skills     已挂载技能
/id         会话 / agent / 工作区
/clear      清空对话（保留 system prompt）
/compact    手动压缩上下文
/stop       中断当前回合
/help [命令] 帮助；带命令看详细说明
其他文字直接发给模型。"""

_HELP_DETAIL = {
    "/usage": "用法：/usage 查看当前上下文与累计用量；/usage reset 清空累计。",
    "/status": "显示 Agent 运行状态、模型、上下文占用与累计用量。",
    "/todo": "读取 todo://todo.md；todo realm 未启用时提示为空。",
    "/subagents": "用法：/subagents 列子代理；/subagents <名字> 查看概览。",
    "/tools": "列出当前装配的工具名（不展开参数）。",
    "/skills": "列出 /skills 挂载点下的技能目录。",
    "/id": "显示 agent id、会话 key、工作区与模型。",
    "/clear": "清空对话历史，保留 system prompt；不调用模型。",
    "/compact": "无视阈值手动压缩一次会话历史。",
    "/stop": "中断当前正在运行的回合。",
    "/help": "显示命令总表；/help <命令> 查看单条说明。",
}


def _fmt(value: int) -> str:
    return f"{value:,}"


def _context_lines(
    tokens: int,
    window: int,
    threshold: int,
    *,
    reported: bool,
    stale: bool = False,
) -> list[str]:
    """上下文占用的人类可读行；未上报/压缩后待重报时不把旧值当真实值。"""
    if stale:
        return ["上下文：压缩后待下一回合上报"]
    if not reported:
        return ["上下文：提供商未上报"]
    if window <= 0:
        return [f"上下文：{_fmt(tokens)} tokens（窗口未知）"]
    lines = [
        f"上下文：{_fmt(tokens)} / {_fmt(window)}（{tokens / window * 100:.1f}%）"
    ]
    if threshold > 0:
        lines.append(
            f"压缩阈值：{_fmt(threshold)}（距阈值 {_fmt(max(0, threshold - tokens))}）"
        )
    return lines


def _chunks(text: str, limit: int) -> list[str]:
    if limit <= 0 or len(text) <= limit:
        return [text]
    return [text[i : i + limit] for i in range(0, len(text), limit)]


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

    def describe(self) -> dict[str, object]:
        """前端目录详情：只给事实，不返回 client / token。"""
        return {
            "account": self._config.account,
            "peer": self._peer,
            "typing": self._typing,
            "outbox": self._config.outbox,
            "client_connected": self._client is not None,
            "context_tokens": len(self._tokens),
        }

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
        argument = parts[1].strip() if len(parts) > 1 else ""
        async with self._commands:
            try:
                if command == "/help":
                    await self._reply(self._help_text(argument))
                elif command == "/usage":
                    await self._usage_command(argument)
                elif command == "/status":
                    await self._reply(self._status_text())
                elif command == "/clear":
                    await self.handle.reset_dialog()
                    await self._reply("已清空对话（system prompt 保留）")
                elif command == "/compact":
                    await self._reply("正在压缩上下文…")
                    changed = await self.handle.compact()
                    text = "压缩完成" if changed else "没有可压缩的历史轮次"
                    if changed:
                        text += "\n上下文占用会在下一回合后更新"
                    await self._reply(text)
                elif command == "/stop":
                    stopped = await self.handle.interrupt()
                    await self._reply(
                        "已请求中断" if stopped else "当前没有运行中的回合"
                    )
                elif command == "/todo":
                    await self._reply(await self._todo_text())
                elif command == "/subagents":
                    await self._reply(await self._subagents_text(argument))
                elif command == "/tools":
                    await self._reply(self._tools_text())
                elif command == "/skills":
                    await self._reply(await self._skills_text())
                elif command == "/id":
                    await self._reply(self._id_text())
                else:
                    await self._reply(f"未知命令：{command}\n{_HELP}")
            except Exception as exc:  # noqa: BLE001 - 命令失败要回话，不能静默
                _LOG.error("命令 %s 失败: %s", command, exc, exc_info=exc)
                await self._reply(f"命令失败：{exc}")

    async def _usage_command(self, argument: str) -> None:
        if argument.lower() == "reset":
            await self.handle.reset_usage()
            await self._reply("已清空本会话的累计 Token 用量")
            return
        if argument:
            await self._reply("用法：/usage 或 /usage reset")
            return
        usage = await self.handle.usage()
        totals = usage.totals
        lines = [f"Token 用量 · {usage.model or self.handle.status().agent_id}"]
        lines.extend(
            _context_lines(
                usage.context_tokens,
                usage.context_window,
                usage.compact_threshold,
                reported=usage.context_reported,
                stale=usage.context_stale,
            )
        )
        if totals.calls:
            lines.append(
                f"累计：输入 {_fmt(totals.input_tokens)} · 输出 {_fmt(totals.output_tokens)}"
                f" · 缓存读 {_fmt(totals.cache_read_tokens)}"
            )
            lines.append(
                f"总计：{_fmt(totals.total_tokens)} tokens · 模型调用 {totals.calls} 次"
            )
        else:
            lines.append("累计：暂无 provider 上报的用量")
        await self._reply("\n".join(lines))

    def _help_text(self, argument: str) -> str:
        if not argument:
            return _HELP
        key = argument.split(maxsplit=1)[0].lower()
        if not key.startswith("/"):
            key = f"/{key}"
        detail = _HELP_DETAIL.get(key)
        if detail is None:
            return f"未知命令：{key}\n{_HELP}"
        return detail

    async def _todo_text(self) -> str:
        try:
            text = await self.handle.read_text("todo://todo.md")
        except Exception as exc:  # noqa: BLE001 - 未启用/没有清单都按空处理
            _LOG.debug("读取 todo 失败: %s", exc)
            return "当前没有待办（todo realm 未启用或清单为空）"
        text = text.strip()
        return text or "当前没有待办"

    async def _subagents_text(self, name: str) -> str:
        if name:
            path = f"subagents://{name}/overview.md"
            try:
                text = await self.handle.read_text(path)
            except Exception as exc:  # noqa: BLE001 - 不存在/未启用都按空处理
                _LOG.debug("读取子代理概览失败: %s", exc)
                return f"没有这个子代理：{name}"
            text = text.strip()
            return text or f"子代理 {name} 暂无概览"
        try:
            names = await self.handle.list_vfs("/subagents")
        except Exception as exc:  # noqa: BLE001 - 未启用按空处理
            _LOG.debug("列出子代理失败: %s", exc)
            names = ()
        if not names:
            return "还没有子代理"
        return "子代理：\n" + "\n".join(f"- {item}" for item in names)

    def _tools_text(self) -> str:
        names = self.handle.tool_names()
        if not names:
            return "当前没有装配工具"
        return f"工具（{len(names)}）：\n" + "\n".join(f"- {name}" for name in names)

    async def _skills_text(self) -> str:
        try:
            names = await self.handle.list_vfs("/skills")
        except Exception as exc:  # noqa: BLE001 - 未挂载按空处理
            _LOG.debug("列出技能失败: %s", exc)
            names = ()
        if not names:
            return "没有已挂载技能"
        return f"技能（{len(names)}）：\n" + "\n".join(f"- {name}" for name in names)

    def _id_text(self) -> str:
        status = self.handle.status()
        lines = [
            f"agent：{status.agent_id}",
            f"会话：{self._peer}",
            f"模型：{self.handle.model}",
            f"工作区：{self.handle.workspace}",
        ]
        return "\n".join(lines)

    async def _reply(self, text: str) -> None:
        client = self._client
        if client is None:
            return
        for chunk in _chunks(text, self._config.max_chars):
            try:
                await client.send_text(self._peer, chunk, self._tokens.get(self._peer))
            except NeedsRelogin as exc:
                _LOG.error("命令回复失败（等待重新登录）: %s", exc)
                return
            except WechatError as exc:
                _LOG.error("命令回复失败: %s", exc)
                return

    def _status_text(self) -> str:
        status = self.handle.status()
        usage = getattr(status, "usage", None)
        model = getattr(status, "model", "")
        lines = [
            f"agent：{status.agent_id}",
            f"状态：{'运行中' if status.running else '空闲'}",
            f"当前回合：{status.turn_id or '-'}",
            f"队列：{status.queue_depth} 条（待注入 {status.pending_context}）",
            f"消息数：{status.messages}",
            f"epoch：{status.epoch.value}",
        ]
        if model:
            lines.append(f"模型：{model}")
        if usage is not None:
            lines.extend(
                _context_lines(
                    usage.context_tokens,
                    getattr(status, "context_window", 0),
                    getattr(status, "compact_threshold", 0),
                    reported=usage.context_tokens > 0,
                    stale=getattr(status, "context_stale", False),
                )
            )
            lines.append(
                f"累计：{_fmt(usage.total_tokens)} tokens · 模型调用 {usage.calls} 次"
            )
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
