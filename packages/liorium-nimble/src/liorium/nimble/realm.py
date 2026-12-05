"""``NimbleRealm``：窗口会话、``nimble://`` VFS、工具与唤醒策略。

窗口的运行时数据在进程级 :class:`~liorium.nimble.hub.NimbleHub`；本 realm 是
**域层**：

- 工具：``show_nimble_window`` / ``close_nimble_window``；
- VFS：``nimble://<id>/{summary,console,code-readonly}``（动态节点）；
- 唤醒：页面消息只在 ``wake=true`` 时 ``ctx.push(bucket="major")``；
- 生命周期：``lifespan`` 到期关闭并唤醒一次；Agent 主动关闭不唤醒；
- 文档：``agent://docs/nimble/README.md`` + 三份模板。

窗口不持久化：进程结束即结束（HTTP 链接由 tunnel 域名决定，重启后旧链接不可恢复）。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from liorium.core.errors import RealmError
from liorium.core.types import Text, VfsContent, content_to_text
from liorium.realm_base import BaseRealm, RealmMessage, realm_tool
from liorium.vfs.fs import VirtualFileSystem
from liorium.vfs.node import VfsMount, VfsNode

from .config import NimbleRealmConfig
from .hub import NimbleWindow, get_hub

__all__ = ["DOCS_PREFIX", "DOC_URI", "MOUNT_PREFIX", "NimbleRealm"]

MOUNT_PREFIX = "/nimble"
"""挂载点（``nimble://`` ≡ ``/nimble``）。"""

DOCS_PREFIX = "/docs/nimble"
"""文档挂载点（``agent://docs/nimble``）。"""

DOC_URI = "agent://docs/nimble/README.md"
"""使用说明的 URI（``/docs/nimble/README.md``）。"""

DOCS_DIR = "docs"
DOCS_NAMESPACE = "NIMBLE"
MAX_HTML_BYTES = 512 * 1024


def _resource_text(*parts: str) -> str:
    return (
        resources.files("liorium.nimble")
        .joinpath(DOCS_DIR, DOCS_NAMESPACE, *parts)
        .read_text(encoding="utf-8")
    )


