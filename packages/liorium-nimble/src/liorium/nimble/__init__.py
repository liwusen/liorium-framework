"""灵动窗口（Nimble Window）：HTTP 托管的交互页面 + realm。

一个功能 = 一个 frontend + 一个 realm：

- :class:`NimbleFrontend` 拥有进程级 HTTP / WebSocket hub 与 Cloudflare Quick Tunnel；
- :class:`NimbleRealm` 拥有窗口会话、``nimble://`` VFS、工具与唤醒策略；
- :class:`NimbleHub` 是两者共享的传输层（页面、token、出站序号、静态资源）。

文档的真相源在 ``liorium/nimble/docs/NIMBLE/``，运行时挂载为
``agent://docs/nimble/``；提示词只指向这份文档，不复制协议。
"""

from __future__ import annotations

__version__ = "1.0.0-rc.1"

from .config import NimbleFrontendConfig, NimbleRealmConfig
from .frontend import NimbleFrontend
from .hub import NimbleHub, get_hub, reset_hub
from .realm import NimbleRealm

__all__ = [
    "NimbleFrontend",
    "NimbleFrontendConfig",
    "NimbleHub",
    "NimbleRealm",
    "NimbleRealmConfig",
    "__version__",
    "get_hub",
    "reset_hub",
]
