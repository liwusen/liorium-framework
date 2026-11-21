# 后台 job + 通用 remove 协议

日期：2026-11-21  
状态：已实施并验证  
关联：`docs/design/execute-runner.md`、`docs/design/vfs-output-mw.md`、
`docs/plans/2026-11-21-execute-runner-bridge.md`

## 1. 目标

把后台执行和删除能力做成两套清晰、可组合的协议：

1. `execute` 永远只做前台执行，不再承担后台参数。
2. 新增 `job` 工具，只负责创建有限后台任务。
3. 新增 `wait_for_job`，只负责等待/查看结果，不负责取消。
4. 新增 `remove` 核心工具，同时作用于真实文件系统和 VFS。
5. 给 VFS 节点增加 `removable` / `remove_handler` 协议；所有有删除语义的
   投影节点通过该协议表达副作用。
6. `jobs://` 作为 job 的 VFS 控制面：
   - `remove jobs://<id>/process` 终止进程；
   - `remove jobs://<id>` 删除记录；
   - `remove jobs://<id>/stdin` 关闭 stdin。
7. 迁移 `memory` 与 `subagents` 已有的删除语义到 `remove` 协议。
8. 文档、测试、Windows smoke CI 同步更新。

## 2. 非目标

- named service、readiness probe、stdin 服务、服务重启、`session/persist/detached`
  生命周期。
- PTY、交互式终端、用户逐键输入。
- 后台任务跨 Agent 重启存活；job 只属于当前 Agent 生命周期。
- job 复用常驻 Shell / Python 会话。
- 不实现 OMP 的 `notify` 正则、流式管道 tap、job widget。
- 不把 `todo://todo.md`、trigger 文档、nimble 窗口强行改造成 `remove`；
  它们不是“文件节点删除”语义。
- 不 bump 包版本。

## 3. 决策记录

| # | 决策 |
|---|---|
| J1 | 第一版只做有限后台任务；named service 留到第二期。 |
| J2 | `execute` 只做前台；创建 job 的唯一入口是 `job`。 |
| J3 | `job` 永远使用独立进程，不复用常驻会话，不接受 `persistent` / `reset`。 |
| J4 | `job` 启用时自动附带 `wait_for_job` 并挂载 `jobs://`；`job` 不在子集时两者都不出现。 |
| J5 | `wait_for_job` 非消费式：完成通知和等待结果可以同时存在，不靠隐藏的 delivered 状态。 |
| J6 | job 默认 deadline 300s；`timeout=0` 表示不设 deadline；正数夹到 1..3600。 |
| J7 | job id 形如 `job_1`，每个 Agent 单调递增，不复用。 |
| J8 | 同时运行的 job 上限 8；超过直接报错，不排队。 |
| J9 | 终态 job 记录保留到 Agent 关闭或 `remove jobs://<id>`；最多保留 64 条终态记录，超限淘汰最旧的非运行记录。 |
| J10 | job 终态推送一条模型提醒（摘要 + `jobs://<id>` + artifact 引用，不内联全文），同时 `ctx.emit("job.terminal", ...)` 给宿主；提醒强度由 `reminder` 决定。 |
| J11 | `remove jobs://<id>/process` 只终止进程；记录保留并进入 `cancelled`/`failed`。 |
| J12 | `remove jobs://<id>` 只删除记录；运行中拒绝，要求先 remove process。 |
| J13 | `remove jobs://<id>/stdin` 关闭 stdin；进程继续。 |
| J14 | `write jobs://<id>/stdin` 原样写入，不自动补换行；空内容只写 0 字节，不再兼任 EOF。 |
| J15 | `remove(path, recursive=False, force=False)`；目录非空且无 handler 时必须显式 `recursive=True`；工作区外必须 `force=True`。 |
| J16 | `VfsNode.removable` 默认 `False`；`fs.write` 创建的普通可写节点自动置 `True`；投影/挂载节点必须显式开启。 |
| J17 | `remove_handler(node, recursive) -> (bool, msg)`；第二个参数用位置参数；支持 sync/async；`False` 拒绝且不删节点。 |
| J18 | `remove_handler` 是副作用权威：成功后可让投影节点自然消失；普通 concrete 节点由 `fs.remove` 负责从树里移除。 |
| J19 | 根节点、挂载根、只读节点永远不可 remove；真实文件系统默认只允许工作区内，工作区外必须 `force=True`，且仍拒绝 `/`、工作区根及其祖先。 |
| J20 | `memory` 迁移到 `remove`，删除 `memory_delete` 工具。 |
| J21 | `subagents` 的 `<name>` 目录迁移到 `remove`，删除 `removeSubagent` 工具；`stopSubagent` 保留。 |
| J22 | 迁移范围已确认 A：只迁移 `memory` / `subagents` / `jobs`；`todo`、`trigger`、`nimble`、`skills` 暂不迁移，保留现有语义。 |
| J23 | `job` 的模型侧描述从简；完整语法写 `agent://docs/core/JOBS.md`，`EXECUTE.md` 只留前台。 |
| J24 | 桥的 `vfs.remove` 同步支持 `recursive` 与 handler 结果。 |
| J25 | 新文件若使用 `asyncio.create_task`，加入架构守卫白名单，并在文件顶部说明生命周期归属。 |
| J26 | 桥的 `tool.call("execute")` 与 `tool.call("job")` 都拒绝，避免从被执行的代码递归创建任务。 |
| J27 | `job(..., reminder="auto_major"\|"environment")`；`auto_major` → `Bucket.MAJOR + Flag.AUTO`（空闲开回合、忙碌注入当前回合）；`environment` → `Bucket.ENVIRONMENT`（永不开回合）。默认 `auto_major`。 |
| J28 | `RealmContext.push` / `RealmHost.push` 增加 `auto: bool = False`；host 映射为 `Flag.AUTO`，只允许 `bucket="major"`。 |

