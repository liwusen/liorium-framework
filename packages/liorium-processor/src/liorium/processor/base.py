# 从 FaustBot backend/faust_backend/processors 迁移；MIT（见仓库 NOTICE）。
"""Processor 基类与子进程内的运行时上下文。"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

from . import settings

#: marker 文件名（位于 ProcessorData 目录内）
SETUP_MARKER_NAME = "setup.json"
#: 指纹隔离子目录名（每个 setup 指纹一个目录）
SETUPS_DIRNAME = "setups"
#: 指纹里可安全落进路径的字符
_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_COMPONENT_MAX = 48


def resolve_data_dir(name: str, override: str | Path | None) -> Path:
    """解析 ProcessorData 目录。

    ``override`` 非空（类属性 ``DATA_DIR``）时按覆盖值使用——迁移已有数据的
    Processor 靠它把数据留在原处；否则默认 ``<data_root>/processors/<NAME>``。
    """
    if override:
        return Path(override).expanduser().resolve()
    return (settings.data_root() / "processors" / str(name)).resolve()


def safe_setup_name(fingerprint: str) -> str:
    """把 setup 指纹编码成单层安全目录名。

    指纹里可能有 ``:`` ``/`` ``..`` 等（``sha256`` 之外还保留一段可读前缀），
    直接当路径既非法也可能穿越目录，因此先清洗再拼摘要。
    """
    text = str(fingerprint)
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    slug = _SAFE_COMPONENT_RE.sub("-", text).strip("-._")[:_SAFE_COMPONENT_MAX]
    return f"{slug}-{digest}" if slug else digest


def resolve_setup_dir(name: str, override: str | Path | None, fingerprint: str) -> Path:
    """解析某个 setup 指纹专属的目录：``<ProcessorData>/setups/<safe fingerprint>``。"""
    return (resolve_data_dir(name, override) / SETUPS_DIRNAME / safe_setup_name(fingerprint)).resolve()


def read_setup_marker(data_dir: str | Path) -> dict[str, Any]:
    """读取 setup marker；缺失或损坏返回空 dict（调用方据此重跑 setup）。"""
    path = Path(data_dir) / SETUP_MARKER_NAME
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_setup_marker(data_dir: str | Path, fingerprint: str) -> None:
    """写入 setup marker（目录不存在时创建）。"""
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "fingerprint": str(fingerprint),
        "completed_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    with (directory / SETUP_MARKER_NAME).open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


class ProcessorContext:
    """Processor 钩子在子进程内拿到的上下文。

    ``log_sink`` 由 worker 注入（把日志变成 ``LogMsg`` 帧），因此钩子里调用
    ``ctx.log`` 不会经过子进程自己的 logging/文件 handler。
    """

    def __init__(
        self,
        name: str,
        data_dir: str | Path,
        config: dict[str, Any],
        log_sink: Callable[[str, str], None],
    ) -> None:
        self.name = str(name)
        self.data_dir = Path(data_dir)
        self.config = dict(config or {})
        self._log_sink = log_sink

    def log(self, message: Any, level: str = "INFO") -> None:
        """上报一条日志（任意可序列化对象，非 str 用 ``str()`` 化）。"""
        text = message if isinstance(message, str) else str(message)
        self._log_sink(str(level).upper(), text)

    def read_marker(self) -> dict[str, Any]:
        """读 setup marker。"""
        return read_setup_marker(self.data_dir)

    def write_marker(self, fingerprint: str) -> None:
        """写 setup marker。"""
        write_setup_marker(self.data_dir, fingerprint)


class Processor:
    """一类计算任务的类定义（名字唯一）。"""

    #: 全局唯一的 Processor 名（如 "SPEECH_TTS"）
    NAME: ClassVar[str] = ""
    #: ProcessorData 目录覆盖值；None = <data_root>/processors/<NAME>
    DATA_DIR: ClassVar[str | Path | None] = None
    #: 需要重跑 setup 时 bump
    SETUP_VERSION: ClassVar[str] = "1"
    SETUP_TIMEOUT: ClassVar[float] = 1800.0
    START_TIMEOUT: ClassVar[float] = 300.0
    STOP_TIMEOUT: ClassVar[float] = 15.0
    #: None = 不限时
    INVOKE_TIMEOUT: ClassVar[float | None] = None
    #: 父进程日志环形缓冲容量
    LOG_BUFFER: ClassVar[int] = 500
    #: 流式 item 的有界队列容量（父子两侧同值，用于施加背压）
    STREAM_QUEUE_SIZE: ClassVar[int] = 8
    #: 取消后等待 worker 协作退出的上限；超过则只 kill 该实例的 worker
    STREAM_CANCEL_TIMEOUT: ClassVar[float] = 5.0

    def setup(self, ctx: ProcessorContext) -> None:
        """一次性耗时初始化（例如下载模型）。默认无操作。"""

    def start(self, ctx: ProcessorContext) -> None:
        """每次进程启动的初始化（例如把模型加载进内存）。必须实现。"""
        raise NotImplementedError

    def invoke(self, ctx: ProcessorContext, data: Any) -> Any:
        """一次计算。必须实现。"""
        raise NotImplementedError

    def invoke_stream(
        self, ctx: ProcessorContext, data: Any, cancel: Any
    ) -> Iterator[Any]:
        """流式计算（同步生成器）。

        ``cancel`` 是 ``threading.Event``：长任务在帧/块/原生调用返回边界检查
        ``cancel.is_set()`` 并尽快返回。不实现流式的 Processor 保持只有 ``invoke``
        即可——流式请求会收到结构化错误，不会拖垮 worker。
        """
        raise NotImplementedError(f"{self.NAME} 未实现 invoke_stream")

    def stop(self, ctx: ProcessorContext) -> None:
        """释放资源。默认无操作。"""

    def setup_fingerprint(self, config: dict[str, Any]) -> str:
        """setup 是否可跳过的指纹。

        默认把**完整 config** 纳入指纹：未覆写的旧 Processor 因此能按配置隔离 setup
        缓存（更细，但行为兼容）。只纳入影响安装的字段时请覆写。
        """
        try:
            canonical = json.dumps(
                config,
                sort_keys=True,
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
            )
        except Exception:  # noqa: BLE001 - 指纹计算不能因为奇异 config 失败
            canonical = repr(sorted((str(key), repr(value)) for key, value in config.items()))
        digest = hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()[:16]
        return f"{self.SETUP_VERSION}:{digest}"

