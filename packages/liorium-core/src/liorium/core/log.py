"""极简结构化日志。

只依赖标准库；库内所有日志走 ``liorium.*`` 命名空间，宿主可自行配置 handler。
"""

from __future__ import annotations

import logging
import os
from typing import Any

LOGGER_PREFIX = "liorium"
_DEFAULT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
_OWNED = "_liorium_owned_handler"
"""标记 :func:`configure` 自己挂的 handler：重配时先摘掉旧的，避免重复行。"""


def configure(level: int | str | None = None) -> None:
    """初始化 ``liorium`` 根 logger（幂等，重复调用可改级别/格式）。

    级别优先级：显式参数 > ``LIORIUM_LOG_LEVEL`` 环境变量 > ``INFO``。

    语义是**接管**：每次调用都定下 ``liorium`` 的级别并设 ``propagate=False``，
    否则宿主进程里一次 ``logging.basicConfig(level=INFO)`` 就会把框架日志混进
    应用输出。handler：自己挂一个 stderr handler；宿主若已在 ``liorium`` 上挂了
    handler 则尊重宿主，不再重复添加。
    """
    root = logging.getLogger(LOGGER_PREFIX)
    if level is None:
        level = os.environ.get("LIORIUM_LOG_LEVEL", "INFO")
    root.setLevel(level)
    for handler in [h for h in root.handlers if getattr(h, _OWNED, False)]:
        root.removeHandler(handler)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_DEFAULT_FORMAT))
        setattr(handler, _OWNED, True)
        root.addHandler(handler)
    root.propagate = False


def get_logger(name: str | None = None) -> logging.Logger:
    """取 ``liorium.<name>`` logger；``name`` 省略时返回根 logger。"""
    if not name:
        return logging.getLogger(LOGGER_PREFIX)
    if name == LOGGER_PREFIX or name.startswith(LOGGER_PREFIX + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{LOGGER_PREFIX}.{name}")


def kv(**fields: Any) -> str:
    """把字段拼成 ``k=v`` 串，供日志行尾使用。"""
    return " ".join(f"{k}={v!r}" for k, v in fields.items())


__all__ = ["LOGGER_PREFIX", "configure", "get_logger", "kv"]