## 4. 公开接口

### 4.1 `execute`

签名保持现状：

```python
async def execute(
    command: str,
    cwd: str = "",
    timeout: float | None = None,
    shell: str = "auto",
    language: str = "shell",
    persistent: bool = True,
    reset: bool = False,
) -> str
```

不新增任何后台参数。`job` 相关行为全部从 `execute` 移出。

### 4.2 `job`

```python
async def job(
    command: str,
    cwd: str = "",
    timeout: float | None = None,
    shell: str = "auto",
    language: str = "shell",
    reminder: str = "auto_major",
) -> str
```

校验与 `execute` 一致：空命令、非法 language、非法 shell、Python + 非 `auto`
全部直接报错。`cwd` 不存在报错。`reminder` 只接受 `auto_major` / `environment`，
其它值直接报错。

成功返回示例：

```text
[Job: job_3]
[Status: running]
[Timeout: 300s]
[Reminder: auto_major]
完成/失败/取消会按 reminder 通知；需要时用 wait_for_job("job_3")。
```

`timeout=0` 时显示 `[Timeout: none]`。

### 4.3 `wait_for_job`

```python
async def wait_for_job(job_id: str, timeout: float | None = None) -> str
```

- 默认等待 300s；`timeout=0` 只取当前快照，不阻塞。
- 正数夹到 1..3600。
- 超时返回当前快照，带 `[Status: running]` 与已产生的输出尾部，不抛错误。
- 终态返回与完成通知一致的摘要；完整输出通过 `jobs://` / artifact 读取。
- 未知或已删除 id 返回可读错误，不创建新记录。
- 非消费式：不影响后续 `jobs://` 读取或自动通知。

### 4.4 `remove`

```python
async def remove(path: str, recursive: bool = False, force: bool = False) -> str
```

- 裸路径 / `file://`：真实文件系统。
- `<scheme>://`：VFS。
- 成功：`已删除 {display}`；handler 返回非空 msg 时追加 `\n↳ {msg}`。
- 失败：直接报错，文案包含拒绝原因；不存在时返回 `不存在: {display}`。
- 真实路径默认必须位于 workspace 内；越界时必须 `force=True`。`force` 只用于真实文件系统；
  VFS 收到 `force=True` 直接报错，避免“看起来放宽了权限”。
