"""Agile 的数据模型：hook 描述、模块快照、NodeView、push 决策。

host 与 worker 两侧共用这些**纯数据**类型（不 import VFS / Agent），序列化边界上的
一切都能通过 pickle 走控制通道。
"""

from __future__ import annotations

import base64
import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from liorium.core.types import Binary, Event, Image, Text

PROTOCOL_VERSION = 1
"""host ↔ worker 控制协议版本；不一致直接拒绝握手。"""


class HookKind(str, Enum):
    """一个 hook 在 worker 里的执行方式。"""

    CONTENT = "content"
    WRITE = "write"
    EDIT = "edit"
    INTERVAL = "interval"
    LIFECYCLE = "lifecycle"
    PUSH = "push"
    EVENT = "event"


class ModuleState(str, Enum):
    STARTING = "starting"
    LOADED = "loaded"
    ERROR = "error"
    STOPPED = "stopped"


class CachePolicy(str, Enum):
    """四种内容缓存策略（faust 兼容：``cache@N`` / ``wait@N`` / ``error@N`` / ``nocache``）。"""

    CACHE = "cache"
    WAIT = "wait"
    ERROR = "error"
    NONE = "none"

    @classmethod
    def parse(cls, raw: Any) -> tuple["CachePolicy", float]:
        """``cache@10`` → ``(CACHE, 10.0)``；非法值退回 ``cache@10``（faust 行为）。"""
        text = str(raw or "cache@10").strip().lower()
        if text == "nocache":
            return cls.NONE, 0.0
        head, _, tail = text.partition("@")
        try:
            seconds = float(tail)
        except (TypeError, ValueError):
            seconds = 10.0
        if head == "wait":
            return cls.WAIT, seconds
        if head == "error":
            return cls.ERROR, seconds
        if head == "cache":
            return cls.CACHE, seconds
        return cls.CACHE, 10.0


@dataclass(frozen=True)
class HookSpec:
    """worker 报告给 host 的一个 hook（host 据此建 VFS 节点 / 启动 interval）。"""

    key: str
    """worker 里的 handler 标识（调用时原样回传）。"""
    kind: HookKind
    path: str = ""
    """VFS 路径（content/write/edit）或空。"""
    name: str = ""
    """展示名（函数名 / 路径）。"""
    description: str = ""
    cache_strategy: str = "cache@10"
    interval: float = 0.0
    lifecycle: str = ""
    """``onload`` / ``onunload`` / 空（非生命周期 hook）。"""
    signature: str = ""


@dataclass(frozen=True)
class EventView:
    """``@module.onEvent()`` handler 看到的**只读事件快照**。

    ``payload`` 是发布时刻的深拷贝（跨进程还会再 pickle 一次），handler 无论怎么改
    都碰不到 Agent 的事件流。没有 decision / 返回值语义：handler 的返回值被忽略。
    """

    type: str
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_event(cls, event: Event) -> "EventView":
        return cls(type=event.type, payload=copy.deepcopy(dict(event.payload)))

    @property
    def turn_id(self) -> str | None:
        value = self.payload.get("turn_id")
        return str(value) if value is not None else None

    def get(self, key: str, default: Any = None) -> Any:
        return self.payload.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type}
        out.update(self.payload)
        return out


@dataclass(frozen=True)
class ModuleMeta:
    """worker ``ready`` 帧里的模块元数据。"""

    name: str
    description: str = ""
    version: str = "1.0.0"


@dataclass
class NodeView:
    """交给 write/edit handler 的**只读、可序列化**节点视图。

    与宿主 ``VfsNode`` 的区别：只有值字段，没有 ``provider`` / handler / ``mount``，
    所以模块没法改宿主 VFS 的私有对象（那是明确不兼容项）。
    """

    path: str
    name: str
    description: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    readonly: bool = False
    writable: bool = True
    is_directory: bool = False
    cache_strategy: str = ""

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<NodeView {self.path!r}>"


# ---------------------------------------------------------------------------
# push 决策（作者 API）
# ---------------------------------------------------------------------------

BUCKETS: tuple[str, ...] = ("environment", "batched", "major", "immediate")
"""从弱到强；Escalate 只能沿这个方向走。"""

_BUCKET_RANK = {name: index for index, name in enumerate(BUCKETS)}


@dataclass(frozen=True)
class PushEntry:
    """``@module.onPush()`` handler 看到的入站条目（只读快照）。"""

    id: str
    text: str
    bucket: str = "major"
    flags: int = 0
    origin: str = "user"
    timeout: float | None = None
    context: tuple[dict[str, Any], ...] = ()
    images: tuple[str, ...] = ()
    """图片引用（``stream://...`` / ``artifact://...``）；不是字节，只读快照用。"""
    videos: tuple[str, ...] = ()
    """视频引用；不是字节，只读快照用。"""
    audios: tuple[str, ...] = ()
    """音频引用；不是字节，只读快照用。"""

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "PushEntry":
        context = payload.get("context") or ()
        return cls(
            id=str(payload.get("id") or ""),
            text=str(payload.get("text") or ""),
            bucket=str(payload.get("bucket") or "major"),
            flags=int(payload.get("flags") or 0),
            origin=str(payload.get("origin") or "user"),
            timeout=(
                None if payload.get("timeout") is None else float(payload["timeout"])
            ),
            context=tuple(dict(item) for item in context),
            images=tuple(str(image) for image in (payload.get("images") or ())),
            videos=tuple(str(video) for video in (payload.get("videos") or ())),
            audios=tuple(str(audio) for audio in (payload.get("audios") or ())),
        )

    def as_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "bucket": self.bucket,
            "flags": self.flags,
            "origin": self.origin,
            "timeout": self.timeout,
            "context": [dict(item) for item in self.context],
            "images": list(self.images),
            "videos": list(self.videos),
            "audios": list(self.audios),
        }


