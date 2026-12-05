# Agile 模块

Agent 在运行期为**自己**编写的小功能：一个 `.py` 文件 = 一个模块，拥有 VFS 内容 /
写入 / 编辑节点、定时任务、事件、日志、模块级 KV storage 与 Processor 调用。
每个已加载模块运行在**独立常驻子进程**里，写坏了卸载即恢复，崩溃不拖垮 Agent。

> 目标读者：仓库的 Agent（LLM）与人类维护者。作者 API 与 FaustBot 的
> `agile_base` 兼容：旧模块不改写也能加载。

## 1. 目录

```text
<inbox_dir>/agile/
├── modules/
│   ├── weather.py
│   └── heartbeat.py.disabled
├── storage/<name>.json      # 模块级 KV（同步、跨 reload 保留）
├── limits/<name>.limit      # 每分钟触发上限（0 = 不限制）
├── muted/                   # 被 mute 的入站原文（完整性优先）
└── digests/<group>.md       # 确定性分组摘要
```

`reset_dialog()` 不删除模块 / storage / 限流 / muted / 摘要；Agent `close()` 停止
全部 worker。日志首版是**有界内存环形缓冲**（不落盘）。

## 2. 快速开始

```python
# <inbox_dir>/agile/modules/weather.py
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

管理（`agileOperate` 工具，或 execute 里的 `agile` 代理）：

```python
await agile.install("weather", source)   # 校验 + 原子写入 + 直接生效
await agile.list()                        # 结构化状态（含 pid / 错误 / hooks）
await agile.status("weather")             # 人/AI 可读状态文本
await agile.reload("weather")             # 新代码 + storage / limit 保留
await agile.unload("weather")             # 逆向清理 VFS 节点与定时任务
await agile.enable("weather") / await agile.disable("weather")
await agile.limit("weather", 30)          # 每分钟触发上限（0 = 不限制）
```

`agileOperate(action="list"|"load"|"reload"|"unload"|"enable"|"disable"|"status"|"limit", name=..., value=...)`
调用同一套管理实现。

## 3. 作者 API

### 3.1 装饰器

| 装饰器 | 行为 |
|---|---|
| `@module.vfsContentFunc(path, cacheStrategy=..., description=...)` | 读 VFS 节点时计算内容 |
| `@module.vfsWriteHook(path)` | Agent 写该节点时调用（`(node, content)`） |
| `@module.vfsEditHook(path)` | Agent 编辑该节点时调用（`(node, old, kwargs)`） |
| `@module.registerInterval(seconds)` | 每模块自己的常驻协程（同一 interval 不自我重叠） |
| `@module.onloadHook()` / `@module.onunloadHook()` | 加载 / 卸载生命周期 |
| `@module.onPush()` | 入站事件裁决（每 Agent 至多一个已加载模块可以声明） |
| `@module.onEvent()` | 出站事件只读监听（每模块至多一个；多个模块可同时监听） |

`AgileContext` 依赖注入：签名里**类型注解为 `AgileContext`** 的参数（任意名字）
自动注入。同步 / 异步 handler 都支持；**同步 handler 在 `asyncio.to_thread` 里执行**，
不会卡住模块的 event loop。

`write/edit` handler 收到的 `node` 是只读、可序列化的 `NodeView`（不是宿主
`VfsNode`）；`content` 是 `Text` / `Image` / `Binary`。

### 3.2 `AgileContext`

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

URI 兼容：`faustbot://weather/state` → `/weather/state`；
`faustbot://agile/status` / `agile://status` → `/agile/status`。

**明确不兼容**：`agile.ctx`、直接改宿主 `VfsNode`、假设与 Agent 同进程的
`sys.modules` 操作、把宿主 Python callable / 私有对象传入控制通道。

### 3.3 内容缓存

| `cacheStrategy` | 行为 |
|---|---|
| `cache@N`（默认） | N 秒内重复读取返回缓存 |
| `wait@N` | 距上次读取不足 N 秒则等到满 N 秒（节流，总是最新） |
| `error@N` | 距上次读取不足 N 秒返回错误文本（拒绝） |
| `nocache` | 每次读取都执行 |

### 3.4 完整 push 与 onPush

`agile.push()` 参数与 `agent.push()` 对齐，`origin` 默认 `agile:<module>`。
`event_fire` 是包装：`interrupt→immediate` / `normal→major` / `batched→batched`，
`lifespan→timeout`，事件名与 payload 序列化进主文本。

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

- 每 Agent 至多一个含 `onPush` 的已加载模块；加载第二个失败并给出占用模块名；
- `onPush` 内禁止 `agile.push()` / `agile.event_fire()`；
- 不同 ID 并行、按完成顺序应用；同 ID 有更新 pending 时旧裁决标 `superseded`；
- handler 异常 / 超时 / worker 崩溃 ⇒ **fail-open**（原值投递），不静默吞事件；
- handler 排队与执行时间计入原始消费 timeout；不自动重放中断的 onPush。