- `force=True` 仍拒绝 `/`、workspace 根、workspace 祖先目录；不能靠 force 删根。
- `recursive=False` 时，非空真实目录、非空普通 VFS 目录拒绝；工作区外目录需要
  `force=True` 且（非空时）`recursive=True`。
- 有 `remove_handler` 的目录：handler 先执行，`recursive` 原样传入；handler
  返回 true 后不再要求 `recursive=True`。

### 4.5 `jobs://`

```text
jobs://
└── job_3/
    ├── overview.md   只读
    ├── output.md     只读，滚动尾部
    ├── stderr.md     只读，滚动尾部
    ├── stdin         可写；remove 关闭
    └── process       只读状态；remove 终止
```

- `overview.md`：id、状态、命令首行、language/shell、cwd、pid、deadline、
  exit code、耗时、artifact 引用。
- `output.md` / `stderr.md`：内存滚动尾部，默认 256 KiB；完整内容在终态时
  落到 `artifact://<id>`（超过 `max_output_chars` 才落）。
- `stdin`：写 handler 原样写 UTF-8 字节；运行中可写；终态写入报错；
  `remove` 关闭管道并返回 `stdin 已关闭`。
- `process`：read 返回 pid/状态；remove 调 `terminate_process` 并等待回收；
  进程已结束时幂等成功，返回 `进程已结束`。
- `remove jobs://<id>`：仅当 job 不在 `running` / `cancelling` 时允许；
  删除记录及其 VFS 投影，不删除 artifact。
- 任务运行中删除记录 → 拒绝：`任务仍在运行；先 remove jobs://<id>/process`。
- 删除终态记录时，所有阻塞中的 `wait_for_job` 立即收到“记录已删除”的可读结果，
  不永久挂起。
- `write jobs://<id>/stdin` 的 `drain()` 设 5s 上限；管道已满/进程不读时返回
  “stdin 不可写（缓冲区已满）”而不是卡住回合。

## 5. VFS remove 协议

### 5.1 节点字段

`liorium.vfs.node` 新增：

```python
RemoveHandler = Callable[
    ["VfsNode", bool],
    "tuple[bool, str] | Awaitable[tuple[bool, str]]",
]

removable: bool = False
remove_handler: RemoveHandler | None = None
```

- `remove_handler` 第二个参数是 `recursive`；用位置参数，避免 sync/async
  签名分裂。
- `has_remove_handler` 属性用于诊断。
- `removable=False` 时即使有 handler 也拒绝；handler 不是绕过 removable 的后门。

### 5.2 `VirtualFileSystem.remove`

```python
async def remove(self, path: str, *, recursive: bool = False) -> tuple[bool, str]
```

流程：

1. 归一化路径；根 → `VfsError("不能删除根")`。
2. 解析节点，穿透挂载；找不到返回 `(False, "不存在")`。
3. `readonly` / 挂载根 → 拒绝。
4. `removable=False` → 拒绝（带节点描述）。
5. 有 `remove_handler`：
   - 调用 handler，awaitable 时 await；
   - 返回值必须是 `(bool, str)`，否则 `VfsError("remove_handler 返回值非法")`；
   - `False` → 不修改任何东西，返回 `(False, msg)`。
6. 无 handler：
   - 目录有子节点且 `not recursive` → 拒绝；
   - 目录递归删除时，逐个检查子节点 `removable`；任一不可删则整体拒绝；
   - 删除 concrete 节点。
7. 有 handler 且成功：若节点是 concrete（在 parent.children 里），由 VFS 移除；
   若是 lazy/projection，handler 负责让 truth source 消失，VFS 只返回成功。

`fs.remove` 保持无 handler 的普通节点删除能力；旧调用方更新为新返回类型。
`vfs.mounts` 的挂载根一律 `removable=False`。

