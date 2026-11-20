"""``ConversationHandle``：前端唯一的入口（原始事件 + 可选信封 + 入站 + realm 直达）。

设计依据：``docs/design/frontend.md`` §5。两条通道并存、互不包装：

- ``events()``：``agent.stream()`` 直通，零转换（14 类帧全给）；
- ``outbound()``：带来源的信封 + 订阅期过滤，可选。

``deliver()`` 只做“上传附件 → ``push()`` 入队”，**不等回合结束**；回复由前端自己从
``outbound()`` / ``events()`` 消费。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from liorium.core.types import Event, Image
from liorium.core.uri import normalize_vfs_path, parse

from .types import Attachment, Inbound, Outbound

if TYPE_CHECKING:  # pragma: no cover - 只用于类型
    from liorium.agent import AgentStatus, LioriumAgent, UsageSnapshot

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_DISK_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_UPLOAD_ROOT = "/uploads"
_DISK_UPLOAD_ROOT = "uploads"

__all__ = ["ConversationHandle", "iter_outbound"]


class ConversationHandle:
    """一条会话的窄句柄。多个前端可各持一个，视图不是独占。"""

    __slots__ = ("_agent", "_frontend_id", "conversation")

    def __init__(
        self,
        agent: "LioriumAgent",
        conversation: str,
        *,
        frontend_id: str = "",
    ) -> None:
        if not conversation:
            raise ValueError("ConversationHandle.conversation 不能为空")
        self._agent = agent
        self.conversation = conversation
        self._frontend_id = frontend_id

    # -- 原始通道 -------------------------------------------------------

    def events(self, *, ids: Sequence[str] | None = None) -> AsyncIterator[Event]:
        """``agent.stream(ids=...)`` 直通：不回放、不阻塞、可多订阅。"""
        return self._agent.stream(ids=ids)

    # -- 便捷通道 -------------------------------------------------------

    def outbound(
        self,
        *,
        sources: Sequence[str] | None = None,
        kinds: Sequence[str] = ("reply", "error", "notice"),
        realms: Sequence[str] | None = None,
        streaming: bool = False,
        max_chars: int = 0,
        steps: bool = False,
    ) -> AsyncIterator[Outbound]:
        """带过滤的信封流；``realms`` 非 None 时自动允许 ``kind="realm"``。"""
        return iter_outbound(
            self,
            sources=sources,
            kinds=kinds,
            realms=realms,
            streaming=streaming,
            max_chars=max_chars,
            steps=steps,
        )

    # -- 入站 -----------------------------------------------------------

    async def deliver(self, inbound: Inbound, *, origin: str | None = None) -> str:
        """附件落地 → ``push()`` 入队；返回关联键 ``message_id``。

        图片写 Agent VFS 的 ``/uploads/<message_id>/<name>``（供 ``mm_bridge``
        还原成多模态块）；**非图片**（文件 / 音频 / 视频）直接写磁盘
        ``<inbox_dir>/uploads/<message_id>/<name>``，提示里给绝对路径。
        """
        text = inbound.text
        uris: list[str] = []
        for index, attachment in enumerate(inbound.attachments):
            data = attachment.read()
            if data is None:
                continue
            if _is_image(attachment):
                path = self._upload_path(inbound.message_id, attachment, index)
                await self._agent.vfs.write(path, _image_content(attachment, data))
                uris.append(path)
            else:
                path = self._disk_upload_path(inbound.message_id, attachment, index)
                await asyncio.to_thread(_write_disk, path, data)
                uris.append(str(path))
        if uris:
            hint = "\n".join(f"[附件] {uri}" for uri in uris)
            text = f"{text}\n\n{hint}".strip() if text else hint
        self._agent.push(
            text,
            id=inbound.message_id,
            origin=origin or self._default_origin(),
        )
        return inbound.message_id

    # -- realm / 控制 ---------------------------------------------------

    async def send_to_realm(
        self,
        realm_id: str,
        name: str,
        data: Mapping[str, Any] | None = None,
    ) -> Any:
        """宿主 → realm 直达（不进历史/事件流、不等回合）。"""
        return await self._agent.send_to_realm(
            realm_id,
            name,
            data,
            origin=self._default_origin(),
        )

    async def interrupt(self, *, reason: str = "user") -> bool:
        return await self._agent.interrupt(reason=reason)

    async def reset_dialog(self) -> None:
        """清空对话（保留 system prompt，不调模型）。"""
        await self._agent.reset_dialog()

    async def compact(self) -> bool:
        """手动压缩会话历史；返回是否真的写回摘要。"""
        return await self._agent.compact_now()

    @property
    def workspace(self) -> Path:
        """本 Agent 的工作区根（裸路径相对它解析）。"""
        return Path(self._agent.spec.effective_workspace_root)

    @property
    def inbox_dir(self) -> Path:
        """本 Agent 的 inbox 根（跨 conversation 唯一，用于把外部资源绑到 Agent）。"""
        return Path(self._agent.spec.inbox_dir).expanduser().resolve()

    def status(self) -> "AgentStatus":
        return self._agent.status()

    async def usage(self) -> "UsageSnapshot":
        """当前上下文 + 持久累计用量（供 ``/usage`` / ``/status``）。"""
        return await self._agent.usage()

    async def reset_usage(self) -> None:
        """清空本 Agent 的持久累计用量。"""
        await self._agent.reset_usage()

    async def read_text(self, path: str) -> str:
        """读 Agent VFS 的文本节点（接受 ``todo://todo.md`` 或 ``/todo/todo.md``）。"""
        return await self._agent.vfs.read_text(_vfs_path(path))

    async def list_vfs(self, path: str = "/") -> tuple[str, ...]:
        """列 VFS 目录的直接子节点名（穿透挂载点；接受 ``subagents://`` 之类）。"""
        nodes = await self._agent.vfs.list(_vfs_path(path))
        return tuple(node.name for node in nodes)

    def tool_names(self) -> tuple[str, ...]:
        """当前装配的工具名（稳定顺序：装配顺序）。"""
        names: list[str] = []
        for tool in self._agent.tools:
            name = str(getattr(tool, "name", "") or "")
            if name:
                names.append(name)
        return tuple(names)

    @property
    def model(self) -> str:
        """``provider::model`` 标签。"""
        return self._agent.spec.model

    # -- 内部 -----------------------------------------------------------

    def _default_origin(self) -> str:
        return f"frontend:{self._frontend_id}" if self._frontend_id else "frontend"

    @staticmethod
    def _safe_upload_parts(
        message_id: str, attachment: Attachment, index: int
    ) -> tuple[str, str]:
        safe_id = _SAFE.sub("_", message_id).strip("._") or f"msg{index}"
        raw_name = attachment.name or f"{attachment.kind}-{index}"
        safe_name = (
            _SAFE.sub("_", Path(raw_name).name).strip("._")
            or f"{attachment.kind}-{index}"
        )
        return safe_id, safe_name

    @classmethod
    def _upload_path(cls, message_id: str, attachment: Attachment, index: int) -> str:
        safe_id, safe_name = cls._safe_upload_parts(message_id, attachment, index)
        return f"{_UPLOAD_ROOT}/{safe_id}/{safe_name}"

    def _disk_upload_path(
        self, message_id: str, attachment: Attachment, index: int
    ) -> Path:
        safe_id, _ = self._safe_upload_parts(message_id, attachment, index)
        fallback = f"{attachment.kind}-{index}"
        name = _disk_name(attachment.name or fallback, fallback)
        inbox = Path(self._agent.spec.inbox_dir).expanduser().resolve()
        return inbox / _DISK_UPLOAD_ROOT / safe_id / name


