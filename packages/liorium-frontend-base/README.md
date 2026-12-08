# liorium-frontend-base

Liorium 的 Frontend 契约：把外部通道的收发翻译成 `Inbound` / `Outbound`，**不拥有 Agent**。
权威设计：[`docs/design/frontend.md`](../../docs/design/frontend.md)。

```python
from liorium.frontend import FrontendBase

class MyFrontend(FrontendBase):
    id = "mine"
    Config = MyConfig            # 可选：pydantic 模型，加载期校验
    async def on_start(self, handle):
        self.add_index_link("My Page", "https://example/page?token=...")
        self.spawn(self._pump(handle))
    async def _pump(self, handle):
        async for event in handle.events():                 # 原始 14 类帧
            ...
        # 或者只要信封：async for msg in handle.outbound(kinds=("reply",))
```

## 包里有什么

| 模块 | 内容 |
|---|---|
| `liorium.frontend.types` | `Inbound` / `Outbound` / `Attachment` / `FrontendSpec` / `FrontendStatus` |
| `liorium.frontend.handle` | `ConversationHandle`（`events` / `outbound` / `deliver` / `send_to_realm` / `interrupt` / `status`）与桥 `iter_outbound` |
| `liorium.frontend.entries` | `FrontendEntry` schema、`resolve_entries()`、工厂解析规则（类或函数） |
| `liorium.frontend.base` | `FrontendBase`：受管后台任务 + `state` / `error` + `add_index_link()` |
| `liorium.frontend.index` | Gateway 主索引的进程内链接登记表（`IndexLink` / `register_index_link` / `list_index_links`） |
| `liorium.frontend.protocol` | `Frontend` 协议（鸭子类型即可） |

## 两条通道

- `handle.events()`：`agent.stream()` 直通（零转换、不回放、可多订阅）。
- `handle.outbound(...)`：带来源的信封 + 订阅期过滤；`realms=(...)` 只收指定 realm 的帧，
  `kinds=("reply",)` 只要人话，`streaming=True` 收增量，`max_chars` 切分长回复。

`source="realm"` 的帧原样透传（`realm` / `name` / `data` 一字不改）；`source="turn"` 的
帧由桥累积成 `reply` / `error` / `notice`。

## 组装

profile 里声明：

```jsonc
"frontends": [
  { "id": "wx", "source": "my_pkg:make_frontend", "config": { "account": "bot1" } }
]
```

`source` 可以是类，也可以是工厂 `def make(spec: FrontendSpec)`；工厂只在**启动期**调用，
共享资源（HTTP 客户端等）放在模块级缓存里，按会话返回新实例。森林装配与启停由
[`liorium-pool`](../liorium-pool) 负责。