### 5.3 默认值

- `VfsNode.removable = False`。
- `fs.write` 创建/替换的普通节点：`removable=True`。
- `fs.mkdir` 创建的普通目录：`removable=True`，但非空仍要求 recursive。
- realm 投影节点：只有明确实现删除语义的才设 `removable=True` + handler。
- 文档、技能、trigger 说明等只读节点：保持 false。

## 6. Job 运行时

### 6.1 组件

新增 `liorium.core_tool.jobs`：

```text
jobs/
├── __init__.py
├── models.py      JobState / JobRecord / JobSpec / JobSnapshot
├── manager.py     JobManager：创建、查询、等待、终止、删除、aclose
├── process.py     ShellJobProcess / PythonJobProcess
├── vfs.py         jobs:// 投影与 remove/write handlers
└── tools.py       job / wait_for_job 工具
```

`ToolRuntime` 持有 `JobManager`，生命周期与 `ToolRuntime.aclose()` 一致。
`CoreToolRealm` 只负责把 `JobManager` 暴露成工具和 VFS，不自己保存 job 状态。
`CoreToolRealm` 在构造 `ToolRuntime` 时注入 `job_notifier` 回调：负责按
`reminder` 调 `ctx.push`，并 `ctx.emit("job.terminal", ...)`。`JobManager` 不 import
realm，避免 core-tool 依赖 agent。

### 6.2 进程模型

- Shell job：`shell_plan(..., persistent=False)` → 一条命令一个子进程；
  `stdin=PIPE`、`stdout=PIPE`、`stderr=PIPE`；Windows `CREATE_NEW_PROCESS_GROUP`，
  POSIX `start_new_session=True`。
- Python job：独立 `PythonSessionRunner` 内核；控制通道仍走回环 TCP；
  新增 `LIORIUM_PYTHON_KEEP_STDIN=1`，让内核保留 stdin 管道给用户代码
  （控制帧走 TCP，不与 stdin 冲突）。只提交一个 cell，结束后关闭内核。
- 两者都使用 `terminate_process()` 的进程树终止；取消前先尝试：
  - Shell：POSIX `SIGTERM` 到进程组，Windows `taskkill /T`；宽限 2s 后强杀。
  - Python：先发 `interrupt` 帧，2s 后强杀内核。
- `Execution.cancel()` 的现有实现只取消 asyncio task，必须改为调用
  runner/process 的终止路径；清理阶段用 `asyncio.shield`。
- `ExecResult` 新增 `cancelled: bool = False`；取消返回正常结果，
  `returncode=130`（Windows 可用 1，但状态字段是权威）。

### 6.3 状态机

```text
starting -> running -> completed
                    -> failed
                    -> timed_out
                    -> cancelling -> cancelled
```

- `cancelling` 是中间态；重复 remove process 幂等。
- 终态不可回到 running。
- `remove jobs://<id>` 只能删终态记录。
- `wait_for_job` 在 `cancelling` 时返回快照，不把它当终态。

### 6.4 输出与 artifact

- 每个流维护 256 KiB 滚动尾部，供 `jobs://.../output.md` 实时读取；
  生产泵持续读取，避免子进程因 stdout 管道满而阻塞。
- 终态时如果总输出超过 `runtime.max_output_chars`，调用
  `runtime.artifacts.put(full_text, tool_name="job")`，overview 与通知带
  `artifact://<id>`。
- 不把完整输出塞进 `ContextItem`。
- 完成通知模板：

```text
job_3 已完成（exit 0，12.4s）。
输出：jobs://job_3/output.md
完整输出：artifact://shell_7
```

失败/超时/取消使用对应状态与原因；超时追加 deadline。

### 6.5 通知与等待