def _is_image(attachment: Attachment) -> bool:
    mime = attachment.mime or ""
    return attachment.kind == "image" or mime.startswith("image/")


def _vfs_path(path: str) -> str:
    """``<scheme>://a/b`` → VFS 绝对路径；``agent://`` 特判到根。"""
    parsed = parse(path)
    if not parsed.is_vfs:
        return path
    if parsed.scheme == "agent":
        return normalize_vfs_path(parsed.path)
    return parsed.vfs_path()


def _disk_name(raw: str, fallback: str) -> str:
    """磁盘文件名：保留 Unicode，只替换路径分隔符与 Windows 非法字符。"""
    name = _DISK_BAD.sub("_", raw.replace("\\", "/").rsplit("/", 1)[-1])
    name = name.strip().rstrip(". ")
    if not name or name in (".", ".."):
        return fallback
    return name[:120]


def _write_disk(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _image_content(attachment: Attachment, data: bytes) -> Any:
    mime = attachment.mime or "image/png"
    return Image(data=data, mime=mime)


def _split(text: str, max_chars: int) -> list[str]:
    if not text:
        return []
    if max_chars <= 0 or len(text) <= max_chars:
        return [text]
    return [text[i : i + max_chars] for i in range(0, len(text), max_chars)]


async def iter_outbound(
    handle: ConversationHandle,
    *,
    sources: Sequence[str] | None = None,
    kinds: Sequence[str] = ("reply", "error", "notice"),
    realms: Sequence[str] | None = None,
    streaming: bool = False,
    max_chars: int = 0,
    steps: bool = False,
) -> AsyncIterator[Outbound]:
    """桥：把 ``realm`` 帧原样透传，把回合帧累积成 ``reply`` / ``error`` / ``notice``。"""
    allowed = set(kinds)
    realm_filter = None if realms is None else set(realms)
    if realm_filter is not None:
        allowed.add("realm")
    turn_on = sources is None or "turn" in sources
    realm_on = sources is None or "realm" in sources

    buffer: list[str] = []
    turn_id = ""
    realm_seq = 0
    conversation = handle.conversation

    async for event in handle.events():
        kind = event.type

        if kind == "start":
            turn_id = str(event.get("turn_id") or "")
            buffer.clear()
            continue

        if kind == "delta":
            if not turn_on:
                continue
            chunk = str(event.get("content") or "")
            if not chunk:
                continue
            buffer.append(chunk)
            if streaming and "delta" in allowed:
                yield Outbound(
                    conversation=conversation,
                    id=turn_id,
                    source="turn",
                    kind="delta",
                    text=chunk,
                )
            continue

        if kind == "realm":
            if not realm_on:
                continue
            realm = str(event.get("realm") or "")
            if realm_filter is not None and realm not in realm_filter:
                continue
            if "realm" not in allowed:
                continue
            data = dict(event.get("data") or {})
            raw_text = data.get("text")
            text = raw_text if isinstance(raw_text, str) else ""
            realm_seq += 1
            yield Outbound(
                conversation=conversation,
                id=f"realm:{realm}:{realm_seq}",
                source="realm",
                kind="realm",
                text=text,
                data=data,
                realm=realm,
                name=str(event.get("name") or ""),
            )
            continue

        if kind in ("tool_start", "tool_result", "compact_start", "compact_done"):
            if not (turn_on and steps and "progress" in allowed):
                continue
            yield Outbound(
                conversation=conversation,
                id=turn_id,
                source="turn",
                kind="progress",
                text=_progress_text(event),
            )
            continue

        if kind == "round_aborted":
            if turn_on and "notice" in allowed:
                reason = str(event.get("reason") or "preempted")
                yield Outbound(
                    conversation=conversation,
                    id=turn_id,
                    source="turn",
                    kind="notice",
                    text=f"本轮被打断（{reason}）",
                )
            continue

        if kind == "interrupted":
            if turn_on and "notice" in allowed:
                reason = str(event.get("reason") or "user")
                yield Outbound(
                    conversation=conversation,
                    id=turn_id,
                    source="turn",
                    kind="notice",
                    text=f"本轮被打断（{reason}）",
                )
            continue

        if kind == "error":
            if turn_on and "error" in allowed:
                yield Outbound(
                    conversation=conversation,
                    id=turn_id,
                    source="turn",
                    kind="error",
                    text=str(event.get("error") or "未知错误"),
                )
            continue

        if kind == "done":
            if not turn_on:
                continue
            text = "".join(buffer)
            buffer.clear()
            if streaming or "reply" not in allowed:
                continue
            for part in _split(text, max_chars):
                yield Outbound(
                    conversation=conversation,
                    id=turn_id,
                    source="turn",
                    kind="reply",
                    text=part,
                )
            continue

        # reasoning_delta / compact_delta / input：不进信封（需要就看 events()）。


def _progress_text(event: Event) -> str:
    if event.type == "compact_start":
        return "压缩上下文…"
    if event.type == "compact_done":
        return "压缩完成" if event.get("ok", True) else "压缩失败"
    name = str(event.get("tool_name") or "")
    if event.type == "tool_start":
        return f"{name} …"
    output = str(event.get("output") or "")
    if len(output) > 200:
        output = output[:200] + "…"
    return f"{name} → {output}" if output else f"{name} 完成"
