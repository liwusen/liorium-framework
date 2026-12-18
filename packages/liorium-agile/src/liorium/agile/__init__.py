"""``liorium.agile`` —— Agile 模块能力包（常驻子进程 + 协程 handler + 可编程 push）。

作者 API 与 faust 兼容：

```python
from agile_base import AgileModule, AgileContext, Continue, Mute, Escalate
```

新代码请用 ``from liorium.agile import ...``。旧导入路径 ``agile_base`` 在导入本包时
注册进 ``sys.modules``（worker 进程里同样有效），所以单文件模块不用改写。
"""

from __future__ import annotations

import sys
import types
from typing import Any

__version__ = "1.0.0-rc.1"

from .api import (
    AgileContext,
    AgileHookBase,
    AgileHookType,
    AgileModule,
    AgileStorage,
    build_invoker,
)
from .models import (
    BUCKETS,
    Continue,
    Decision,
    Escalate,
    EventView,
    HookKind,
    HookSpec,
    ModuleMeta,
    ModuleState,
    Mute,
    NodeView,
    PushEntry,
)
from .protocol import ProtocolError

_AGILE_BASE_EXPORTS = (
    "AgileContext",
    "AgileHookBase",
    "AgileHookType",
    "AgileModule",
    "AgileStorage",
    "Continue",
    "Decision",
    "Escalate",
    "EventView",
    "Mute",
    "NodeView",
    "PushEntry",
    "build_invoker",
)


def _install_agile_base() -> None:
    """把作者 API 注册成顶层模块 ``agile_base``（旧模块的导入路径）。"""
    existing = sys.modules.get("agile_base")
    if existing is not None and getattr(existing, "__liorium_agile_shim__", False):
        return
    shim = types.ModuleType("agile_base")
    shim.__doc__ = "Agile 模块作者 API 的兼容入口（liorium.agile 的别名）。"
    for name in _AGILE_BASE_EXPORTS:
        setattr(shim, name, globals()[name])
    setattr(shim, "__all__", list(_AGILE_BASE_EXPORTS))
    setattr(shim, "__liorium_agile_shim__", True)
    sys.modules["agile_base"] = shim


_install_agile_base()

__all__ = [
    "AGILE_REALM_ID",
    "DOCS_PREFIX",
    "DOC_URI",
    "AgileAdmin",
    "AgileContext",
    "AgileError",
    "AgileHookBase",
    "AgileHookType",
    "AgileModule",
    "AgilePushGateway",
    "AgileRealm",
    "AgileRuntime",
    "AgileStorage",
    "AgileTimeout",
    "AgileWorker",
    "AgileWorkerCrashed",
    "BUCKETS",
    "Continue",
    "Decision",
    "Escalate",
    "EventView",
    "HookKind",
    "HookSpec",
    "ModuleMeta",
    "ModuleState",
    "Mute",
    "NodeView",
    "ProtocolError",
    "PushEntry",
    "build_invoker",
    "format_digest",
    "validate_module_name",
    "__version__",
]


_LAZY_EXPORTS = {
    "AgilePushGateway": "push",
    "AGILE_REALM_ID": "realm",
    "DOCS_PREFIX": "realm",
    "DOC_URI": "realm",
    "AgileAdmin": "realm",
    "AgileRealm": "realm",
    "format_digest": "realm",
    "AgileError": "runtime",
    "AgileRuntime": "runtime",
    "AgileTimeout": "runtime",
    "AgileWorker": "runtime",
    "AgileWorkerCrashed": "runtime",
    "validate_module_name": "runtime",
}
"""realm / runtime / push 的惰性导出表。"""


def __getattr__(name: str) -> Any:
    """惰性导出 realm / runtime / push。

    worker 用 ``python -m liorium.agile.worker`` 启动时会先执行本包；不能让本包
    eager import ``.push`` / ``.realm``——它们会拉起 ``liorium.agent`` 与 langchain，
    让每个 worker 多花约 1.3s、50MB+ 常驻内存。
    """
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f"{__name__}.{module_name}"), name)
    globals()[name] = value
    return value
