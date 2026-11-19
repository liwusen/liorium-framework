"""``frontends`` 条目的 schema 与解析（类或工厂，两种都支持）。

解析规则与 realm 完全一致（``liorium.profile.loader``）：

- ``source`` 必须是可调用对象；``pkg.mod:Class`` / ``pkg.mod:factory`` / ``./file.py:Class``；
- 可选的 ``Config``（pydantic）在**加载期**校验并补默认值；没有就原样透传 dict；
- 可选的 ``id`` 必须与条目一致；可选的 ``requires`` 指向同 profile 里的其它 frontend；
- 工厂**只在启动期调用**（``AgentPool.start()``），加载期只做导入与配置校验。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .types import FrontendSpec

__all__ = [
    "FrontendBinding",
    "FrontendEntry",
    "FrontendEntryError",
    "resolve_entries",
]


class FrontendEntryError(ValueError):
    """条目解析失败；``liorium.profile`` 会把它包成 ``ProfileSourceError``。"""


class FrontendEntry(BaseModel):
    """一条 frontend 声明：``id`` + ``source`` + ``config``。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FrontendBinding:
    """解析后的条目：``factory`` 只在启动期调用。"""

    id: str
    factory: Callable[[FrontendSpec], Any]
    config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not callable(self.factory):
            raise TypeError(f"frontend {self.id!r} 的 factory 不可调用")
        object.__setattr__(self, "config", dict(self.config))

    def make(self, conversation: str) -> Any:
        """按会话键创建一个前端实例（工厂必须返回新对象）。"""
        return self.factory(
            FrontendSpec(id=self.id, conversation=conversation, config=dict(self.config))
        )


def resolve_entries(
    entries: Sequence[FrontendEntry],
    *,
    source: str,
    resolve_source: Callable[[str, str], Any],
    validate_config: Callable[[Any, Mapping[str, Any], str], dict[str, Any]],
) -> tuple[list[FrontendEntry], dict[str, FrontendBinding]]:
    """解析全部条目；返回（补全 config 的条目, ``id -> binding``）。

    ``resolve_source(source, location)`` 与 ``validate_config(target, raw, location)``
    由 ``liorium.profile.loader`` 提供 —— 复用它的导入/校验逻辑，两套配置不漂。
    """
    ids = {entry.id for entry in entries}
    resolved: list[FrontendEntry] = []
    bindings: dict[str, FrontendBinding] = {}

    for index, entry in enumerate(entries):
        location = f"{source}: frontends[{index}]"
        if entry.id in bindings:
            raise FrontendEntryError(f"{location}.id 重复: {entry.id!r}")
        target = resolve_source(entry.source, location)
        declared_id = str(getattr(target, "id", "") or "")
        if declared_id and declared_id != entry.id:
            raise FrontendEntryError(
                f"{location}.id: 与工厂声明的 id 不一致"
                f"（声明 {declared_id!r}，条目写 {entry.id!r}）"
            )
        declared_requires = tuple(str(item) for item in (getattr(target, "requires", ()) or ()))
        missing = [name for name in declared_requires if name not in ids]
        if missing:
            raise FrontendEntryError(
                f"{location}: requires 指向 profile 里不存在的 frontend: {', '.join(missing)}"
            )

        config = validate_config(target, entry.config, location)
        resolved.append(entry.model_copy(update={"config": config}))
        bindings[entry.id] = FrontendBinding(id=entry.id, factory=target, config=config)

    return resolved, bindings
