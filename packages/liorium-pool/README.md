# liorium-pool

Agent 池（森林）：`pool.json` 里的每条路由 = 一条会话 = 一个 Agent + N 个前端。
权威设计：[`docs/design/pool.md`](../../docs/design/pool.md)。

```python
from liorium.pool import AgentPool

pool = AgentPool.load("~/.liorium/pool.json")   # 加载期校验（不启动、不联网）
report = await pool.start()                    # 单条失败隔离
print(pool.status())
await pool.stop()                              # 反序：前端 → Agent → 模型池
```

## `pool.json`

```jsonc
{
  "version": 1,
  "routes": [
    { "conversation": "wxid_alice", "profile": "personas/alice.json",
      "vars": { "inbox": "agents/alice" } },
    { "conversation": "wxid_bob", "profile": "personas/alice.json",
      "vars": { "inbox": "agents/alice-b" } }
  ],
  "limits": { "max_sessions": 8, "start_timeout": 30 },
  "index": { "password": "change-me" }
}
```

`index.password` 是 Gateway 根页面（主索引）的主密码；空字符串表示关闭主索引。
加载期会做：profile 加载（含 `frontends` 导入与 `Config` 校验）、变量展开
（`conversation` 自动注入且不许在 `vars` 里覆盖）、`inbox_dir` 两两不同校验、
`max_sessions` 上限。**不会**调用前端工厂、不会连网。

## API

| 方法 | 说明 |
|---|---|
| `AgentPool.load(path, env=None)` | 读文件 + 全部加载期校验 |
| `await start() -> StartReport` | 逐 route 启动；某条失败不影响其余 |
| `await stop()` | 反序关闭全部会话 |
| `await add(route)` | 运行期新增（同一条启动路径） |
| `await remove(conversation)` | 停止并移除 |
| `await reload() -> ReloadReport` | 重读文件：新增/删除/变更差量 |
| `status() -> PoolStatus` | 每会话 Agent 状态 + 前端状态 + realm 失败项 |
| `conversations()` | 配置里声明的会话键 |
| `index` / `index_password` | 当前主索引配置；`reload()` 会一起更新 |

`reload()` 的差量规则：

| 变化 | 行为 |
|---|---|
| 新 route | 启动 |
| 删除 route | 前端 → Agent → 模型池，反序关闭 |
| profile 内容变了 | 新 `build` + `apply(force=True)`；身份字段不可变 ⇒ 该会话进 `failed` |
| `frontends` 条目增/删/改 | 只对该会话停/起对应前端；配置没变的前端不重启 |

## 生命周期

```
start:  agent.start() → frontend.start(ConversationHandle)
stop :  frontend.stop() → agent.close() → build.close()
```

前端 `start()` 失败 ⇒ 该前端标 `failed`（`status()` 可见），会话照跑。没有自动淘汰：
`max_sessions` 只做硬保护。

## 前端条目的形态

profile 里 `frontends` 的 `source` 可以是类，也可以是工厂：

```python
def make(spec):        # spec = FrontendSpec(id, conversation, config)
    return MyFrontend(spec)
make.id = "mine"       # 可选：加载期校验与条目 id 一致
make.Config = MyConfig # 可选：pydantic，加载期校验并补默认值
```

工厂**只在启动期调用**，并且必须每个会话返回新实例；共享资源（HTTP 客户端）放在
前端包自己的模块级缓存里。
