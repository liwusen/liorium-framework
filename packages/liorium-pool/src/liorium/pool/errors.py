"""池错误：配置错误在加载期失败，运行期错误带会话键。"""

from __future__ import annotations


class PoolError(RuntimeError):
    """池相关错误的基类。"""


class PoolConfigError(PoolError):
    """``pool.json`` / profile / 变量 / 目录冲突等加载期错误。"""


__all__ = ["PoolConfigError", "PoolError"]
