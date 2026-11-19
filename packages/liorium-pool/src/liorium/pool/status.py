"""池的汇报类型（全部可序列化，不含运行时对象）。"""

from __future__ import annotations

from dataclasses import dataclass, field

from liorium.agent import RealmStatus
from liorium.frontend import FrontendStatus

__all__ = [
    "ConversationStatus",
    "FrontendStatus",
    "PoolStatus",
    "ReloadReport",
    "StartReport",
]


@dataclass(frozen=True, slots=True)
class ConversationStatus:
    conversation: str
    agent_id: str
    running: bool
    frontends: tuple[FrontendStatus, ...] = ()
    realms: tuple[RealmStatus, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PoolStatus:
    conversations: tuple[ConversationStatus, ...] = ()


@dataclass(frozen=True, slots=True)
class StartReport:
    started: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class ReloadReport:
    applied: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = field(default_factory=tuple)
