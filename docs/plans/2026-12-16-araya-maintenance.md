# Araya 记忆自动维护（2026-12-16）

> 状态：计划草案（待用户确认后实施）。
> 目标：把 Faust 的 Araya 记忆维护机制迁移进 Liorium，按 Liorium 的 realm / 状态 / execute 机制重新适配。

## 1. 目标与边界

在 `MemoryRealm` 内实现可选的 Araya 后台维护子系统：

- 在用户空闲且维护水位之后有新记忆变更时，自动运行一轮维护。
- 手动触发可随时运行；手动触发不受空闲和“是否有变更”限制。
- 通过 `execute` 暴露 `araya` 模块，让模型查询状态、变更、运行日志，修改 `idle_minutes`，手动触发维护。
- 维护职责覆盖 Faust Araya：`/auto_index.md`、标签 / 权重 / 正文、实体图谱清理与补充、运行日志、私有笔记。
- 使用主 Agent 的当前主模型，保留思考能力；为此给 realm 增加 `ctx.chat_model` 端口。
- 功能开关只由 profile 控制；其余运行状态和设置都在 realm state 中。

不包含：

- 独立的 Araya Agent / profile / 进程；不另开 SQLite 连接。
- 独立数据库、独立记忆工具集或主 Agent 的普通记忆工具扩展。
- 与主 Agent 的写锁、回合中止、维护期间禁止写入。
- 重复的写入时实体抽取、分块、向量索引；继续复用 `MemoryExtractor` / `MemoryIndexer`。
- 新的 Web UI；只扩展现有 `liorium-cli setup memory`。
- 多 Agent 树中子代理各自的 `core.execute` 注册（见假设 A10）。

## 2. 已确认决策

| 领域 | 决策 |
|---|---|
| 形态 | `MemoryRealm` 内部维护子系统，默认关闭 |
| 启用 | profile 中 `memory` realm 配置的单一布尔开关；运行期只读 |
| 其余配置 | `idle_minutes`、水位、最近运行、待执行触发等全部存 realm state |
| 触发 | 用户空闲 + 有新变更；手动随时；单飞 + 合并一次待运行 |
| 模型 | 主模型且可思考；realm 新增 `ctx.chat_model`，保留 `ctx.model` 为 aux |
| 权限 | 全权限读写记忆库；不加锁；数据库完整性由 store 事务保证 |
| 职责 | 按 Liorium 机制适配 Faust 全部维护职责，不重复实现抽取 / 索引 |
| execute | 注册 `araya` 模块：状态、变更、运行记录、日志、触发、改 `idle_minutes` |
| 关闭时 | 模块仍注册；`status()` 返回未启用；`trigger()` 明确拒绝 |
| core 依赖 | `MemoryRealm` 始终声明 `requires = ("core",)`，以便注册 `araya` 模块 |
| 子代理 | 只有根 Agent 的 `core.execute` 注册 `araya`；子代理看不到该模块 |
| 产物 | `/auto_index.md` 正常索引；`/araya/log/*`、`/araya/private_data/*` 不建检索索引 |
| 并发 | 维护任务不重叠；主 Agent 并发读写作不受限 |
| watermark | 成功维护后推进到本轮扫描开始时间，不吞掉运行期间的并发写入 |

## 3. 总体结构

```mermaid
flowchart LR
  User[用户回合钩子] --> MR[MemoryRealm]
  MR --> AR[ArayaMaintainer]
  AR --> State[memory realm state]
  AR --> Loop[有界工具调用循环]
  Loop --> Model[ctx.chat_model 主模型/可思考]
  Loop --> Tools[内部维护工具]
  Tools --> Store[(SqliteMemoryStore)]
  Tools --> Graph[EntityGraph]
  Tools --> VFS[/memories 记忆文件]
  EX[execute Python 内核] --> API[araya 模块白名单]
  API --> AR
  API --> Store
  Profile[profile: memory.maintenance_enabled] --> MR
  CLI[liorium-cli setup memory] --> Profile
```

依赖方向：

