"""``liorium.processor`` —— 把重计算放进受管子进程。

从 FaustBot 的 ``faust_backend.processors`` 迁移（作者授权 GPL→MIT，见仓库 ``NOTICE``）。
本包**不提供任何内置 Processor**：外面在 import 时显式 ``register_processor(cls)``。

```python
from liorium.processor import Processor, ProcessorContext, register_processor


class Echo(Processor):
    NAME = "ECHO"

    def start(self, ctx: ProcessorContext) -> None:
        ctx.log("echo 就绪")

    def invoke(self, ctx: ProcessorContext, data):
        return {"echo": data}


register_processor(Echo)
```
"""

from __future__ import annotations

from .base import (
    SETUP_MARKER_NAME,
    SETUPS_DIRNAME,
    Processor,
    ProcessorContext,
    read_setup_marker,
    resolve_data_dir,
    resolve_setup_dir,
    safe_setup_name,
    write_setup_marker,
)
from .errors import (
    ProcessorConfigMismatchError,
    ProcessorCrashedError,
    ProcessorError,
    ProcessorFrameError,
    ProcessorInvokeError,
    ProcessorLeaseError,
    ProcessorNotFoundError,
    ProcessorNotReadyError,
    ProcessorStartError,
    ProcessorTimeoutError,
)
from .registry import (
    RegisteredProcessor,
    get_processor,
    list_processors,
    processor,
    register_processor,
    registered_names,
    unregister,
    unregister_owner,
)

__all__ = [
    "SETUP_MARKER_NAME",
    "SETUPS_DIRNAME",
    "Processor",
    "ProcessorConfigMismatchError",
    "ProcessorContext",
    "ProcessorCrashedError",
    "ProcessorError",
    "ProcessorFrameError",
    "ProcessorInvokeError",
    "ProcessorLeaseError",
    "ProcessorNotFoundError",
    "ProcessorNotReadyError",
    "ProcessorStartError",
    "ProcessorTimeoutError",
    "RegisteredProcessor",
    "get_processor",
    "list_processors",
    "processor",
    "read_setup_marker",
    "register_processor",
    "registered_names",
    "resolve_data_dir",
    "resolve_setup_dir",
    "safe_setup_name",
    "unregister",
    "unregister_owner",
    "write_setup_marker",
    "ProcessorManager",
    "ProcessorHandle",
    "ProcessorLease",
    "PruneReport",
    "get_processor_manager",
    "invoke_processor",
    "processor_status",
]

_LAZY_MANAGER_NAMES = frozenset(
    {
        "ProcessorManager",
        "ProcessorHandle",
        "ProcessorLease",
        "PruneReport",
        "get_processor_manager",
        "invoke_processor",
        "processor_status",
    }
)


def __getattr__(name: str):
    """manager 惰性导出（worker 子进程 import 本包时不拉起 manager/psutil）。"""
    if name in _LAZY_MANAGER_NAMES:
        if name in ("invoke_processor", "processor_status"):
            from . import plugin_api

            return getattr(plugin_api, name)
        from . import manager

        return getattr(manager, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
