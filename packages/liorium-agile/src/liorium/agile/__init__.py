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

__version__ = "0.3.1"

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
from .push import AgilePushGateway
from .realm import (
    AGILE_REALM_ID,
    DOCS_PREFIX,
    DOC_URI,
    AgileAdmin,
    AgileRealm,
    format_digest,
)
from .runtime import (
    AgileError,
    AgileRuntime,
    AgileTimeout,
    AgileWorker,
    AgileWorkerCrashed,
    validate_module_name,
)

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


def __getattr__(name: str) -> Any:  # pragma: no cover - 兼容旧属性访问
    raise AttributeError(f"module 'liorium.agile' has no attribute {name!r}")
