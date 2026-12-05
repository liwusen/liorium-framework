# Agile Module 迁移：常驻子进程、协程 Handler 与可编程 Push 事件

- 日期：2026-12-04
- 状态：已实施（2026-12-04；行为验收见 `packages/liorium-agile/tests/`）
- 来源：`../faust/backend/default_plugins/agile-engine`
- 目标：在 Liorium 中完整迁移 Agile 模块作者 API，并将可编程 `agent.push()` 处理作为 Agile 子功能

## 1. 背景与源码结论

### 1.1 迁移来源

主要源文件：

- `../faust/backend/default_plugins/agile-engine/agile_base.py`
- `../faust/backend/default_plugins/agile-engine/runner.py`
- `../faust/backend/default_plugins/agile-engine/main.py`
- `../faust/backend/default_plugins/agile-engine/lm.py`
- `../faust/backend/skill_template/agile-engine/SKILL.md`
- `../faust/backend/tests/test_agile_engine.py`

### 1.2 不是原样搬运 runner

faust 当前实现中：

- 模块源码在 Agent 进程内加载；
- 每个 interval 使用独立 daemon thread 和 event loop；
- 不存在每模块常驻子进程、模块 IPC、进程保活、崩溃重启或进程级超时；
- Processor 是独立子进程能力，不能与 Agile 模块运行时混同。

本次迁移保留作者 API，但替换运行内核：

- 每个 Agent 一个 `AgileRealm`；
- 每个已加载 Agile 模块一个常驻子进程；
- handler 在模块专属 event loop 中以协程运行；
- 同步旧 handler 通过 `asyncio.to_thread()` 兼容；
- 全局 push 处理作为 Agile 的一个新增 hook。

### 1.3 faust 中需要保留的作者契约

- 单文件模块和 `get_agile_module()`；
- `AgileModule`、`AgileContext` 和依赖注入；
- VFS content/write/edit hook；
- 四种内容缓存策略；
- interval、onload、onunload；
- `event_fire` 和每模块触发限流；
- 五级日志及状态镜像；
- 模块级同步 KV storage；
- Processor 调用和状态查询；
- `agileOperate` 管理操作。

不迁移 faust 前端面板和 FaustPlugin 框架。

## 2. 已确认的设计决策

| 主题 | 决策 |
|---|---|
| 模块归属 | 默认 `instance_scope="agent"`，不同 Agent 完全隔离 |
| 进程模型 | 每个已加载模块一个常驻子进程 |
| 信任模型 | 完整 Python，与 execute 同等可信；不是恶意代码沙箱 |
| handler 并发 | 不同调用可并行；同一 interval 不自我重叠 |
| 同步兼容 | 同步 handler 使用 `asyncio.to_thread()` |
| 崩溃恢复 | 有限次退避重启；连续失败进入 `error` |
| 在途请求 | 不自动重放 handler 或未确认事件 |
| 作者 API | 完整迁移，包括 storage 和 Processor |
| 旧源码 | 保留公开 API 兼容层；不兼容私有 Faust 对象 |
| 代码更新 | `agile.install()` 写入后直接生效，不做 staged/test/activate 流程 |
| push handler | 每 Agent 至多一个含 `@module.onPush()` 的已加载模块 |
| push 决策 | `Continue` / `Mute` / `Escalate` |
| Escalate 上限 | 默认最高 `MAJOR`；`IMMEDIATE` 必须由宿主额外授权 |
| 新事件 | `onPush` 内禁止 `agile.push()` 和 `agile.event_fire()` |
| 直接反馈 | 不提供 `Reply` |
| muted 摘要 | 确定性统计摘要，只进入 `ENVIRONMENT`，不主动唤醒 LLM |
| execute 编程 | 注册 `agile` 和 `equeue` 两个代理 |
| CLI 装配 | 默认装配 AgileRealm；空载不启动 worker、不改变 push |
| 嵌入式装配 | 仍由宿主显式选择是否加入 AgileRealm |

## 3. 非目标与 YAGNI 边界

首版明确不做：

