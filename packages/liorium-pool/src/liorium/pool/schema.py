"""``pool.json`` 的 Pydantic schema（严格，未知键直接失败）。

一个文件描述一片森林：``routes``（会话 → 人格 profile + 变量）与 ``limits``。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PoolRoute(BaseModel):
    """一条路由：会话键是不透明字符串（微信 = ``from_user_id``）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    vars: dict[str, str] = Field(default_factory=dict)


class PoolIndex(BaseModel):
    """Gateway 主索引：空密码表示关闭索引。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    password: str = ""


class PoolLimits(BaseModel):
    """池级阈值；没有自动淘汰（``idle_ttl`` 刻意不存在）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_sessions: int = Field(default=8, ge=1)
    start_timeout: float = Field(default=30.0, gt=0)


class PoolFile(BaseModel):
    """``pool.json`` 顶层。"""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    routes: list[PoolRoute] = Field(default_factory=list)
    index: PoolIndex = Field(default_factory=PoolIndex)
    limits: PoolLimits = Field(default_factory=PoolLimits)


def merge_vars(route: PoolRoute) -> dict[str, Any]:
    """路由变量 + 自动注入的 ``conversation``；用户不许覆盖 ``conversation``。"""
    if "conversation" in route.vars:
        raise ValueError(
            f"路由 {route.conversation!r} 的 vars 里不许出现 conversation（由池自动注入）"
        )
    return {**route.vars, "conversation": route.conversation}


__all__ = ["PoolFile", "PoolIndex", "PoolLimits", "PoolRoute", "merge_vars"]