- `JobManager` 在首次进入终态时调用 `CoreToolRealm` 注入的通知回调：
  - `reminder="auto_major"` → `ctx.push(text, bucket="major", auto=True, origin="job:<id>")`。
    这是 `Bucket.MAJOR + Flag.AUTO`：Agent 空闲就开回合；忙碌就注入当前回合的安全点，
    不排队等下一个回合。
  - `reminder="environment"` → `ctx.push(text, bucket="environment", origin="job:<id>")`。
    永不开回合；回合开始时搭车，回合中按 `env_interval` 节流投递。
- 同时 `ctx.emit("job.terminal", {...})` 发一帧宿主事件，给 CLI/UI 用；事件不包含全文。
- `RealmContext.push` / `RealmHost.push` 增加 `auto: bool = False`；host 侧转成
  `Flag.AUTO`，并拒绝 `auto=True` + 非 `major`。
- 通知文本只有摘要；完整输出走 `jobs://` / artifact。
- `wait_for_job` 不消费通知；重复读取安全。通知和 wait 可能都返回同一结果，这是
  有意的：通知负责唤醒，wait 负责同步取数。
- Agent 关闭：`JobManager.aclose()` 先终止运行中的进程，等待回收，再清记录；
  不把 job 记录写进 checkpoint。

### 6.6 并发与回收

- 每个 Agent 最多 8 个 running job；超过在 `job` 工具入口直接报错。
- 终态记录最多 64 条；超限淘汰最旧的非 running 记录（等价于自动 `remove` 终态记录，
  但不产生额外通知）。
- Agent 关闭时全部终止；测试检查无 `ps_agent.ps1` / `python_runner.py` 孤儿。

## 7. Realm 迁移

### 7.1 `memory`

- `_node_for`：文件和目录节点设 `removable=True`、`remove_handler=self._remove_node`。
- `_remove_node(node, recursive)`：
  - 根/挂载根拒绝；
  - 目录且 `not recursive` → `(False, "目录删除需要 recursive=True")`；
  - 调 `self.delete(path, recursive=recursive)`；
  - 成功 `(True, f"已删除记忆 {path}")`；异常 `(False, str(exc))`。
- 删除 `memory_delete` 工具及其 prompt 提及；`memory_tag` / `memory_score` 保留。
- `memories://` 的根保持不可删；删除挂载点走 realm disable。

### 7.2 `subagents`

- `_mount_child` 的 `<name>` 节点设 `removable=True`，
  `remove_handler` 调 `remove_child(name)`；`remove_child` 现在返回 JSON，
  handler 负责把它转成 `(bool, msg)`，不把 JSON 直接当回执。
- 删除 `removeSubagent` 工具；`stopSubagent` 保留。
- `remove subagents://<name>` 成功返回 handler 的 msg；失败 `(False, msg)`。
- 运行中的子代理：handler 先取消并等收尾，再删目录；失败返回 false，
  记录保留（沿用 `remove_child` 现有语义）。
- 旧 `removeSubagent` 从 CLI / 文档 / 测试中删除；`stopSubagent` 不变。

### 7.3 明确不迁移

| realm | 原因 |
|---|---|
| `todo` | `todo://todo.md` 是单文件；删除文件等于清空全部待办，不能替代 `todo.remove(id)`。保留 `todo.remove`，`todo.md` 设 `removable=False`。 |
| `trigger` | 触发器是工具/状态，不是节点；`trigger_remove` 保留。 |
| `nimble` | 关窗涉及页面通知、用户唤醒、窗口生命周期；不能只删节点。保留现有 close 语义。 |
| `skills` | 只读挂载；删除由宿主管理。 |
| `mcp` | 无 VFS 挂载。 |

## 8. 文档

- `packages/liorium-core-tool/src/liorium/core_tool/docs/JOBS.md`：job 生命周期、
  `jobs://`、stdin/process/record 删除语义、wait、超时、输出。
- `EXECUTE.md`：移除后台提及，声明只做前台；链接 `JOBS.md`。
- `BRIDGE.md`：`vfs.remove(path, recursive)` 与新返回。
- `docs/API.md`：`remove`、`job`、`wait_for_job`、`ToolRuntime.jobs`、
  `VfsNode.removable`/`remove_handler`、`fs.remove` 新签名。