- faust 前端面板；
- 恶意代码安全沙箱；
- 多 onPush 模块的优先级、规则链或决策合并；
- 通用规则引擎；
- 全局 handler state 提交、回滚和事务；
- 持久化在途事件队列；
- handler 失败后自动重放；
- 后台 LLM 摘要；
- staged/test/activate 发布流程；
- 跨 Agent 共享模块；
- 直接用户 `Reply`；
- 为 Agile 另造通用进程框架或服务网格。

保留 Agile 自己的 `agile.storage`，不把它扩张成框架级状态系统。

## 4. 目标架构

```mermaid
flowchart LR
    LLM -->|execute: agile / equeue| Core[CoreToolRealm]
    Agile[AgileRealm per Agent] -->|execute.modules| Core
    Agile -->|一个模块一个常驻进程| Worker[Agile Worker]
    Worker -->|RPC: VFS / push / log / Processor| Services[Agile Host Services]
    Services --> Agent[LioriumAgent]

    Push[agent.push] --> Gate{已注册 onPush?}
    Gate -->|否| Original[原有 Inbox / AUTO 路径]
    Gate -->|是| Worker
    Worker --> Decision[Continue / Mute / Escalate]
    Decision --> Original
    Decision -->|Mute| Background[VFS 记录 + ENVIRONMENT 摘要]
```

### 4.1 进程内职责

`LioriumAgent` / `AgileRealm` 负责：

- 模块注册表与目录；
- worker 生命周期和监督；
- VFS 挂载与动态节点；
- host RPC 服务；
- push gateway 与队列；
- muted 记录和摘要；
- 限流、审计、状态与日志投影；
- Processor 服务转发。

模块 worker 负责：

- 加载单个模块源码；
- 构造 `AgileModule`；
- 执行 hook 和 handler；
- 管理模块自己的协程；
- 执行同步 KV storage；
- 执行内容缓存；
- 通过 RPC 调用宿主能力。

### 4.2 默认目录

```text
<inbox_dir>/agile/
├── modules/
│   ├── weather.py
│   └── heartbeat.py.disabled
├── storage/
│   ├── weather.json
│   └── heartbeat.json
├── limits/
│   └── weather.limit
├── muted/
└── digests/
```

日志首版沿用有界内存环形缓冲，不要求持久日志数据库。

`reset_dialog()` 不删除模块、storage、限流、muted 或摘要记录。Agent `close()` 停止其全部 worker。

## 5. 对外 API

### 5.1 旧模块兼容

旧导入继续有效：

```python
from agile_base import AgileModule, AgileContext
```

新文档使用：

```python
from liorium.agile import AgileModule, AgileContext
```

URI 兼容：

- `faustbot://weather/state` → `/weather/state`；
- `faustbot://agile/status` → `agile://status`。

不兼容：

- `agile.ctx`；
- 直接修改宿主 `VfsNode`；
- 假设 Agile 与 Agent 同进程的 `sys.modules` 操作；
- 直接传递宿主 Python callable 或私有对象。

write/edit handler 收到只读、可序列化的 `NodeView`。

### 5.2 完整 Agile push

旧 `event_fire` 无法覆盖 Liorium 的完整入站语义，因此新增：

```python
await agile.push(
    id="weather:daily-report",
    text="今日天气报告已生成",
    bucket="major",
    auto=True,
    origin="weather:daily",
    timeout=300,
    context=[
        {
            "source": "weather",
            "text": '{"temperature": 24, "rain": false}',
            "meta": {"city": "Shanghai"},
        }
    ],
)
```

参数与 `agent.push()` 对齐：

| 参数 | 语义 |
|---|---|
| `id` | 可省略；显式相同 ID 保留 pending 替换语义 |
| `text` | 交给 LLM 的主文本 |
| `bucket` | `environment/batched/major/immediate` |
| `auto` | 仅允许与 `major` 组合 |
| `origin` | 默认 `agile:<module-name>`，可显式指定 |
| `timeout` | 从进入 `agent.push()` 起计算 |
| `context` | 附加 `ContextItem` 的 `source/text/meta` |

旧接口保留为包装：

```python
await agile.event_fire(
    "weather::alarm",
    {"temperature": 40},
    "温度告警",
    lifespan=7200,
    priority="normal",
)
```

映射：

```text
interrupt → immediate
normal    → major
batched   → batched
lifespan  → timeout
```

事件名和 payload 序列化进主文本，不能丢失。

