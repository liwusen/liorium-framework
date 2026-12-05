"""Processor 运行期配置。

与 FaustBot 的 ``core.config`` 不同，这里**每次调用都重新读环境变量**：测试可以直接
``monkeypatch.setenv``，宿主改配置也不需要重启进程。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("liorium.processor.settings")

#: ``LIORIUM_HOME`` 缺省值
DEFAULT_HOME = "~/.liorium"
#: 后台闲置回收扫描间隔（秒）；0 = 关闭
DEFAULT_PRUNE_INTERVAL = 300.0
#: 无引用多久后回收（秒）
DEFAULT_IDLE_TIMEOUT = 600.0


def _as_float(raw: str | None, default: float) -> float:
    """环境变量转 float；空值/非法值退回默认（不抛错，避免拖垮调用链）。"""
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("忽略非法的数值配置 %r，使用默认值 %s", raw, default)
        return float(default)


def home() -> Path:
    """``LIORIUM_HOME``（默认 ``~/.liorium``）。"""
    raw = os.environ.get("LIORIUM_HOME") or DEFAULT_HOME
    return Path(raw).expanduser().resolve()


def data_root() -> Path:
    """ProcessorData 根：``LIORIUM_PROCESSOR_DATA`` 优先，否则 ``<LIORIUM_HOME>/data``。"""
    raw = os.environ.get("LIORIUM_PROCESSOR_DATA")
    if raw is not None and raw.strip():
        return Path(raw).expanduser().resolve()
    return (home() / "data").resolve()


def prune_interval() -> float:
    """后台闲置回收扫描间隔（秒，0 = 关闭）。"""
    return _as_float(os.environ.get("LIORIUM_PROCESSOR_PRUNE_INTERVAL"), DEFAULT_PRUNE_INTERVAL)


def idle_timeout() -> float:
    """无引用多久后回收（秒）。"""
    return _as_float(os.environ.get("LIORIUM_PROCESSOR_IDLE_TIMEOUT"), DEFAULT_IDLE_TIMEOUT)


def worker_cwd() -> Path:
    """worker 子进程的工作目录（``LIORIUM_PROCESSOR_WORKER_CWD``，默认当前目录）。"""
    raw = os.environ.get("LIORIUM_PROCESSOR_WORKER_CWD")
    if raw is not None and raw.strip():
        return Path(raw).expanduser().resolve()
    return Path.cwd()