class Decision:
    """push 决策基类（作者从 ``agile_base`` 导入三个具体类型）。"""


@dataclass(frozen=True)
class Continue(Decision):
    """原样投递：id / text / bucket / flags / origin / timeout / context 全部不变。"""


@dataclass(frozen=True)
class Mute(Decision):
    """不立即交给当前 LLM：原文写 VFS，进入分组摘要。"""

    reason: str = ""
    group: str = "muted"

    def __post_init__(self) -> None:
        if not str(self.group or "").strip():
            object.__setattr__(self, "group", "muted")


@dataclass(frozen=True)
class Escalate(Decision):
    """只提高 bucket（不降级）；默认上限由宿主配置决定。"""

    bucket: str = "major"
    reason: str = ""

    def __post_init__(self) -> None:
        value = str(self.bucket or "").strip().lower()
        if value not in BUCKETS:
            raise ValueError(
                f"Escalate.bucket 必须是 {' / '.join(BUCKETS)} 之一，收到 {self.bucket!r}"
            )
        object.__setattr__(self, "bucket", value)


def bucket_rank(name: str) -> int:
    try:
        return _BUCKET_RANK[str(name)]
    except KeyError as exc:
        raise ValueError(f"未知 bucket: {name!r}") from exc


def stronger_bucket(current: str, target: str, *, ceiling: str) -> str:
    """Escalate 的实际生效 bucket：取两者较强者，再夹到宿主上限。"""
    want = max(bucket_rank(current), bucket_rank(target))
    cap = bucket_rank(ceiling)
    return BUCKETS[min(want, cap)]


def decision_to_payload(decision: Decision) -> dict[str, Any]:
    """决策 → 跨进程可传输的 dict（worker → host）。"""
    if isinstance(decision, Continue):
        return {"kind": "continue"}
    if isinstance(decision, Mute):
        return {"kind": "mute", "reason": decision.reason, "group": decision.group}
    if isinstance(decision, Escalate):
        return {"kind": "escalate", "bucket": decision.bucket, "reason": decision.reason}
    raise TypeError(f"未知 push 决策: {type(decision).__name__}")


def decision_from_payload(payload: dict[str, Any]) -> Decision:
    """dict → 决策（host 侧解析；未知形状按 Continue 处理并留给调用方记审计）。"""
    kind = str((payload or {}).get("kind") or "").strip().lower()
    if kind == "mute":
        return Mute(
            reason=str(payload.get("reason") or ""),
            group=str(payload.get("group") or "muted"),
        )
    if kind == "escalate":
        return Escalate(
            bucket=str(payload.get("bucket") or "major"),
            reason=str(payload.get("reason") or ""),
        )
    return Continue()


__all__ = [
    "BUCKETS",
    "CachePolicy",
    "Continue",
    "Decision",
    "Escalate",
    "HookKind",
    "HookSpec",
    "ModuleMeta",
    "ModuleState",
    "Mute",
    "NodeView",
    "PROTOCOL_VERSION",
    "PushEntry",
    "bucket_rank",
    "decision_from_payload",
    "decision_to_payload",
    "stronger_bucket",
]


# ---------------------------------------------------------------------------
# 内容编解码（worker ↔ host 的控制通道只传可 pickle / JSON 化的形状）
# ---------------------------------------------------------------------------


def encode_content(value: Any) -> dict[str, Any]:
    """宿主内容 → 跨进程形状（``Text`` / ``Image`` / ``Binary``）。"""
    if isinstance(value, Text):
        return {"kind": "text", "text": value.text}
    if isinstance(value, Image):
        return {
            "kind": "image",
            "mime": getattr(value, "mime", "image/png"),
            "data": bytes(getattr(value, "data", b"")),
        }
    if isinstance(value, Binary):
        return {
            "kind": "binary",
            "mime": getattr(value, "mime", "application/octet-stream"),
            "data": bytes(getattr(value, "data", b"")),
        }
    return {"kind": "text", "text": str(value)}


def decode_content(payload: Mapping[str, Any] | None) -> Any:
    """跨进程内容形状 → ``Text`` / ``Image`` / ``Binary``。"""
    data = dict(payload or {})
    kind = str(data.get("kind") or "text")
    if kind == "image":
        raw = data.get("data") or b""
        if isinstance(raw, str):
            raw = base64.b64decode(raw)
        return Image(data=bytes(raw), mime=str(data.get("mime") or "image/png"))
    if kind == "binary":
        raw = data.get("data") or b""
        if isinstance(raw, str):
            raw = base64.b64decode(raw)
        return Binary(
            data=bytes(raw), mime=str(data.get("mime") or "application/octet-stream")
        )
    return Text(str(data.get("text") or ""))