### 5.3 execute 管理接口

```python
await agile.install("weather", source)
await agile.list()
await agile.status("weather")
await agile.reload("weather")
await agile.unload("weather")
await agile.enable("weather")
await agile.disable("weather")
```

`install(name, source)`：

1. 校验模块名、路径和源码语法；
2. 原子写入 `modules/{name}.py`；
3. 已加载则停止旧 worker；
4. 启动新 worker 并直接生效。

`agileOperate` 保留，与 execute 代理调用同一管理实现，不复制业务逻辑。

### 5.4 队列管理接口

```python
pending = await equeue.list()

await equeue.mute(
    "realm:trigger:12",
    reason="本轮不需要处理",
    group="manual",
)
```

`equeue.list()` 覆盖：

- Agile 等待队列；
- Agile 正在处理但尚未投递的事件；
- Inbox pending；
- AUTO ContextChannel pending。

`equeue.mute(id)`：

- 可 mute 当前 Agent 内任意来源的指定 pending ID；
- 需要按 ID 原子移除整条 Entry 及其附属 context；
- 与 handler 完成竞争时，手工 mute 在最终仲裁中优先；
- 写入 muted 记录并发布审计事件；
- 已物化或已进入 `start.inputs` 时返回 `not_mutable/already_delivered`，不能伪造撤回成功。

## 6. onPush 子功能

### 6.1 作者接口

```python
from agile_base import (
    AgileModule,
    AgileContext,
    Continue,
    Mute,
    Escalate,
)

module = AgileModule("push-policy", "入站事件处理")

@module.onPush()
async def handle_push(entry, agile: AgileContext):
    if entry.origin == "trigger:heartbeat":
        if "ERROR" in entry.text:
            return Escalate(
                bucket="major",
                reason="心跳包含错误",
            )

        return Mute(
            reason="常规心跳",
            group="routine-heartbeats",
        )

    return Continue()

def get_agile_module():
    return module
```

### 6.2 注册约束

- 每个 Agent 至多一个含 `@module.onPush()` 的已加载模块；
- 加载第二个时失败，并给出当前占用模块名；
- unload/disable/error 时移除 handler；
- 没有 handler 时所有 push 直接走原路径；
- reload 时旧 worker 的在途调用按失败开放处理，新事件使用新 worker。

### 6.3 决策

| 决策 | 行为 |
|---|---|
| `Continue` | 原 Entry 的 id/text/bucket/flags/origin/timeout/context 完全不变 |
| `Escalate` | 保留原 Entry，只提高 bucket；默认最高 `MAJOR` |
| `Mute` | 原 Entry 写入 VFS，不立即交给当前 LLM |

`IMMEDIATE` 仅在宿主显式授权后允许。越权决策记录 `policy_denied`，当前 Entry 按原值 `Continue`。

`onPush` 内禁止：

```python
await agile.push(...)
await agile.event_fire(...)
```

这样不需要递归深度、事件谱系或循环检测机制。interval、VFS hook、onload 等其他 handler 不受此限制。

### 6.4 并发与失败

- 每条 push 是独立协程；
- 不同 ID 不保证全局 FIFO，按完成顺序应用决策；
- pending 同 ID 保留替换语义；已有更新 pending 时旧结果标记 `superseded`；
- `IMMEDIATE` 在待处理队列中优先，但不杀正在运行的其他 handler；
- 异常、超时、worker 崩溃时当前事件 fail-open / `Continue`；
- handler 排队和执行时间计入原始消费 timeout；
- 不自动重放中断的 onPush。

## 7. muted 与摘要

### 7.1 生命周期

新增 `input.muted` 终态。

自动 mute：

```text
handler 返回 Mute
→ 原始 Entry 写入 VFS
→ input.muted
→ automation/agile 决策审计
→ 等待摘要周期
```

手工 mute 已 accepted 的 pending Entry 时允许：

```text
accepted → muted
```

规则：

- 只有 VFS 写入成功才发布 muted；
- 写入失败回退 `Continue`；
- muted 只影响当前 Agent 的即时处理；
- 不影响宿主原始记录或其他 Agent；
- 已 delivered 的事件不能 retroactively muted。

### 7.2 摘要

