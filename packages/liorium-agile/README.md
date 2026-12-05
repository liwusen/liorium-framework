# liorium-agile

Agent 可编程模块能力包：单文件模块、每模块常驻子进程、协程 handler、完整
`agent.push()` 事件裁决与 `equeue` 队列撤回。

```python
from liorium.agile import AgileRealm
```

作者 API 兼容 FaustBot 的 `agile_base`（`from agile_base import AgileModule`）。
完整文档随包发布：[`src/liorium/agile/docs/AGILE.md`](src/liorium/agile/docs/AGILE.md)；
运行时路径 `agent://docs/agile/AGILE.md`。

最小装配：

```json
{"id": "core",  "source": "liorium.core_tool_realm:CoreToolRealm"},
{"id": "agile", "source": "liorium.agile:AgileRealm", "config": {}}
```

`AgileRealm.requires = ["core"]`：`execute` 里的 `agile` / `equeue` 代理由 core
realm 的 `execute` 能力注册表提供；没有 core 时不会有这两个代理（模块仍可运行）。
