"""Monitor 的共享协议：RPC action 名、配置模型与 JSON 化小工具。

``ACTIONS`` 是 frontend 与 realm 共用的 allowlist：frontend 在 HTTP 层拒绝未知
action，realm 在消息层再拒绝一次（防止绕过 HTTP 的调用）。
"""

from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

ACTIONS: tuple[str, ...] = (
    "harness.info",
    "harness.status",
    "harness.usage",
    "harness.realms",
    "harness.realm",
    "harness.queues",
    "harness.prompts",
    "harness.frontends",
    "harness.frontend",
    "tools.list",
    "tools.invoke",
    "tools.job",
    "tools.jobs",
    "vfs.mounts",
    "vfs.list",
    "vfs.stat",
    "vfs.read",
    "vfs.write",
    "vfs.mkdir",
    "vfs.remove",
    "vfs.find",
    "stream.overview",
    "stream.detail",
    "stream.segment",
)
"""Monitor 支持的全部 RPC action（顺序即文档顺序）。"""

ACTION_SET = frozenset(ACTIONS)

FRONTEND_ACTIONS = frozenset({"harness.frontends", "harness.frontend"})
"""由 MonitorFrontend 直接处理、不经过 realm 的 action。"""

COOKIE_NAME = "liorium_monitor_token"
"""鉴权 cookie 名；同一 Gateway 上的实例靠 Path 收窄。"""


class MonitorRealmConfig(BaseModel):
    """realm 侧配置；由 profile loader 用 ``MonitorRealm.Config`` 校验。"""

    model_config = ConfigDict(extra="forbid")

    max_jobs: int = Field(default=200, ge=1)
    max_concurrent_jobs: int = Field(default=8, ge=1)
    job_result_max_chars: int = Field(default=2_000_000, ge=1)
    max_read_bytes: int = Field(default=8 * 1024 * 1024, ge=1)
    max_write_bytes: int = Field(default=8 * 1024 * 1024, ge=1)


def now_ms() -> int:
    return int(time.time() * 1000)


def jsonable(value: Any) -> Any:
    """把任意结果收敛成可 JSON 序列化的结构。

    与 ``AgentHarnessPort._jsonable`` 同构，但 monitor 不能 import agent 内部实现；
    这里多接受 dataclass / tuple / Mapping。
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {key: jsonable(item) for key, item in dataclasses.asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def json_size(value: Any) -> int:
    """JSON 文本长度；失败时退化为 ``str``。"""
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(value))


def error_info(exc: BaseException) -> dict[str, str]:
    return {"type": type(exc).__name__, "message": str(exc)}


__all__ = [
    "ACTIONS",
    "ACTION_SET",
    "COOKIE_NAME",
    "FRONTEND_ACTIONS",
    "MonitorRealmConfig",
    "error_info",
    "json_size",
    "jsonable",
    "now_ms",
]