def _json_dumps(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class NimbleRealm(BaseRealm):
    """灵动窗口能力包。"""

    id = "nimble"
    state_scope = "agent"
    instance_scope = "agent"

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        self._cfg = NimbleRealmConfig.model_validate(self.config)
        self._owner: tuple[str, str] | None = None
        self._windows: set[str] = set()
        self._expiry: dict[str, asyncio.Task[Any]] = {}
        self._vfs = VirtualFileSystem(owner_id="nimble")
        self._vfs.root.description = "灵动窗口命名空间"
        self._docs_vfs = VirtualFileSystem(root_name="nimble-docs", owner_id="nimble:docs")
        self._docs_vfs.root.description = "灵动窗口使用说明"
        self._install_docs()

    # ------------------------------------------------------------------
    # 文档挂载（包内资源）
    # ------------------------------------------------------------------

    def _install_docs(self) -> None:
        self._docs_vfs.root.add_child(
            VfsNode(
                name="README.md",
                content=Text(_resource_text("README.md")),
                description="完整使用说明",
                should_be_included_in_search=False,
            )
        )
        templates = VfsNode(name="templates", is_directory=True, description="内置 HTML 模板")
        for name, description in (
            ("tictactoe.html", "三子棋"),
            ("gomoku.html", "五子棋"),
            ("wordle.html", "Wordle 猜词"),
        ):
            templates.add_child(
                VfsNode(
                    name=name,
                    content=Text(_resource_text("templates", name)),
                    description=description,
                    should_be_included_in_search=False,
                )
            )
        self._docs_vfs.root.add_child(templates)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        if self.ctx is None:
            return
        self._owner = _owner_key(self.ctx.agent_id, self.ctx.inbox_dir)
        hub = get_hub()
        if not hub.configured:
            self.log.info("nimble frontend 未装配；窗口工具会返回明确错误")
            return
        for window in hub.list_windows(self._owner):
            self._windows.add(window.window_id)
            self._register_nodes(window)
            self._schedule_expiry(window)

    async def on_stop(self) -> None:
        hub = get_hub()
        for window_id in list(self._windows):
            task = self._expiry.pop(window_id, None)
            if task is not None:
                task.cancel()
            if hub.configured:
                await hub.close_window(window_id, reason="agent_stopped")
            self._unregister_nodes(window_id)
        self._windows.clear()

    # ------------------------------------------------------------------
    # 四件套：工具 / 挂载 / 提示词
    # ------------------------------------------------------------------

    @realm_tool
    async def show_nimble_window(
        self,
        html: str,
        title: str = "灵动交互",
        recall_text: str = "用户仍在处理这个灵动窗口，请查看用户是否已完成操作。",
        lifespan: int = 0,
        metadata_json: str = "{}",
    ) -> str:
        """创建一个 HTTP 托管的交互页面，返回用户可打开的链接。

        html 只接受 body 片段（不要传 <!doctype> / <html>）；可用
        `path:agent://docs/nimble/templates/gomoku.html` 等模板，或
        `path:相对工作区的文件`。工具结果里的链接必须原样告诉用户。

        页面通过 console 双向通信：用户消息是 `Frontend>` 行，你 write
        `nimble://<window_id>/console` 就是 `You>` 行。完整协议见
        `agent://docs/nimble/README.md`。

        Args:
            html (str): body 片段，或 `path:{URI}`。
            title (str): 页面标题。
            recall_text (str): 窗口用途；唤醒时附在提示里。
            lifespan (int): 最长存活秒数；0 = realm 默认值。
            metadata_json (str): 任意 JSON 对象，写进 summary。
        """
        if self.ctx is None:
            raise RealmError("nimble realm 尚未 start()")
        hub = get_hub()
        if not hub.configured:
            return (
                "创建灵动窗口失败：nimble frontend 未启动。"
                "请在 profile.frontends 中声明 liorium.nimble:NimbleFrontend，"
                "或通过 gateway/CLI 启动带该 frontend 的会话。"
            )
        owner = self._owner
        if owner is None:
            owner = _owner_key(self.ctx.agent_id, self.ctx.inbox_dir)
            self._owner = owner
        self._prune_closed(hub)
        if len(self._windows) >= self._cfg.max_windows:
            return (
                f"创建灵动窗口失败：已有 {len(self._windows)} 个窗口，"
                f"达到上限 max_windows={self._cfg.max_windows}。先关闭不用的窗口。"
            )

        try:
            body = await self._resolve_html(html)
            metadata = json.loads(metadata_json or "{}")
            if not isinstance(metadata, dict):
                raise ValueError("metadata_json 必须是 JSON 对象")
        except Exception as exc:  # noqa: BLE001 - 工具边界给模型可读文本
            return f"创建灵动窗口失败: {exc}"

        if len(body.encode("utf-8")) > MAX_HTML_BYTES:
            return f"创建灵动窗口失败：HTML 超过 {MAX_HTML_BYTES} 字节上限"

        lifespan = int(lifespan) if int(lifespan or 0) > 0 else self._cfg.default_lifespan
        try:
            window = await hub.create_window(
                title=title or "灵动交互",
                html=body,
                owner=owner,
                recall_text=recall_text,
                metadata=metadata,
                lifespan=lifespan,
            )
        except Exception as exc:  # noqa: BLE001 - 启动 hub / tunnel 失败
            return f"创建灵动窗口失败: {exc}"

        self._windows.add(window.window_id)
        self._register_nodes(window)
        self._schedule_expiry(window)
        self.ctx.emit(
            "nimble.created",
            {
                "window_id": window.window_id,
                "title": window.title,
                "owner": {"agent_id": owner[0], "inbox_dir": owner[1]},
                "expires_at": window.expires_at,
            },
        )
        link = hub.window_link(window)
        if hub.config.public_url.strip():
            remote = "自定义公网地址"
        elif hub.remote_available:
            remote = "Cloudflare Quick Tunnel"
        else:
            remote = "仅本地"
        note = f"\n隧道错误: {hub.tunnel_error}" if hub.tunnel_error else ""
        return (
            f"灵动窗口已创建，请把下面的链接原样告诉用户（手机/桌面浏览器直接打开）：\n"
            f"{link}\n"
            f"- window_id: {window.window_id}\n"
            f"- 访问方式: {remote}{note}\n"
            f"- 到期时间: {datetime.fromtimestamp(window.expires_at).isoformat(timespec='seconds')}\n"
            f"- 通信节点: nimble://{window.window_id}/{{summary,console,code-readonly}}\n"
            f"- 完整协议: {DOC_URI}\n"
            f"窗口是非阻塞的：用户操作会通过 console 唤醒你，用 write 写 console 回复。"
        )

    @realm_tool
    async def close_nimble_window(
        self, window_id: str, reason: str = "closed_by_agent"
    ) -> str:
        """关闭一个灵动窗口；清理 VFS 节点与到期任务。不会唤醒你自己。

        Args:
            window_id (str): `show_nimble_window` 返回的 window_id。
            reason (str): 关闭原因。
        """
        window = self._owned(window_id)
        if window is None:
            return f"未找到 window_id={window_id} 对应的灵动窗口。"
        await get_hub().close_window(window_id, reason=reason)
        task = self._expiry.pop(window_id, None)
        if task is not None:
            task.cancel()
        self._windows.discard(window_id)
        self._unregister_nodes(window_id)
        if self.ctx is not None:
            self.ctx.emit(
                "nimble.closed",
                {"window_id": window_id, "reason": reason, "owner": list(self._owner or ())},
            )
        return f"灵动窗口已关闭，window_id={window_id}"

    def prompt_fragment(self) -> str:
        return (
            "灵动窗口（`nimble://`，HTTP 托管）：\n"
            "- 需要表单 / 确认 / 小游戏时用 `show_nimble_window` 创建；工具结果里的链接"
            "必须原样告诉用户，用户用浏览器打开。\n"
            "- 窗口 `nimble://<id>/console` 是双向通道：`Frontend>` 是用户消息，"
            "`write` 该路径即 `You>` 并实时送达页面；`summary` 可写，`code-readonly` 只读。\n"
            "- 页面 `sendMessage(true, payload)` 才会唤醒你；`false` 只记录。"
            "你主动关窗不会再唤醒自己，用户点 × 会唤醒一次。\n"
            f"- 完整协议、JS API、模板与配色：`read {DOC_URI}`；"
            "不要凭记忆猜页面 API。"
        )

    def mounts(self) -> dict[str, VfsMount]:
        return {
            MOUNT_PREFIX: VfsMount(prefix=MOUNT_PREFIX, vfs=self._vfs, readonly=False),
            DOCS_PREFIX: VfsMount(
                prefix=DOCS_PREFIX,
                vfs=self._docs_vfs,
                readonly=True,
                description="灵动窗口完整说明（README.md + 模板）",
            ),
        }

    # ------------------------------------------------------------------
    # 宿主消息
    # ------------------------------------------------------------------

    async def on_message(self, message: RealmMessage) -> Any:
        verb = message.name.rsplit(".", 1)[-1].strip().lower()
        data = message.data
        if verb == "message":
            return await self._on_page_message(data)
        if verb == "close":
            return await self._on_page_close(data)
        if verb == "list":
            return self._list_text()
        raise RealmError(
            f"nimble realm 不认识消息 {message.name!r}"
            "（支持 nimble.message / nimble.close / nimble.list）"
        )

    async def _on_page_message(self, data: dict[str, Any]) -> str:
        window = self._owned(str(data.get("window_id") or ""))
        if window is None:
            raise RealmError(f"未知或不属于本 Agent 的 window_id: {data.get('window_id')!r}")
        payload = data.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "window-closed":
            return await self._on_page_close(
                {
                    "window_id": window.window_id,
                    "by_agent": bool(payload.get("by_agent", False)),
                    "reason": payload.get("reason") or "closed_by_user",
                }
            )
        get_hub().append_console(window.window_id, f"Frontend>{_json_dumps(payload)}")
        if bool(data.get("wake", False)) and self.ctx is not None:
            self.ctx.push(
                self._recall(window),
                bucket="major",
                origin="nimble",
            )
            return "woken"
        return "recorded"

    async def _on_page_close(self, data: dict[str, Any]) -> str:
        window_id = str(data.get("window_id") or "")
        window = self._owned(window_id)
        if window is None:
            raise RealmError(f"未知或不属于本 Agent 的 window_id: {window_id!r}")
        by_agent = bool(data.get("by_agent", False))
        reason = str(data.get("reason") or ("closed_by_agent" if by_agent else "closed_by_user"))
        await get_hub().close_window(window_id, reason=reason)
        task = self._expiry.pop(window_id, None)
        if task is not None:
            task.cancel()
        self._windows.discard(window_id)
        self._unregister_nodes(window_id)
        if self.ctx is not None:
            self.ctx.emit(
                "nimble.closed",
                {"window_id": window_id, "reason": reason, "owner": list(self._owner or ())},
            )
            if not by_agent:
                self.ctx.push(
                    f"灵动窗口 {window_id}（{window.title}）已被用户关闭（{reason}）。",
                    bucket="major",
                    origin="nimble",
                )
        return "closed"

    def _list_text(self) -> str:
        hub = get_hub()
        if not hub.configured or self._owner is None:
            return "（没有可用的灵动窗口：nimble frontend 未启动）"
        windows = hub.list_windows(self._owner)
        if not windows:
            return "（没有打开的灵动窗口）"
        lines = []
        for window in windows:
            lines.append(
                f"- {window.window_id} [{window.title}] "
                f"到期 {datetime.fromtimestamp(window.expires_at).isoformat(timespec='seconds')} "
                f"{hub.window_link(window)}"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 页面 → console 写入（VFS）
    # ------------------------------------------------------------------

    async def _write_console(self, window_id: str, content: VfsContent) -> str:
        window = self._owned(window_id)
        if window is None:
            raise FileNotFoundError(f"nimble 窗口不存在: {window_id}")
        text = content_to_text(content) if content is not None else None
        if text is None or not text.strip():
            raise ValueError("console 消息不能为空")
        raw = text.strip()
        try:
            payload: Any = json.loads(raw)
            line = _json_dumps(payload)
        except (json.JSONDecodeError, ValueError):
            payload = raw
            line = raw
        hub = get_hub()
        hub.append_console(window_id, f"You>{line}")
        if self.ctx is not None:
            self.ctx.emit(
                "nimble.message",
                {
                    "window_id": window_id,
                    "payload": payload,
                    "owner": list(self._owner or ()),
                },
            )
        if isinstance(payload, dict) and payload.get("type") == "command":
            if payload.get("command") == "close-window":
                await hub.close_window(window_id, reason="closed_by_agent")
                task = self._expiry.pop(window_id, None)
                if task is not None:
                    task.cancel()
                self._windows.discard(window_id)
                self._unregister_nodes(window_id)
                return "已关闭窗口"
        return text

    async def _write_summary(self, window_id: str, content: VfsContent) -> None:
        if self._owned(window_id) is None:
            raise FileNotFoundError(f"nimble 窗口不存在: {window_id}")
        text = content_to_text(content) if content is not None else ""
        get_hub().write_summary(window_id, text or "")

    def _summary_text(self, window: NimbleWindow) -> str:
        hub = get_hub()
        remain = max(0, int(window.expires_at - _now()))
        body = window.summary_text or "\n".join(
            [
                f"标题: {window.title}",
                f"用途: {window.recall_text}",
                f"metadata: {json.dumps(window.metadata, ensure_ascii=False)}",
            ]
        )
        lines = [
            body,
            "",
            "--- 动态状态 ---",
            f"window_id: {window.window_id}",
            f"链接: {hub.window_link(window)}",
            f"状态: {'closed' if window.closed else 'open'}",
            f"剩余存活时间: {remain} 秒",
            f"console 消息数: {len(window.console)}",
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # VFS 节点
    # ------------------------------------------------------------------

    def _register_nodes(self, window: NimbleWindow) -> None:
        self._unregister_nodes(window.window_id)
        node = VfsNode(
            name=window.window_id,
            is_directory=True,
            description=f"{window.title}（灵动窗口）",
        )
        node.add_child(
            VfsNode(
                name="summary",
                provider=lambda _node, wid=window.window_id: Text(
                    self._summary_text_for(wid)
                ),
                write_handler=lambda _node, content, wid=window.window_id: self._write_summary(
                    wid, content
                ),
                edit_handler=lambda _node, _old, _kwargs, wid=window.window_id: self._write_summary(
                    wid, Text(_kwargs.get("new", ""))
                ),
                description="窗口概览（可写）",
                should_be_included_in_search=False,
            )
        )
        node.add_child(
            VfsNode(
                name="console",
                provider=lambda _node, wid=window.window_id: Text(
                    get_hub().read_console(wid) or "(console 暂无消息)"
                ),
                write_handler=lambda _node, content, wid=window.window_id: self._write_console(
                    wid, content
                ),
                edit_handler=lambda _node, _old, kwargs, wid=window.window_id: self._write_console(
                    wid, Text(kwargs.get("new", ""))
                ),
                description="双向消息记录（可写）",
                should_be_included_in_search=False,
            )
        )
        node.add_child(
            VfsNode(
                name="code-readonly",
                content=Text(window.html),
                description="窗口 HTML 源码（只读）",
                writable=False,
                readonly=True,
                should_be_included_in_search=False,
            )
        )
        self._vfs.root.add_child(node)

    def _summary_text_for(self, window_id: str) -> str:
        window = get_hub().get(window_id)
        if window is None:
            return f"[nimble 窗口已关闭: {window_id}]"
        return self._summary_text(window)

    def _unregister_nodes(self, window_id: str) -> None:
        self._vfs.root.children.pop(window_id, None)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _prune_closed(self, hub: Any) -> None:
        """外部（无 frontend 的 REST 关闭 / hub 停止）已移除的窗口不占上限。"""
        for window_id in list(self._windows):
            if hub.get(window_id) is not None:
                continue
            self._windows.discard(window_id)
            task = self._expiry.pop(window_id, None)
            if task is not None:
                task.cancel()
            self._unregister_nodes(window_id)

    def _owned(self, window_id: str) -> NimbleWindow | None:
        window = get_hub().get(window_id)
        if window is None or window.closed:
            return None
        if self._owner is not None and window.owner != self._owner:
            return None
        return window

    def _recall(self, window: NimbleWindow) -> str:
        return (
            f"灵动窗口 {window.window_id}（{window.title}）收到前端消息。\n"
            f"先读 {MOUNT_PREFIX}/{window.window_id}/console 确认完整记录，"
            f"再用 write 写回同一路径。\n"
            f"用途: {window.recall_text}"
        )

    def _schedule_expiry(self, window: NimbleWindow) -> None:
        if self.ctx is None:
            return
        task = self._expiry.pop(window.window_id, None)
        if task is not None:
            task.cancel()
        remaining = max(1, int(window.expires_at - _now()))
        self._expiry[window.window_id] = self.ctx.spawn(
            self._expire(window.window_id, remaining),
            name=f"nimble-expire:{window.window_id}",
        )

    async def _expire(self, window_id: str, lifespan: int) -> None:
        try:
            await asyncio.sleep(lifespan)
        except asyncio.CancelledError:
            return
        window = self._owned(window_id)
        if window is None:
            return
        await get_hub().close_window(window_id, reason="expired")
        self._windows.discard(window_id)
        self._unregister_nodes(window_id)
        self._expiry.pop(window_id, None)
        if self.ctx is not None:
            self.ctx.emit(
                "nimble.closed",
                {
                    "window_id": window_id,
                    "reason": "expired",
                    "owner": list(self._owner or ()),
                },
            )
            self.ctx.push(
                f"灵动窗口 {window_id}（{window.title}）已到期关闭。",
                bucket="major",
                origin="nimble",
            )

    async def _resolve_html(self, spec: str) -> str:
        raw = str(spec or "").strip()
        if not raw.startswith("path:"):
            return self._validate_fragment(raw)
        ref = raw.split(":", 1)[1].strip()
        if not ref:
            raise ValueError("path: 后必须跟 URI 或文件路径")
        if ref.startswith("nimble://"):
            path = "/" + ref[len("nimble://") :].lstrip("/")
            text = await self._vfs.read_text(path)
            return self._validate_fragment(text)
        if ref.startswith("agent://"):
            ctx = self.ctx
            if ctx is None:
                raise ValueError("agent:// 只在 realm 启动后可用")
            path = "/" + ref[len("agent://") :].lstrip("/")
            text = await ctx.vfs.read_text(path)
            return self._validate_fragment(text)
        if ref.startswith("file://"):
            parsed = urlsplit(ref)
            path = Path(parsed.path)
            if os.name == "nt" and re.match(r"^/[A-Za-z]:", parsed.path):
                path = Path(parsed.path[1:])
        else:
            path = Path(ref)
            if not path.is_absolute():
                root = self.ctx.workspace_root if self.ctx is not None else None
                path = (Path(root) if root is not None else Path.cwd()) / path
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在: {ref}")
        return self._validate_fragment(path.read_text(encoding="utf-8"))

    @staticmethod
    def _validate_fragment(text: str) -> str:
        stripped = text.lstrip()
        lowered = stripped[:16].lower()
        if lowered.startswith("<!doctype") or lowered.startswith("<html"):
            raise ValueError(
                "html 只接受 body 片段，不要传完整文档（去掉 <!doctype>/<html>/<head>/<body>）"
            )
        return text


def _owner_key(agent_id: str, inbox: Any) -> tuple[str, str]:
    path = Path(inbox).expanduser().resolve() if inbox else None
    return (str(agent_id or ""), str(path) if path is not None else "")


def _now() -> float:
    import time

    return time.time()
