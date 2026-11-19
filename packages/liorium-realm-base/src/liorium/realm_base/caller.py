"""``current_caller()`` —— tree 级 realm 感知"现在是谁在调用"。

``instance_scope="tree"`` 的 realm 整棵树只有一份实例，``RealmContext`` 绑的是**根**
Agent（状态 / 挂载 / 辅助模型都是根的）。但它的工具会被父、子不同 Agent 的回合调用；
"读谁的 VFS、写进谁的 inbox"必须跟着**调用者**走。

框架在两个地方绑定：

- ``TurnWorker``：开回合时绑定整个回合（工具在 asyncio 子任务里继承 ContextVar）；
- ``RealmManager.send()``：处理宿主消息时绑定发消息的那个 Agent。

约定：

- tree 级 realm 的工具**不许**用 ``ctx.vfs``（启动期会拿到守卫代理并直接报错），
  要读调用者的树就用 ``current_caller().vfs``；
- agent 级 realm 的 ``ctx`` 本来就是自己的，用 ``ctx.vfs`` 更直接；
- 不在任何回合 / 宿主消息里调用 tree 工具 ⇒ :func:`current_caller` 抛
  ``RealmError``，**绝不静默回落到根 Agent**。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from liorium.core.errors import RealmError

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from liorium.vfs.fs import VirtualFileSystem

    from .base import TurnInfo


@dataclass(frozen=True)
class Caller:
    """正在调用某个 realm 的 Agent（一次回合 / 一条宿主消息）。"""

    agent_id: str
    vfs: "VirtualFileSystem"
    inbox_dir: Path | None = None
    workspace_root: Path | None = None
    artifacts: Any = None
    turn: Callable[[], "TurnInfo | None"] | None = None

    def turn_info(self) -> "TurnInfo | None":
        return self.turn() if self.turn is not None else None


_CALLER: ContextVar[Caller | None] = ContextVar("liorium_caller", default=None)


def set_caller(caller: Caller) -> "Token[Caller | None]":
    """低层绑定（返回 token，必须由 ``reset_caller`` 配平）。

    回合级绑定用它，避免为了一个 ``with`` 把整段代码缩进一层。
    """
    return _CALLER.set(caller)


def reset_caller(token: "Token[Caller | None]") -> None:
    _CALLER.reset(token)


def current_caller() -> Caller:
    """当前调用者；没有就抛 ``RealmError``（不回落根 Agent）。"""
    caller = _CALLER.get()
    if caller is None:
        raise RealmError(
            "当前没有调用者上下文：tree 级 realm 的工具只能在 Agent 回合"
            "（TurnWorker）或 send_to_realm 里使用；直接调用请自行传入调用者的 VFS"
        )
    return caller


def peek_caller() -> Caller | None:
    """可选版本：不在回合里返回 ``None``（需要兼容分支时用）。"""
    return _CALLER.get()


@contextmanager
def bind_caller(caller: Caller) -> Iterator[Caller]:
    """在 ``with`` 块内绑定调用者；退出时恢复（可嵌套）。"""
    token = _CALLER.set(caller)
    try:
        yield caller
    finally:
        _CALLER.reset(token)


__all__ = [
    "Caller",
    "bind_caller",
    "current_caller",
    "peek_caller",
    "reset_caller",
    "set_caller",
]
