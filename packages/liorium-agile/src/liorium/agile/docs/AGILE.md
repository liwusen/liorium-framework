# Agile 模块

Agile 让你在运行期为**当前 Agent** 编写长期存在的小模块：一个 `.py` 文件 = 一个模块，
导出 `get_agile_module()`。模块运行在独立常驻子进程，可以提供 VFS 节点、定时任务、
入站裁决、事件监听、日志、模块级 storage 和 Processor 调用。

## 何时使用

- 需要长期运行、可 reload 的小功能：定时自检、VFS 投影、入站过滤、事件观察；
- 需要把一段逻辑独立成常驻模块，崩溃不拖垮 Agent；
- 需要模块级 JSON storage 或每模块触发限流。

不要用 Agile 做一次性脚本（用 `execute`）、后台命令（用 `job`）、或不可信代码
（Agile **不是安全沙箱**）；也不要为了“保存代码”而堆很多不运行的模块。

## 管理模块

优先用 `agileOperate` 工具：

```text
agileOperate(action=..., name=..., value=...)
```

| action | 作用 |
|---|---|
| `list` | 列出所有模块及状态（pid / 错误 / hooks） |
| `load` | 加载已有模块文件 |
| `reload` | 用当前文件重新加载；storage / limit 保留 |
| `unload` | 卸载；清理 VFS 节点与定时任务 |
| `enable` / `disable` | 启用 / 停用模块 |
| `status` | 查看单个模块的可读状态 |
| `limit` | 设置每分钟触发上限；`value` 为整数，0/负数 = 不限制 |

在 `execute` 的 Python 里，也可以用 `agile` / `equeue` 代理：

```python
await agile.install("weather", source)   # 校验 + 原子写入 + 直接生效
await agile.list()
await agile.status("weather")
await agile.reload("weather")
await agile.unload("weather")
await agile.enable("weather")
await agile.disable("weather")
await agile.limit("weather", 30)

pending = await equeue.list()
await equeue.mute("realm:trigger:12", reason="本轮不需要处理", group="manual")
```

`equeue.list()` 覆盖 Agile 等待/处理中的事件、Inbox pending 与 AUTO ContextChannel
pending。`equeue.mute(id)` 可按 ID 撤回任意来源的 pending；已物化 / 已进
`start.inputs` 的条目返回 `already_delivered`，不会伪造撤回成功。

## 最小模块

```python
from agile_base import AgileModule, AgileContext

module = AgileModule("weather", "天气模块")

@module.vfsContentFunc("/weather/state", cacheStrategy="cache@10",
                       description="当前天气快照：读它取最新状态")
def state(_path):
    return "晴天 24℃"

@module.registerInterval(60)
async def poll(agile: AgileContext):
    with agile.storage:
        n = agile.storage.get("ticks", 0)
        agile.storage.set("ticks", n + 1)
    await agile.linfo("tick")

@module.onloadHook()
async def boot(agile: AgileContext):
    await agile.linfo("booted")

@module.onunloadHook()
def shutdown():
    pass

def get_agile_module():
    return module
```

每个模块必须导出 `get_agile_module() -> AgileModule`。同步 / 异步 handler 都支持；
签名里类型注解为 `AgileContext` 的参数会自动注入，同步 handler 在
`asyncio.to_thread` 里执行，不阻塞模块事件循环。

## 作者 API

### 装饰器

| 装饰器 | 行为 |
|---|---|
| `@module.vfsContentFunc(path, cacheStrategy=..., description=...)` | 读 VFS 节点时计算内容 |
| `@module.vfsWriteHook(path)` | Agent 写该节点时调用 `(node, content)` |
| `@module.vfsEditHook(path)` | Agent 编辑该节点时调用 `(node, old, kwargs)` |
| `@module.registerInterval(seconds)` | 每模块自己的常驻协程；同一 interval 不自我重叠 |
| `@module.onloadHook()` / `@module.onunloadHook()` | 加载 / 卸载生命周期 |
| `@module.onPush()` | 入站事件裁决；每 Agent 至多一个已加载模块可声明 |
| `@module.onEvent()` | 出站事件只读监听；每模块至多一个，多个模块可同时监听 |

`write` / `edit` handler 收到的 `node` 是只读、可序列化的 `NodeView`（不是宿主
`VfsNode`）；`content` 是 `Text` / `Image` / `Binary`。

### `AgileContext`

```python
await agile.vfs_write(path, content, description="")
await agile.vfs_read_text(path, default="")
await agile.vfs_write_symbolic(path, func, writable=False,
                               should_be_included_in_search=True, description="")
await agile.vfs_set_write_handler(path, func)
await agile.vfs_set_edit_handler(path, func)
await agile.vfs_delete(path)

await agile.push(text, id=None, bucket="environment", auto=False,
                 origin=None, timeout=None, context=None)
await agile.event_fire(event_name, data, recall_description="...",
                       lifespan=7200, priority="normal")

await agile.log(level, msg)  # linfo / ldebug / lwarning / lerror / lcritical
await agile.processor(name, data, config=None, timeout=None, wait_timeout=None)
await agile.processor_status(name)
agile.storage.get(key, default) / agile.storage.set(key, value)   # 同步
```