- `liorium-realm-base`：只加 `RealmContext.chat_model` 端口，不 import memory / agent。
- `liorium-agent`：`RealmManager` / `LioriumAgent` 把主模型工厂注入 realm ctx，并在 `apply()` 时刷新。
- `liorium-memory`：新增 `l:MEMORY/araya` 子模块；只依赖现有的 `langchain-core`、pydantic、store、graph、realm_base。
- `liorium-cli`：只改 `setup memory` 的显示与 `maintenance` 开关。
- 不新增对 `langchain` / `langgraph` 的包依赖；维护循环直接用 `langchain-core` 的 `bind_tools` + `ainvoke`。

## 4. 公共接口

### 4.1 RealmContext 可思考主模型

`RealmContext` 新增：

```python
chat_model_factory: Callable[[], Any] | None = None

@property
def chat_model(self) -> Any:
    """当前 Agent 的主模型（可思考、可 bind_tools）；独立使用时为 None。
    realm 不得 close；所有权在宿主 / ChatModelPool。
    """
```

规则：

- `ctx.model` 语义保持为 aux（不思考，用于抽取 / 摘要）。
- `ctx.chat_model` 每次访问都调用工厂，因此 `agent.apply()` 换模型或 thinking 后无需重启 realm。
- `RealmManager` 新增 `chat_model_factory` 配置项；`LioriumAgent` 注入 `model_factory(spec.model)`（purpose `chat`），不是 `compact_model_factory`。
- `TreeRealmContext` 不禁止 `chat_model`；tree 级 realm 可以取到根 Agent 当前主模型，但同一实例被多个调用者共享时，只用于“树级后台任务”，不得把调用记到某个子代理。
- 测试覆盖：独立 ctx 为 `None`；每次访问刷新；Agent 走主模型工厂而非 compact 工厂；`apply()` 后拿到新模型。

### 4.2 Profile 开关与 realm state

`MemoryConfig` 只新增：

```python
maintenance_enabled: bool = False
```

- 这是唯一总开关，来源是 profile 的 `memory.config.maintenance_enabled`。
- 未配置时为 `False`；类型错误由 pydantic 严格校验拒绝。
- CLI：
  - `liorium-cli setup memory show` 显示“自动维护 开/关”。
  - `liorium-cli setup memory set maintenance on|off` 写 profile。
- 其余全部放 memory realm state 的 `maintenance` 键：

```json
{
  "maintenance": {
    "idle_minutes": 30.0,
    "last_user_activity_ts": 0.0,
    "last_trigger_ts": 0.0,
    "watermark_ts": 0.0,
    "last_run_status": "idle",
    "last_error": "",
    "last_run": null,
    "pending_trigger": null,
    "run_seq": 0
  }
}
```

- 首次创建 state：`idle_minutes=30.0`，`last_user_activity_ts=now`，`watermark_ts=0.0`，其余为空 / 0。
- 启动时若发现 `last_run_status == "running"`（上次进程退出遗留），改为 `error`，`last_error="interrupted by restart"`，不推进水位。
- 运行期 `araya.configure(idle_minutes=...)` 只改 state 的 `idle_minutes`，不碰 profile 开关。

### 4.3 execute 模块 `araya`

`MemoryRealm` 声明 `requires = ("core",)`（与 `AgileRealm` / `StreamRealm` 注册 execute 模块的做法一致），在 `start()` 中通过 `ctx.capability("core.execute")` 注册 `araya` 模块，`stop()` 注销。无论 `maintenance_enabled` 是否开启都注册：关闭时 `status()` 明确返回 `enabled=false`，`trigger()` 返回“profile 未启用”错误。方法白名单：

```python
await araya.status() -> dict
await araya.changes(since_ts=None, scope="/", tags="", include_entities=False, limit=50, offset=0) -> dict
await araya.runs(limit=10) -> list[dict]
await araya.log(run_id=None) -> dict
await araya.trigger(reason="manual") -> dict
await araya.configure(idle_minutes=None) -> dict
```

