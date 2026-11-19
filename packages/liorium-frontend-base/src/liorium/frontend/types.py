"""Frontend 的消息模型：``Inbound`` / ``Outbound`` / ``Attachment`` / ``FrontendSpec``。

设计依据：``docs/design/frontend.md`` §5。这里只有**可序列化的纯数据**：
前端拿不到 Agent 内部对象，宿主也拿不到前端的私有状态。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

AttachmentKind = Literal["image", "file", "audio", "video"]
OutboundSource = Literal["turn", "realm"]
OutboundKind = Literal["reply", "delta", "progress", "notice", "error", "realm"]

_ATTACHMENT_KINDS = ("image", "file", "audio", "video")
_OUTBOUND_KINDS = ("reply", "delta", "progress", "notice", "error", "realm")


@dataclass(frozen=True, slots=True)
class Attachment:
    """一条附件：内联字节或本地路径（二选一；两边都空表示只有元数据）。"""

    kind: AttachmentKind
    name: str | None = None
    mime: str | None = None
    data: bytes | None = None
    path: Path | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in _ATTACHMENT_KINDS:
            raise ValueError(f"Attachment.kind 必须是 {_ATTACHMENT_KINDS}，收到 {self.kind!r}")
        if self.data is not None and not isinstance(self.data, (bytes, bytearray, memoryview)):
            raise TypeError("Attachment.data 必须是 bytes")
        if self.data is not None:
            object.__setattr__(self, "data", bytes(self.data))
        if self.path is not None:
            object.__setattr__(self, "path", Path(self.path))
        object.__setattr__(self, "meta", dict(self.meta))

    def read(self) -> bytes | None:
        """取字节：内联优先，其次读路径；都没有返回 ``None``。"""
        if self.data is not None:
            return self.data
        if self.path is not None:
            return self.path.read_bytes()
        return None


@dataclass(frozen=True, slots=True)
class Inbound:
    """前端 → 框架的一条入站消息。

    ``message_id`` 是事件流的关联键（``push(id=...)``）：同一个 id 再来一次是
    Inbox 的“同 id 原位替换”。通道级去重（游标 / message_id 集合）仍由前端负责。
    """

    conversation: str
    message_id: str
    sender: str
    text: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)
    attachments: tuple[Attachment, ...] = ()
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.conversation:
            raise ValueError("Inbound.conversation 不能为空")
        if not self.message_id:
            raise ValueError("Inbound.message_id 不能为空")
        if not isinstance(self.text, str):
            raise TypeError("Inbound.text 必须是 str")
        object.__setattr__(self, "data", dict(self.data))
        object.__setattr__(self, "attachments", tuple(self.attachments))
        object.__setattr__(self, "meta", dict(self.meta))


@dataclass(frozen=True, slots=True)
class Outbound:
    """框架 → 前端的一条出站消息（带来源的信封）。

    ``source="realm"`` 的帧原样透传：``realm`` / ``name`` / ``data`` 一字不改；
    ``source="turn"`` 的帧由桥累积/分片而来（见 :mod:`liorium.frontend.handle`）。
    """

    conversation: str
    id: str
    source: OutboundSource
    kind: OutboundKind
    text: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)
    realm: str | None = None
    name: str | None = None
    attachments: tuple[Attachment, ...] = ()

    def __post_init__(self) -> None:
        if self.source not in ("turn", "realm"):
            raise ValueError(f"Outbound.source 必须是 turn/realm，收到 {self.source!r}")
        if self.kind not in _OUTBOUND_KINDS:
            raise ValueError(f"Outbound.kind 必须是 {_OUTBOUND_KINDS}，收到 {self.kind!r}")
        if self.source == "realm" and not self.realm:
            raise ValueError("source=realm 的 Outbound 必须带 realm")
        object.__setattr__(self, "data", dict(self.data))
        object.__setattr__(self, "attachments", tuple(self.attachments))


@dataclass(frozen=True, slots=True)
class FrontendSpec:
    """工厂收到的运行期声明：条目 id + 池注入的会话键 + 已校验的配置。"""

    id: str
    conversation: str
    config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("FrontendSpec.id 不能为空")
        if not self.conversation:
            raise ValueError("FrontendSpec.conversation 不能为空")
        object.__setattr__(self, "config", dict(self.config))


@dataclass(frozen=True, slots=True)
class FrontendStatus:
    """池汇报用：一个前端实例的静态事实。"""

    id: str
    state: str
    error: str | None = None


__all__ = [
    "Attachment",
    "AttachmentKind",
    "FrontendSpec",
    "FrontendStatus",
    "Inbound",
    "Outbound",
    "OutboundKind",
    "OutboundSource",
]