- 按 `group` 确定性聚合；
- 包含 count、时间范围、origin、reason 和完整记录引用；
- 不调用后台 LLM；
- 完整原文保存在 VFS；
- 摘要只进入 `ENVIRONMENT`，不主动开启回合；
- 摘要通过 host 内部投递路径，不再经过 onPush，避免自我 mute；
- 待投递摘要仍出现在 `equeue.list()` 中，可手工 mute。

## 8. 实施阶段

### 阶段一：realm capability 与 execute 模块注册

涉及：

- `packages/liorium-realm-base/src/liorium/realm_base/base.py`
- `packages/liorium-agent/src/liorium/agent/realm/manager.py`
- `packages/liorium-core-tool-realm/src/liorium/core_tool_realm/realm.py`
- `packages/liorium-core-tool/src/liorium/core_tool/runner/models.py`
- `packages/liorium-core-tool/src/liorium/core_tool/runner/python_session.py`
- `packages/liorium-core-tool/src/liorium/core_tool/runner/python_runner.py`

工作：

1. 增加最小 `ctx.capability(name)`；
2. 仅允许访问 `requires` 声明的 realm capability；
3. 检查循环依赖；
4. CoreToolRealm 提供 `execute.modules`；
5. 支持 owner、客户端模块、方法白名单和 handler 注册；
6. 支持 execute 已启动后的热代理注册；
7. realm 停用后调用明确失败；
8. 不重置 Python 内核，不改变现有四个内置代理语义。

验收：execute 启动前后均可注册，未声明方法不可调用，core 不导入 Agile。

### 阶段二：Agile 包、作者 API 与 worker 运行时

新增：

```text
packages/liorium-agile/
├── pyproject.toml
├── src/liorium/agile/
│   ├── __init__.py
│   ├── api.py
│   ├── models.py
│   ├── protocol.py
│   ├── runtime.py
│   ├── services.py
│   ├── worker.py
│   ├── realm.py
│   ├── migrate.py
│   └── docs/AGILE.md
└── tests/
```

工作：

1. 迁移公开作者 API 和兼容导入；
2. 实现每模块常驻 worker；
3. 使用 loopback TCP、长度帧、pickle、token 握手；
4. 实现父进程 watchdog 和 terminate/grace/kill；
5. 实现协程并行、max_inflight、deadline 和同步 handler 包装；
6. 实现 VFS NodeView 和动态 handler RPC；
7. 实现缓存、日志、storage、限流和 Processor 转发；
8. 实现完整 `agile.push()` 与 `event_fire` 包装；
9. 实现 `agileOperate` 和 execute `agile` 管理代理；
10. 实现状态与源码 VFS 投影。

### 阶段三：Agent push gateway 与 equeue

涉及：

- `packages/liorium-agent/src/liorium/agent/agent.py`
- `packages/liorium-agent/src/liorium/agent/runtime/inbox.py`
- `packages/liorium-agent/src/liorium/agent/runtime/worker.py`
- `packages/liorium-agent/src/liorium/agent/context.py`
- `packages/liorium-agent/src/liorium/agent/realm/host.py`

工作：

1. 在完整 `push()` 投递逻辑前增加可选 gateway；
2. 保持同步、无返回值、非阻塞公共 API；
3. 无 handler 时直接走原路径；
4. 保证 AUTO ContextChannel 路径同样经过 gateway；
5. 为 Inbox 和 ContextChannel 增加受控 list/remove-by-id；
6. 实现 equeue 查询、手工 mute 和原子仲裁；
7. 保留 timeout、pending 同 ID 替换、IMMEDIATE 和 delivered 语义；
8. 增加 `input.muted` 生命周期。

### 阶段四：onPush 与 muted 摘要

工作：

1. 增加 `@module.onPush()` 元数据和注册；
2. 实施每 Agent 单 handler 模块限制；
3. 实现 Continue/Mute/Escalate 应用；
4. 实施 Escalate 宿主上限；
5. 禁止 onPush 内二次 push/event_fire；
6. 实现异常、超时、崩溃 fail-open；
7. 实现 muted VFS 记录和审计；
8. 实现确定性分组摘要和 ENVIRONMENT 内部投递。

### 阶段五：迁移工具、文档、包与默认装配

工作：

