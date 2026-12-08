"""Liorium Agent Monitor：单 Agent 的只读事件流 + 工具调用 + VFS 文件管理器。

- :class:`MonitorRealm`：挂在 Agent 上的 ``monitor`` realm，提供 harness / tools / vfs RPC；
- :class:`MonitorFrontend`：Gateway 内的 FastAPI 页面与 WebSocket 事件流。

```python
from liorium.monitor import MonitorFrontend, MonitorRealm
```
"""

from __future__ import annotations

from .frontend import MonitorConfig, MonitorFrontend
from .protocol import ACTIONS, MonitorRealmConfig
from .realm import MonitorRealm

__all__ = [
    "ACTIONS",
    "MonitorConfig",
    "MonitorFrontend",
    "MonitorRealm",
    "MonitorRealmConfig",
]