### 3.5 出站事件监听（onEvent）

`@module.onEvent()` 观察 Agent **自己的事件流**（与前端同一条 `EventHub`），只读：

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
  `input` / `realm`；`realm` 帧就是 realm 自己 `ctx.emit` 的消息。
- `EventView` 是发布时刻的深拷贝快照（`type` / `payload` / `turn_id` / `get()`），
  handler 改它**不会**影响 Agent 的事件流。
- 返回值被忽略：不能决定投递、不能改事件；handler 异常只写模块日志。
- 每模块至多一个 onEvent；多个模块可同时监听，各自独立投递。
- 每模块一个**有界队列**（4096 条）：满时丢最旧，并在
  `agile://{name}/status` 与 `list_status()`（`on_event` / `event_dropped`）计数；
  **绝不阻塞 Agent**。单条 handler 执行上限 10s，超时只影响该模块的监听。
- `onEvent` 内禁止 `agile.push()` / `agile.event_fire()`（避免反馈环）。

## 4. 队列（`equeue`）

```python
pending = await equeue.list()
await equeue.mute("realm:trigger:12", reason="本轮不需要处理", group="manual")
```

`equeue.list()` 覆盖 Agile 等待/处理中的事件、Inbox pending、AUTO ContextChannel
pending。`equeue.mute(id)`：

- 可按 ID 撤回任意来源的 pending；
- 与 handler 完成竞争时**手工 mute 优先**；
- 已物化 / 已进 `start.inputs` 返回 `already_delivered`，不伪造撤回成功。

## 5. muted 与摘要

```text
handler 返回 Mute
→ 原文写 VFS（/agile/muted/<source>/<id>.json）
→ input.muted
→ 审计帧 queue.muted / agile.push.decision
→ 按 group 确定性聚合
→ ENVIRONMENT 摘要（不主动开回合、不再经过 onPush）
```

摘要只做统计（count / 时间范围 / origin / reason / 记录引用），**不调用后台 LLM**。
完整原文在 VFS；摘要可能等到下一次自然回合才被 LLM 看到。

## 6. VFS 镜像

```text
agile://status                     # 全部模块总览
agile://modules/{name}.py          # 源码镜像（只读）
agile://{name}/status              # 状态：pid / hooks / VFS 节点 / 限流 / 错误
agile://{name}/log/all             # 全部日志
agile://{name}/log/errors          # ERROR 及以上
agile://muted/<source>/<id>.json   # 被 mute 的入站原文
agile://digests/<group>.md         # 分组摘要
```

模块自己注册的节点（`/weather/state` 等）也在同一棵 VFS 里，写入 / 编辑通过
`write_handler` / `edit_handler` 回到 worker。

## 7. 进程与可靠性

- 每模块一个常驻子进程；loopback TCP + 长度帧 + pickle + token 握手；
- 崩溃：有限次退避重启（默认 3 次）；连续失败进入 `error`（状态与日志可查）；
- 停止顺序：`shutdown` → grace → terminate → kill；
- 在途请求不自动重放，调用方必须处理失败或未知结果；
- 同步 handler 的线程无法单独强杀，但它在 `to_thread` 里跑，不阻塞模块 loop；
- **不是安全沙箱**：模块是完整 Python，与 `execute` 同等可信。

## 8. 从 FaustBot 迁移

```bash
python -m liorium.agile.migrate \
  --source ~/.faustbot \
  --agent-inbox <inbox_dir>
```

显式复制 `agile-modules/{name}.py|.py.disabled`、`plugin_data/agile-engine/*.json`
（storage）与 `agile-modules/*.limit`。启动时**不会**隐式扫描 faust 数据；坏模块
只影响自己（文件级复制不执行源码）。

## 9. 装配

CLI 默认在 `core` 之后装配 `agile`：

```json
{"id": "core",  "source": "liorium.core_tool_realm:CoreToolRealm"},
{"id": "agile", "source": "liorium.agile:AgileRealm"}
```

可选配置（`realms[].config`）：

| 键 | 默认 | 含义 |
|---|---|---|
| `dir` | `<inbox>/agile` | 模块目录根 |
| `max_inflight` | `8` | 每模块并行调用上限 |
| `max_restarts` | `3` | 崩溃重启上限 |
| `start_timeout` | `20.0` | 首次握手等待（秒） |
| `digest_interval` | `30.0` | muted 摘要周期（秒） |
| `max_escalate_bucket` | `major` | Escalate 上限（`immediate` 需显式配置） |

空载（没有模块文件）不启动任何子进程、不改变 `agent.push()` 行为；嵌入式宿主可以
不装配 `AgileRealm`，或在 `ctx.host` 不支持网关端口时照常使用模块（只是 `onPush`
不生效）。