1. 实现 `python -m liorium.agile.migrate`；
2. 显式复制模块、disabled 标记、storage 和 limit；
3. 根 `pyproject.toml` 加入 workspace、dev 依赖和 wheel force-include；
4. 更新 CLI 包依赖；
5. `packages/liorium-cli/src/liorium/cli/profile.py` 默认在 core 后装配 AgileRealm；
6. 编写 `docs/AGILE.md` 和迁移说明；
7. 验证空载 CLI 不启动 worker、不改变 push。

迁移命令：

```bash
python -m liorium.agile.migrate \
  --source ~/.faustbot \
  --agent-inbox <inbox_dir>
```

不在启动时隐式扫描 faust 数据。

## 9. 测试矩阵

| 类别 | 必须覆盖 |
|---|---|
| execute capability | 依赖方向、方法白名单、热注册、realm 停用、内核不重置 |
| 作者兼容 | `agile_base` 导入、DI、六类装饰器、旧 URI、同步/异步 handler |
| VFS | content/write/edit、NodeView、四种缓存、路径冲突、卸载清理 |
| 进程 | 握手、常驻、reload、崩溃重启、连续失败、watchdog、强杀 |
| 协程 | 不同调用并行、同一 interval 不重叠、max_inflight、超时取消 |
| storage | 持久化、reload 保留、模块隔离、同步读改写、损坏文件错误 |
| 日志与限流 | 五级日志、状态镜像、滑动窗口、限流持久化 |
| Processor | 参数/结果/status、数组载荷、调用失败、引用释放 |
| 完整 push | 全参数、ID 替换、AUTO、四档 bucket、context、timeout |
| onPush | 单模块限制、并行、三种决策、禁止二次 push、失败开放 |
| equeue | 各 pending 位置、手工 mute、竞争仲裁、delivered 不可撤回 |
| muted | VFS 记录、生命周期、确定摘要、ENVIRONMENT 不唤醒、失败回退 |
| 隔离 | 两 Agent 的 worker、VFS、storage、事件互不影响 |
| 迁移 | 源码、disabled、storage、limit；坏模块不阻塞其他模块 |

实施后运行新包测试和受影响模块的对应测试文件，不以全仓测试替代上述行为验收。

## 10. 最终验收场景

1. 旧 `agile_base` 模块无需改写即可加载，VFS、interval、storage、日志和 Processor 正常。
2. 两个模块分别运行在两个进程；一个崩溃不拖垮另一个或 Agent。
3. reload 后 storage 和限流保留，worker 使用新代码。
4. `agile.push()` 的 ID、bucket、AUTO、origin、timeout、context 与直接 `agent.push()` 一致。
5. onPush 能看到当前 Agent 所有 `agent.push()` 来源，包括 realm、job、trigger 和用户输入。
6. 两条不同 ID 的 onPush 能真实并行；同一 interval 不重叠。
7. Continue 保持原语义；Escalate 只提升当前事件；Mute 不产生即时 LLM 回合。
8. muted 原文可查，摘要只作为后续自然回合的 ENVIRONMENT 背景。
9. `equeue.mute()` 能撤回 Inbox、Agile 和 AUTO pending，已 delivered 明确拒绝。
10. handler 异常、超时和进程崩溃均不会静默吞掉原事件。
11. 禁用 AgileRealm 后 worker 全部停止，execute 代理失效，push 走原路径。
12. 一个 Agent 的操作不影响另一个 Agent。
13. CLI 默认空载没有 Agile 子进程和额外模型调用。

## 11. 风险与明确边界

- pickle 只用于有 token 的 loopback 控制通道，模块和宿主处于同一信任域。
- 完整 Python 仍可能访问 OS；进程隔离解决可靠性和生命周期，不是安全边界。
- 同步 handler 的线程无法单独强杀；loop 卡死时通过终止整个模块 worker 回收。
- onPush 并行意味着不同 ID 不保证到达顺序；需要顺序的模块必须自行在作者代码中协调。
- `NodeView` 兼容公开读取场景，不兼容直接修改宿主 VFS 私有对象。
- 在途进程请求不重放，调用方必须处理失败或未知结果。
- `ENVIRONMENT` 摘要可能等待到下一次自然回合才被 LLM 看到，这是已确认语义。