- `status()`：`enabled`、`running`、`run_id`、`idle_minutes`、`idle_seconds`、`watermark_ts`、`pending_trigger`、`last_run`、`last_error`。功能未启用时仍可读，`enabled=false`。
- `changes()`：从 `watermark_ts`（或给定 `since_ts`）查询变更节点，返回 `{since_ts, count, truncated, items}`；默认排除 `/araya/` 下产物。用于 AI 感知待维护内容。
- `runs()` / `log()`：列出 / 读取 `/araya/log/` 下的运行日志；`run_id` 省略时取最新；非法 id 返回明确错误。
- `trigger()`：功能关闭时抛错 `maintenance disabled in profile`；运行中则写入 `pending_trigger` 并返回 `queued_after_current`；否则立即排期并返回 `scheduled`。不阻塞 execute cell。
- `configure(idle_minutes=...)`：校验 > 0；写入 state 并唤醒空闲检查。传入 `enabled` 等未知参数直接报错，不能绕过 profile 开关。
- 模块方法均为 async；不暴露底层任意 SQL、store 对象或图合并以外的写操作。

### 4.4 记忆库路径

| 路径 | 用途 | 索引 |
|---|---|---|
| `/auto_index.md` | 记忆库总览索引，Araya 覆盖维护 | 正常建索引 |
| `/araya/log/<run_id>.md` | 每轮维护操作记录 | `index=False`，不建分块 / 向量 |
| `/araya/private_data/*` | Araya 自己的长期笔记 | `index=False` |

- `run_id` 默认 `YYYYMMDD_HHMMSS`，同一秒重复时追加 `_2` 等后缀；日志路径与 `run_id` 一一对应。
- 维护工具写上述路径时强制 `index=False`（不是由模型选择）。

## 5. 运行机制

### 5.1 生命周期

- `MemoryRealm.start()`：初始化 / 读取 `maintenance` state；读取 profile 开关；若启用则启动 `ArayaMaintainer` 后台循环（`ctx.spawn(..., context=contextvars.Context())`，与主回合的 stream 隔离）。
- `MemoryRealm.stop()`：取消后台循环和当前维护任务；把运行中的状态写为 `interrupted`；不修改水位。SQLite 事务由 `with` 自动回滚。
- `MemoryRealm.on_turn_start(turn)` / `on_turn_end(turn)`：只有 `turn.origin == "user"` 时更新用户活动时间；开始回合时置 `user_turn_active=true`，回合结束置 `false` 并更新时间。子代理 / 触发器回合不算用户活动。
- 关闭功能时不启动循环、不读模型；模块状态仍可查询。

### 5.2 空闲触发状态机

后台循环按以下间隔唤醒：`min(60s, max(1s, idle_minutes * 60 / 4))`，`configure` 后立即重算。

触发条件（全部满足）：

1. profile 开关为 `True`；
2. 当前没有运行中的维护任务、没有活跃用户回合；
3. 距 `max(last_user_activity_ts, last_trigger_ts)` 已超过 `idle_minutes`；
4. `last_trigger_ts < last_user_activity_ts`（同一空闲期不重复）。

触发时：

- 先设置 `last_trigger_ts = now`，防止轮询重复命中。
- 扫描 `changed_nodes(watermark_ts)`，排除 `/araya/` 下日志 / 私有笔记（维护自身产物）。
- 有变更：启动一轮 `reason="idle"` 的维护，记录本轮 `window_start = watermark_ts`、`scan_ts = now`。
- 无变更：不调用模型、不写日志；`watermark_ts = max(watermark_ts, scan_ts)`（有并发写入时不会被扫过的时间吞掉），只更新 state。

手动触发（`araya.trigger` / 后续工具）跳过空闲与变更检查；若正在运行则只合并一个 `pending_trigger`，本轮结束（成功或失败）后再执行一次，不堆积。

### 5.3 维护运行循环

每轮：

1. 生成 `run_id`，记录 `last_run_status="running"`、开始时间、窗口起点。
2. 构建内部工具集（只为维护循环绑定，不加入 `MemoryRealm.tools()`，主 Agent / 子代理的普通工具表不变）。
3. 绑定 `ctx.chat_model.bind_tools(tools)`，用有界循环执行：

```python
messages = [SystemMessage(prompt), HumanMessage(instruction)]
bound = ctx.chat_model.bind_tools(tools)  # 每轮重新取当前主模型
for step in range(MAX_STEPS):
    reply = await bound.ainvoke(messages)
    messages.append(reply)
    calls = reply.tool_calls
    if not calls:
        break
    for call in calls:
        result = await dispatch_tool(call.name, call.args)
        messages.append(ToolMessage(content=result, tool_call_id=call.id))
```

