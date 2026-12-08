"""``liorium.pool`` —— Agent 池（森林）。

```python
from liorium.pool import AgentPool

pool = AgentPool.load("~/.liorium/pool.json")
report = await pool.start()        # 单条失败隔离
...
await pool.stop()
```

设计依据：``docs/design/pool.md``。池是唯一持有 Agent 与前端的地方；前端拿到的只有
``ConversationHandle``。没有自动淘汰（``max_sessions`` 只是硬保护）。
"""

from __future__ import annotations

from .errors import PoolConfigError, PoolError
from .pool import AgentPool
from .schema import PoolFile, PoolIndex, PoolLimits, PoolRoute
from .status import (
    ConversationStatus,
    FrontendStatus,
    PoolStatus,
    ReloadReport,
    StartReport,
)

__all__ = [
    "AgentPool",
    "ConversationStatus",
    "FrontendStatus",
    "PoolConfigError",
    "PoolError",
    "PoolFile",
    "PoolIndex",
    "PoolLimits",
    "PoolRoute",
    "PoolStatus",
    "ReloadReport",
    "StartReport",
]
