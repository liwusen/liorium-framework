"""``current_caller()``：tree 级 realm 感知调用者的 ContextVar 契约。"""

from __future__ import annotations

import asyncio

import pytest

from liorium.core.errors import RealmError
from liorium.realm_base import (
    Caller,
    bind_caller,
    current_caller,
    peek_caller,
    reset_caller,
    set_caller,
)
from liorium.vfs.fs import VirtualFileSystem


def make_caller(agent_id: str = "a") -> Caller:
    return Caller(agent_id=agent_id, vfs=VirtualFileSystem(owner_id=agent_id))


def test_without_binding_current_caller_raises() -> None:
    assert peek_caller() is None
    with pytest.raises(RealmError, match="没有调用者上下文"):
        current_caller()


def test_bind_caller_nests_and_restores() -> None:
    outer = make_caller("outer")
    with bind_caller(outer):
        assert current_caller() is outer
        inner = make_caller("inner")
        with bind_caller(inner):
            assert current_caller() is inner
        assert current_caller() is outer
    assert peek_caller() is None


def test_token_binding_pairs_with_reset() -> None:
    caller = make_caller()
    token = set_caller(caller)
    try:
        assert current_caller() is caller
    finally:
        reset_caller(token)
    assert peek_caller() is None


async def test_caller_is_inherited_by_child_tasks() -> None:
    """工具在 asyncio 子任务里跑：ContextVar 必须跟着过去（worker 靠这条）。"""

    async def read_id() -> str:
        return current_caller().agent_id

    with bind_caller(make_caller("child-agent")):
        seen = await asyncio.create_task(read_id())
    assert seen == "child-agent"