- `MAX_STEPS = 80`；整轮超时 `15 分钟`（可在 state 里记录配置？默认常量，见假设 A2）。超时 / 步数耗尽 / 模型异常都记为 `error`。
- 工具内部捕获可恢复错误，返回 `{"status":"error","error":"..."}` 让模型重试或跳过；`sqlite3.Error` 不吞成空结果。
- 每轮最多一次模型绑定构造；模型每轮重新取 `ctx.chat_model`，不缓存旧实例。
- 成功（模型自行结束且无未处理工具调用）：写运行日志，`watermark_ts = scan_ts`（不是结束时间），`last_run_status="done"`。
- 失败 / 取消：写错误摘要（能写日志时），`watermark_ts` 不变，`last_run_status="error"`，`last_error` 记录异常；下一次空闲需等新的用户活动或手动触发。
- 运行日志记录：`run_id`、原因、开始 / 结束时间、`window_start`、`scan_ts`、变更数量、实际执行的写操作（路径 / 实体 id / 操作类型）、错误。失败运行不推进水位。

### 5.4 数据库完整性

不加锁、不中止用户回合，但所有写入必须走现有 store / graph 公共方法：

- 每个数据库操作由 `SqliteMemoryStore._transaction()`（`BEGIN IMMEDIATE` + `COMMIT/ROLLBACK` + `RLock`）包住；跨多条 SQL 的实体合并 / 删除保持单事务。
- 正文写入继续走 store 的临时文件 + `os.replace`；不直接写 `content/` 文件。
- 模型工具不开放裸 SQL。节点 / 实体在并发下消失时，store 抛 `FileNotFoundError` / `ValueError`，工具原样报告给模型，由模型重新读取后决定，不自动重放整轮。
- 运行中主 Agent 可自由读写；维护任务自身单飞，避免两轮 Araya 互相覆盖 `/auto_index.md`、日志与图谱。
- 进程被取消时事务上下文回滚；状态中 `running` 在下次启动视为中断。

## 6. 内部维护工具

工具只存在 `ArayaMaintainer` 的内部工具表，不通过 `MemoryRealm.tools()` 暴露给普通回合。所有工具返回 JSON 字符串，错误统一 `{"status":"error","error":"..."}`。

| 工具 | 作用 |
|---|---|
| `araya_time` | 当前时间、`window_start`、`scan_ts`、上次成功维护时间 |
| `araya_changed_nodes` | 按 `window_start` / `since_ts` 列变更；支持 `scope`、`tags`、`include_entities`、`limit`、`offset`；返回 `truncated` |
| `araya_list_tree` | 列目录 / 子树概览 |
| `araya_read_file` | 读记忆文件正文（附件返回文字描述 / 元数据） |
| `araya_write_file` | 写 / 覆盖记忆文件；可带 `description`、`tags`；`/araya/` 路径强制不索引 |
| `araya_edit_file` | 精确文本替换 |
| `araya_delete_file` | 删除文件 / 目录（目录显式 `recursive`） |
| `araya_search_memory` | 复用 `MemorySearch` 检索 |
| `araya_set_tags` | 整组替换标签，`managed_by="araya"` |
| `araya_set_score` | 设置 `score_patch`，沿用范围校验 |
| `araya_graph_search` | 按名字 / 描述找实体 id |
| `araya_graph_list` | 分页列出实体 / 关系，输出带大小上限 |
| `araya_graph_neighbors` / `detail` / `entities_of` | 图谱查询 |
| `araya_graph_add` | 新建实体，`kb_refs` 同时建立 `from` 边 |
| `araya_graph_merge` | 合并重复实体（单事务重指关系，去重边 / 自环） |
| `araya_graph_delete` | 删除实体及其边 |
| `araya_relation_add` / `remove` / `list` | 关系增删查，参数必须用 `ent_...` id |

约束：