- `docs/design/execute-runner.md`：去掉“后台以后接”一句，改为指向本计划。
- `docs/design/vfs-output-mw.md`：补 remove 协议与 `removable`。
- `packages/liorium-core-tool/README.md`、`packages/liorium-vfs/README.md`：
  工具列表与节点协议。
- `packages/liorium-core-tool-realm/src/liorium/core_tool_realm/realm.py`：
  prompt 提及 `job` / `wait_for_job` / `remove`，docs 挂载加 `JOBS.md`。

## 9. 代码改动清单

| 路径 | 改动 |
|---|---|
| `packages/liorium-vfs/src/liorium/vfs/node.py` | `removable`、`remove_handler`、`has_remove_handler` |
| `packages/liorium-vfs/src/liorium/vfs/fs.py` | `remove(..., recursive)` 协议、挂载根/只读/递归检查 |
| `packages/liorium-vfs/src/liorium/vfs/__init__.py` | 导出新类型 |
| `packages/liorium-core-tool/src/liorium/core_tool/remove.py` | 新 `remove` 工具 |
| `packages/liorium-core-tool/src/liorium/core_tool/jobs/*` | 新 JobManager / VFS / 工具 |
| `packages/liorium-core-tool/src/liorium/core_tool/runner/models.py` | `cancelled`、取消契约 |
| `packages/liorium-core-tool/src/liorium/core_tool/runner/one_shot.py` | stdin、增量输出、取消清理（或由 jobs/process 复用） |
| `packages/liorium-core-tool/src/liorium/core_tool/runner/python_session.py` | 可保留 stdin 的 job 模式 |
| `packages/liorium-core-tool/src/liorium/core_tool/runner/python_runner.py` | `LIORIUM_PYTHON_KEEP_STDIN` |
| `packages/liorium-core-tool/src/liorium/core_tool/runtime.py` | `JobManager` 懒建、`job_notifier`、`remove` 包装、`aclose` |
| `packages/liorium-core-tool/src/liorium/core_tool/tools.py` | `CORE_TOOL_NAMES` 加 `job` / `remove`；`wait_for_job` 由 `job` 派生 |
| `packages/liorium-core-tool/src/liorium/core_tool/bridge/service.py` | `vfs.remove` 支持 recursive/结果 |
| `packages/liorium-core-tool/src/liorium/core_tool/bridge/client/liorium_bridge.py` | CLI `vfs remove --recursive` |
| `packages/liorium-core-tool-realm/src/liorium/core_tool_realm/realm.py` | `/jobs` 挂载、通知回调、prompt、docs |
| `packages/liorium-realm-base/src/liorium/realm_base/base.py` | `RealmContext.push` / `RealmHost.push` 增加 `auto` |
| `packages/liorium-agent/src/liorium/agent/realm/host.py` | `auto=True` → `Flag.AUTO`，校验 bucket |
| `packages/liorium-memory/src/liorium/memory/realm.py` | memory 节点 removable/handler |
| `packages/liorium-memory/src/liorium/memory/tools.py` | 删除 `memory_delete` |
| `packages/liorium-agent/src/liorium/agent/realm/subagent.py` | 子代理节点 removable/handler；删 `removeSubagent` |
| `packages/liorium-todo-realm/src/liorium/todo_realm/realm.py` | `todo.md` 显式 `removable=False` |
| `tests/test_architecture.py` | 新 `create_task` 文件白名单 |
| `packages/liorium-cli/tests/test_cli_agent.py` | 子代理/核心工具名期望更新 |
| `packages/liorium-cli/README.md`、`docs/API.md`、`docs/ARCHITECTURE.md`、`docs/GUIDE.md`、`docs/EXTENDING.md`、`docs/design/subagent*.md` | 删除旧工具名，补 `job` / `wait_for_job` / `remove` / `jobs://` |

## 10. 测试

### VFS

