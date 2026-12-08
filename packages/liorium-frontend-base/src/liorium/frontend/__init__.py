"""Liorium Frontend 契约（``docs/design/frontend.md``）。

前端是**挂在一条会话上的附件**：不拥有 Agent、不改 spec；多个前端可同时加载，
也可以与宿主自己的 ``agent.stream()`` 并存。

```python
from liorium.frontend import FrontendBase, FrontendSpec, Inbound

class Echo(FrontendBase):
    id = "echo"
    async def on_start(self, handle):
        self.spawn(self._pump(handle))

    async def _pump(self, handle):
        async for msg in handle.outbound(realms=("chat",)):
            ...  # 发出去
```

配置条目（profile 的 ``frontends``）由 :func:`resolve_entries` 在加载期解析：
``source`` 可以是类，也可以是 ``def make(spec: FrontendSpec)`` 工厂。
"""

from __future__ import annotations

from .base import FrontendBase
from .catalog import (
    FrontendObservation,
    get_frontend,
    list_frontends,
    register_frontend,
    unregister_frontend,
    update_frontend,
)
from .entries import (
    FrontendBinding,
    FrontendEntry,
    FrontendEntryError,
    resolve_entries,
)
from .handle import ConversationHandle, iter_outbound
from .http import (
    ASGIApp,
    DynamicDispatcher,
    HttpMount,
    HttpMountRegistry,
    bind_loop,
    get_registry,
    reset_registry,
)
from .index import (
    IndexLink,
    list_index_links,
    register_index_link,
    reset_index_links,
    unregister_index_links,
)
from .protocol import Frontend
from .types import (
    Attachment,
    FrontendSpec,
    FrontendStatus,
    Inbound,
    Outbound,
)

__all__ = [
    "ASGIApp",
    "Attachment",
    "ConversationHandle",
    "DynamicDispatcher",
    "Frontend",
    "FrontendBase",
    "FrontendObservation",
    "FrontendBinding",
    "FrontendEntry",
    "FrontendEntryError",
    "FrontendSpec",
    "FrontendStatus",
    "HttpMount",
    "HttpMountRegistry",
    "IndexLink",
    "Inbound",
    "Outbound",
    "bind_loop",
    "get_frontend",
    "get_registry",
    "iter_outbound",
    "list_frontends",
    "list_index_links",
    "register_frontend",
    "register_index_link",
    "reset_index_links",
    "reset_registry",
    "resolve_entries",
    "unregister_frontend",
    "unregister_index_links",
    "update_frontend",
]