- 工具参数 id / 路径不做猜测；无效输入返回错误。
- 大输出截断并明确标记 `truncated`；提示模型用 `limit`/`offset` 或更窄 scope。
- `changed_nodes` 需增加可选 `offset` 参数（store 公共 API 向后兼容）；工具内部用 `limit+1` 判断 `truncated`。

## 7. 维护 Prompt 与文件格式

Prompt 放在 `liorium-memory` 的 Python 常量 / 资源中，不依赖 Faust 文件同步。内容按 AGENTS.md 写执行规则，不写能力介绍：

- 先读 `araya_time` / `araya_changed_nodes`；只处理本次窗口内变化及其直接关联实体 / 文件。
- 不重复做实体抽取；新写入内容由现有 `MemoryExtractor` 处理，本 Agent 负责补漏、合并、修剪和关联。
- 标签 / 权重 / 正文修改使用工具；改完不重复处理同一文件。
- 图谱合并前先确认两个 id 是同名 / 同义实体；合并后用邻居查询验证；删除前确认非来源关键实体。
- `/auto_index.md` 按固定格式覆盖写入；`/araya/log/<run_id>.md` 写操作日志；长期笔记写 `/araya/private_data/`。
- 没有必要时不改记忆；不得编造 id；失败的工具调用先重读再决定。

`/auto_index.md` 适配 Faust 格式，但排除 `/records`、`/diary`、`/araya` 下的文件：

```md
# Memory Index
### Last Updated: YYYY-MM-DD HH:MM:SS

## 整体概览
（200 字以内）

## 文件索引
### [类型]
| 路径 | 内容概括 | 类型 | 重要度 |
|---|---|---|---|
| /path.md | ... | ... | -0.10 ~ 0.10 |

## Tag 列表
| Tag | 含义 |
|---|---|

## 整理要点
（200 字以内，写给自己的注意事项）
```

## 8. 文件改动清单

| 文件 | 改动 |
|---|---|
| `packages/liorium-realm-base/src/liorium/realm_base/base.py` | `RealmContext` 新增 `chat_model_factory` / `chat_model`；更新 aux 注释 |
| `packages/liorium-agent/src/liorium/agent/realm/manager.py` | `RealmManager.configure` 接受 `chat_model_factory`；建 `RealmContext` 时注入 |
| `packages/liorium-agent/src/liorium/agent/agent.py` | 新增主模型工厂访问；启动 / `apply()` 刷新 `RealmManager` 的 `chat_model_factory` |
| `packages/liorium-memory/src/liorium/memory/config.py` | `maintenance_enabled: bool = False` |
| `packages/liorium-memory/src/liorium/memory/realm.py` | `requires = ("core",)`；启停 maintainer；on_turn hooks；始终注册 / 注销 `araya` execute 模块；启用时 prompt_fragment 追加一行 `araya` 控制说明 |
| `packages/liorium-memory/src/liorium/memory/araya/state.py` | state schema、默认值、原子更新 / 落盘（通过 `ctx.state`）、崩溃恢复 |
| `packages/liorium-memory/src/liorium/memory/araya/runner.py` | 空闲循环、单飞、pending 合并、水位推进、日志 / 状态迁移 |
| `packages/liorium-memory/src/liorium/memory/araya/loop.py` | 有界主模型工具循环、超时、异常处理 |
| `packages/liorium-memory/src/liorium/memory/araya/tools.py` | 内部维护工具集（store / graph / VFS 封装与输出上限） |
| `packages/liorium-memory/src/liorium/memory/araya/api.py` | `ArayaAPI` 方法白名单：`status/changes/runs/log/trigger/configure` |
| `packages/liorium-memory/src/liorium/memory/araya/prompt.py` | 维护系统 prompt、`/auto_index.md` 模板 |
| `packages/liorium-memory/src/liorium/memory/store.py` | `changed_nodes` 增加可选 `offset`，保持原返回类型 |
| `packages/liorium-cli/src/liorium/cli/setup.py` | `setup memory show` / `set maintenance on|off` |
| `docs/MEMORY.md`、`docs/API.md` | 记录 `ctx.chat_model`、`maintenance_enabled`、`araya` execute 模块和新路径 |

## 9. 测试计划