- `removable=False` 拒绝；有 handler 但不可删仍拒绝。
- handler 返回 `(False, msg)`：节点、父目录、truth source 都不变。
- handler 返回 `(True, msg)`：concrete 节点消失；lazy 投影由 handler 消失。
- 非空目录 `recursive=False` 拒绝；`recursive=True` 删除；子节点不可删时整体拒绝。
- 根、挂载根、只读节点拒绝。
- `fs.write` 创建的节点可删；`fs.mkdir` 空目录可删。
- 旧 `fs.remove(path) is True` 测试更新为新返回类型。

### remove 工具

- 真实文件删除；真实空目录；非空目录需 recursive；symlink 只删链接。
- 拒绝根、工作区根、只读 VFS、未知 scheme。
- VFS 成功/拒绝/ACK 文案。
- bridge `vfs.remove` 与 CLI。

### job

- shell job 创建、立即返回、输出、退出码、完成通知。
- Python job：`input()` 读 stdin、top-level await、异常、独立进程无前台状态。
- `write jobs://<id>/stdin` 原样写入；remove stdin 后进程继续；终态写入报错。
- `remove jobs://<id>/process`：Shell/Python、超时、重复删除幂等。
- 运行中 `remove jobs://<id>` 拒绝；终态删除成功；删除后 `wait_for_job` 报不存在。
- timeout：`timeout=0` 不杀；正数杀掉；Windows/POSIX 进程树。
- 并发上限、终态记录上限、Agent close 清理。
- 完成通知只发一次；wait 非消费。
- `reminder="auto_major"`：idle 开回合；busy 注入当前回合 context（不排队）。
- `reminder="environment"`：不开回合；下一回合开始/安全点按 env_interval 投递。
- `job.terminal` 宿主事件包含 id/status/exit/duration/artifact，不含全文。
- `RealmContext.push(auto=True)` 只接受 major；非法组合报错。
- 输出阈值落 artifact；overview 引用正确。

### realm

- memory：`remove memories://a.md`、目录 recursive、拒绝根、`memory_delete` 不再存在。
- subagents：`remove subagents://name` 删除目录；运行中先取消；`removeSubagent` 不再存在。
- todo/trigger/nimble/skills 保持原语义；`todo.md` remove 被拒。
- 架构测试：新 job 文件在 `create_task` 白名单，且文件头说明生命周期。

### CI

- Ubuntu 全量。
- Windows smoke：core-tool + vfs + agent + memory + subagents 相关测试。

## 11. 验收

1. `execute` 无 job 参数；`job` 能创建 Shell/Python 后台任务并立即返回。
2. `wait_for_job` 可取快照、等待、超时；完成通知自动注入。
3. `jobs://` 可读 overview/output/stderr、写 stdin、remove stdin/process/record。
4. `remove` 对真实文件和 VFS 生效；handler 拒绝时不产生任何副作用。
5. memory 与 subagents 的删除全部走 `remove`，旧工具删除。
6. 取消/超时/Agent close 无孤儿进程。
7. 文档与 API 同步；全量测试通过；Windows smoke 通过。

## 12. 风险与待确认

- **迁移范围**：todo/trigger/nimble 是否也要在第一版接入 `remove`？本草案默认不接，
  因为它们是“业务动作”而不是“节点删除”。
- **运行中删记录**：本草案默认拒绝；如果希望一条 `remove jobs://<id>` 自动先杀进程
  再删记录，需要改 J12。
- **强提醒的默认值**：默认 `auto_major` 会产生非用户触发的模型回合；如果担心
  token 成本，可把默认改成 `environment`，或让调用方显式选择。
- **Python job stdin**：需要给 `python_runner.py` 增加保留 stdin 的模式；如果不想改内核，
  Python job 只能不支持 stdin，这与 J13 冲突。
- **终态记录淘汰**：64 条是默认值；如果希望保留全部到 Agent 关闭，需要去掉淘汰。
- **`remove` 真实目录**：`force=True` + `recursive=True` 是强危险操作；当前无权限
  系统，只能靠工作区边界、根/祖先保护，不能提供沙箱。