`agile.push()` 参数与 `agent.push()` 对齐，`origin` 默认 `agile:<module>`。
`event_fire` 是包装：`interrupt→immediate` / `normal→major` / `batched→batched`，
`lifespan→timeout`。

### 内容缓存

| `cacheStrategy` | 行为 |
|---|---|
| `cache@N`（默认） | N 秒内重复读取返回缓存 |
| `wait@N` | 距上次读取不足 N 秒则等到满 N 秒（节流，总是最新） |
| `error@N` | 距上次读取不足 N 秒返回错误文本（拒绝） |
| `nocache` | 每次读取都执行 |

### `onPush`：入站裁决

```python
from agile_base import AgileModule, Continue, Mute, Escalate

module = AgileModule("push-policy", "入站事件处理")

@module.onPush()
async def handle_push(entry, agile: AgileContext):
    if entry.origin == "trigger:heartbeat":
        if "ERROR" in entry.text:
            return Escalate(bucket="major", reason="心跳包含错误")
        return Mute(reason="常规心跳", group="routine-heartbeats")
    return Continue()

def get_agile_module():
    return module
```

| 决策 | 行为 |
|---|---|
| `Continue` | 原 Entry 的 id/text/bucket/flags/origin/timeout/context 完全不变 |
| `Escalate` | 只提高 bucket；默认上限 `MAJOR`，`IMMEDIATE` 需宿主显式授权 |
| `Mute` | 原文写 VFS，`input.muted`，不立即交给当前 LLM |

- 每 Agent 至多一个含 `onPush` 的已加载模块；加载第二个会失败并给出占用模块名；
- `onPush` 内禁止 `agile.push()` / `agile.event_fire()`；
- 不同 ID 并行、按完成顺序应用；同 ID 有更新 pending 时旧裁决标 `superseded`；
- handler 异常 / 超时 / worker 崩溃 ⇒ **fail-open**（原值投递），不静默吞事件；
- handler 排队与执行时间计入原始消费 timeout；不自动重放中断的 onPush。

### `onEvent`：出站事件监听

```python
from agile_base import AgileModule, AgileContext, EventView

module = AgileModule("event-watch", "观察模型输出")

@module.onEvent()
async def watch(event: EventView, agile: AgileContext):
    if event.type == "delta":
        agile.storage.set("last", event.get("content"))
    elif event.type == "realm":
        agile.storage.set("realm_name", event.get("name"))

def get_agile_module():
    return module
```

- 覆盖全部 14 种事件：`delta` / `reasoning_delta` / `tool_start` / `tool_result` /
  `compact_*` / `start` / `done` / `round_aborted` / `interrupted` / `error` /
  `input` / `realm`；`realm` 帧就是 realm 自己 `ctx.emit` 的消息；
- `EventView` 是发布时刻的深拷贝快照（`type` / `payload` / `turn_id` / `get()`），
  修改它不会影响 Agent 的事件流；
- 返回值被忽略：不能决定投递、不能改事件；handler 异常只写模块日志；
- 每模块一个**有界队列**（4096 条）：满时丢最旧，并在
  `agile://{name}/status` 与 `list_status()`（`on_event` / `event_dropped`）计数；
  **绝不阻塞 Agent**。单条 handler 执行上限 10s；
- `onEvent` 内禁止 `agile.push()` / `agile.event_fire()`（避免反馈环）。

## VFS 镜像

```text
agile://status                     # 全部模块总览
agile://modules/{name}.py          # 源码镜像（只读）
agile://{name}/status              # 状态：pid / hooks / VFS 节点 / 限流 / 错误
agile://{name}/log/all             # 全部日志
agile://{name}/log/errors          # ERROR 及以上
agile://muted/<source>/<id>.json   # 被 mute 的入站原文
agile://digests/<group>.md         # 分组摘要
```

模块自己注册的节点（如 `/weather/state`）也在同一棵 VFS 里；写入 / 编辑通过
`write_handler` / `edit_handler` 回到 worker。

`Mute` 的原文会写进 VFS，并按 `group` 生成确定性摘要；摘要只做统计，不调用后台 LLM，
可能等到下一次自然回合才被看到。

## 约束与可靠性

- **不是安全沙箱**：模块是完整 Python，与 `execute` 同等可信；只加载可信源码；
- 每模块一个常驻子进程；崩溃有限次退避重启，连续失败进入 `error`，状态与日志可查；
- 在途请求不自动重放；调用方必须处理失败或未知结果；
- 卸载会清理模块自己的 VFS 节点与定时任务；
- `limit` 是每分钟触发上限，0/负数 = 不限制；
- 不要在模块里阻塞事件循环；同步 handler 已在 `to_thread` 中执行，但长耗时操作仍应
  拆分或改用 `processor` / `job`。