1. `packages/liorium-agent/tests/test_ctx_model.py`
   - `ctx.chat_model` 独立 ctx 为 `None`。
   - 每次访问调用工厂；`apply()` 换模型后刷新。
   - 确认走 `model_factory` 而非 `compact_model_factory`。
2. `packages/liorium-memory/tests/test_memory_config.py`
   - `maintenance_enabled` 默认 false、true 解析、非法类型拒绝。
3. `packages/liorium-memory/tests/test_araya_state.py`（新增）
   - 默认 state 初始化；`idle_minutes` 校验；崩溃遗留 `running` 恢复为 error。
   - 活跃用户回合不触发；空闲到期 + 变更触发；无变更推进水位且不调模型；同一空闲期不重复。
   - 手动触发不受空闲 / 无变更限制；运行中触发只合并一次；失败不推进水位。
   - 水位推进到 `scan_ts`，运行期间的新写入不会被吞。
   - 排除 `/araya/` 产物不触发维护。
4. `packages/liorium-memory/tests/test_araya_loop.py`（新增）
   - 用 `ScriptedChatModel`（带 tool_calls）验证：工具调用、工具结果回填、成功日志、超时 / 超步数失败、工具错误交给模型后继续。
   - 验证内部工具不进入 `realm.tools()`。
   - `/araya/log`、`/araya/private_data` 写为 `index=False`，`/auto_index.md` 正常索引。
5. `packages/liorium-memory/tests/test_araya_api.py`（新增）
   - `status`（启用 / 关闭）、`changes` 分页与排除规则、`runs`/`log`、`trigger` 关闭拒绝 / 运行中排队、`configure` 只接受 `idle_minutes`。
   - 通过 `ExecuteModuleRegistry` 验证模块注册 / 注销、未知方法拒绝。
6. `packages/liorium-memory/tests/test_araya_concurrency.py`（新增）
   - 并发写文件 / 改标签 / 合并实体时维护操作返回可读错误或成功，SQLite 完整性检查通过、无半事务。
7. `packages/liorium-cli/tests/test_cli_setup.py`
   - `setup memory show` 显示维护开关；`set maintenance on/off` 正确写 profile 并拒绝非法值。

验证命令（实施后按改动范围运行）：

```bash
uv run pytest packages/liorium-agent/tests/test_ctx_model.py \
  packages/liorium-memory/tests/test_memory_config.py \
  packages/liorium-memory/tests/test_araya_*.py \
  packages/liorium-cli/tests/test_cli_setup.py
```

## 10. 待确认假设（实现默认值）

以下不是用户已明确定义的选择，按默认值实现；如不同意可在实施前改：

- **A1**：`idle_minutes` 默认 `30.0`；只能通过 state / `araya.configure` 修改，profile 不提供第二入口。
- **A2**：单轮维护上限 `MAX_STEPS = 80`、超时 `15 分钟`；为常量，不加 profile 配置。超时 / 超步数计为失败，不推进水位。
- **A3**：启动时初始化 `last_user_activity_ts=now`，因此重启后长时间无用户回合也可能在空闲到期时触发；活跃用户回合期间不触发。
- **A4**：首次启用时 `watermark_ts=0`，首轮会看到库内全部历史节点；prompt 负责分页 / 缩小 scope。之后只跑增量。
- **A5**：空闲触发无变更时只推进水位到 `scan_ts`，不写运行日志；手动触发总会跑一轮。
- **A6**：失败后不自动重试；需下一次用户活动后的空闲期或手动触发。
- **A7**：`/araya/log` 和 `/araya/private_data` 不建索引；`/auto_index.md` 正常建索引；`/araya/` 下产物不参与“是否有变更”的判定。
- **A8**：不新增普通工具 `memory_maintain`；模型通过 `execute` 的 `araya` 模块控制。
- **A9**：维护工具的附件读取只返回文字元数据 / 描述，不把图片内联进内部循环；需要看图时由主 Agent 现有工具另行读取。
- **A12**：`/auto_index.md` 的“文件索引”排除 `/records`、`/diary`、`/araya` 下的文件；其余记忆文件全部纳入。
- **A13**：CLI 只提供开关，不提供 `idle_minutes` 命令行入口；`idle_minutes` 由 state 文件 / `araya.configure` 修改。
