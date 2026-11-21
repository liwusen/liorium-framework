# execute 常驻会话 + Runner 抽象 + 环回桥

日期：2026-11-21
状态：已评审，待实施
关联：`docs/design/vfs-output-mw.md` §3（旧签名，将被本计划修正）

## 1. 目标

把 `execute` 从“一次调用一个子进程”升级为：

1. **Runner 抽象**：执行单元 + 可等待句柄，为后台任务/流式输出预留扩展点（本次不实现）。
2. **常驻 Shell**：同一 Agent 内复用 shell 进程，变量 / `export` / `cd` 跨调用保留。
3. **常驻 Python**：REPL 语义的内核，命名空间 / 导入跨调用保留，支持 top-level `await`。
4. **环回桥**：子进程可以程序化调用当前 Agent 的工具、VFS、artifacts 与只读 harness 信息。
5. **文档**：`agent://docs/core/EXECUTE.md` 与 `BRIDGE.md`，并修正过时的设计文档。

## 2. 非目标

- 后台任务 registry / 输出流式 / `proc://`。
- PTY、交互式命令、stdin 输入。
- 具名多会话、空闲超时、内存上限。
- `inject` / `push` / `completion` / 子代理管理 API。
- 递归调用 `execute`（桥内明确拒绝）。
- 版本号 bump（发布流程统一处理）。

## 3. 决策记录

| # | 决策 |
|---|---|
| Q1 | 持久化作用域 = Agent 生命周期内的常驻进程；重启丢失。新增 `reset` 重建。 |
| Q2 | `execute` **默认常驻**；旧调用语义改变。 |
| Q3 | 保留 `persistent: bool = True` 逃生口；`persistent=False` 走一次性。 |
| Q4 | 会话归每个 Agent 的 `ToolRuntime`；子代理独立；`aclose()` 销毁。 |
| Q5 | 超时照抄 OMP：Shell 杀进程树 + 销毁会话；Python 先中断，5s 不响应再杀内核。 |
| Q6 | Python cell = 完整 REPL：最后表达式回显、top-level await、异常 → traceback + `[exit code: 1]` 且内核存活。 |
| Q7 | Windows 常驻 Shell 默认 PowerShell；显式 `shell="cmd"` 使用 cmd 规则。 |
| Q8 | 桥传输 = `127.0.0.1:0` TCP + bearer token + JSON。 |
| Q9 | 桥可调当前 Agent 可见的全部工具；直调原始实现；结果原样返回；禁止递归 `execute`。 |
| Q10 | VFS API 为低层直通：stat/exists/list/find/tree/read_text/read_bytes/write_text/edit_text/mkdir/remove；只收 `scheme://`。 |
| Q11 | 额外 harness 能力 = artifacts / info / log+emit / usage+status；其余不进 v1。 |
| Q12 | Runner = `submit(req) -> Execution` + `wait/cancel`；后台/流式以后挂在 Execution 上。 |
| Q13 | 新增 `HarnessPort`，`RealmContext.harness` 注入；agent 侧实现。 |
| Q14 | 解释器 OMP 式解析；纯 stdlib 客户端经 `PYTHONPATH` / `PATH` 注入。 |
| Q15 | 用户代码 stdin 恒为 EOF/NUL；控制通道私有；不支持交互。 |
| Q16 | 结果首行保持 `[Shell: ...]`；Python 用 `[Python: ...]`；仅状态变化时加 `[Session: ...]`。 |
| Q17 | Runner 与桥放 `liorium-core-tool`，模块不 import langchain。 |
| Q18 | 严格签名；`python+shell`、`reset+persistent=False` 直接报错；`reset` 后照常执行。 |
| Q19 | 桥服务器随 `ToolRuntime` 懒启动，`aclose()` 统一关闭。 |
| Q20 | 一次性 Python 也走 runner（一个 cell 后退出）。 |
| Q21 | artifacts 只给 get/summary/exists/put；不扩展 `ArtifactStore` 协议。 |
| Q22 | Shell CLI = 通用 `rpc` + tool/vfs/artifacts/harness 便捷子命令。 |
| Q23 | 线上格式 = `POST /rpc` + `{method, params}` / `{ok, result|error}`。 |
| Q24 | Shell 的 `cd` 永久保留；Python 每次 cell 重置到 cwd/workspace。 |
| Q25 | 每个 language 最多一个会话；换 shell 即重建。 |
| Q26 | 不做空闲过期/内存上限。 |
| Q27 | CI 增加 Windows smoke job（core-tool + harness port）。 |
| Q28 | 新 design doc + API.md + README + 修正 `vfs-output-mw.md` §3；不改版本号。 |
| Q29 | `HarnessPort` 定义在 `liorium.core.ports`。 |
| Q30 | execute docstring 加紧凑桥说明；完整文档在 `agent://docs/core/`。 |
| Q31 | 文档挂载 = `agent://docs/core/EXECUTE.md` / `BRIDGE.md`。 |
| Q32 | 删除 `ProcessRunner` / `ToolRuntime.process_runner`，换成 `RunnerFactory`。 |
| Q33 | 验收 = 第 8 节 8 项全部完成。 |

## 4. 架构

### 4.1 Runner

```
RunnerSpec(language, shell, cwd, env, persistent, workspace_root, bridge)
ExecRequest(code, cwd, timeout, env, stdin=None)
ExecResult(returncode, stdout, stderr, duration, session_state)
Execution: await wait(timeout=None) -> ExecResult; cancel(reason)
Runner:    submit(req) -> Execution; reset(); aclose(); alive
RunnerFactory: create(spec) -> Runner
RunnerPool: per ToolRuntime，key = language；持有 shell 绑定与当前 Runner
```

- `OneShotRunner`：由现有 `DefaultProcessRunner` 逻辑搬入，`persistent=False` 使用。
- `ShellSessionRunner`：常驻 shell，直接由宿主管理管道。
- `PythonSessionRunner`：常驻内核，NDJSON 控制帧。
- `RunnerPool.run(...)` 是 `submit + wait` 的糖；后台任务以后直接使用 `submit` 返回的 `Execution`。

`ToolRuntime` 新增：

```
runner_factory: RunnerFactory | None = None
harness: HarnessPort | None = None
runner_pool: RunnerPool        # 懒建
bridge: BridgeServer           # 懒建
async def aclose() -> None     # 先杀会话，再关桥、删临时目录
```

删除：`ProcessRunner` 协议、`ToolRuntime.process_runner`、`ToolRuntime.run_process`。

### 4.2 Shell 会话协议

- 启动：Windows 默认 `powershell.exe -NoLogo -NoProfile -NonInteractive -Command -`；`shell="cmd"` 用 `cmd.exe /Q /D /K`；POSIX 用 `sh`。
- 每条命令追加唯一 marker（随机 nonce），从 stdout 读至 marker，取退出码：
  - POSIX：`printf '\n__LIORIUM_<nonce>__ %s\n' "$?"`
  - cmd：`echo __LIORIUM_<nonce>__ %ERRORLEVEL%`
  - PowerShell：`Write-Output "__LIORIUM_<nonce>__ <code>"`，退出码取 `$LASTEXITCODE`，否则按 `$?`。
- `cmd` 多行命令直接拒绝（沿用现有文案）；PowerShell 多行原样发送。
- 会话启动时统一 UTF-8：cmd `chcp 65001`，PowerShell 设置 `Console.InputEncoding/OutputEncoding`。
- `cwd` 参数：本次命令前永久切换（与手动 `cd` 等价）。
- 超时：`taskkill /T /F`（Windows）/ `os.killpg`（POSIX），会话标记 `lost`，下次重建。
- 进程死亡：读走剩余输出，返回 `[Session: lost]`，下次重建。
- 后台子进程继续写 stdout 的内容可能串到下一条结果；文档明确“不要用 execute 启后台服务”。

### 4.3 Python 内核协议

- 启动：解析出的解释器 + `-u` + `python_runner.py`，`PYTHONPATH` 指向客户端目录。
- 启动时 runner 把控制 fd `dup` 到私有描述符，fd 0 指向 NUL，fd 1/2 导向带读线程的管道；读线程把用户输出打成 `stdout`/`stderr` 帧，控制帧独占私有 fd，用户输出不会污染协议。
- 帧：`ready` / `started` / `stdout` / `stderr` / `result` / `done`；host → runner：`{id, code, cwd, env}`、`interrupt`、`exit`。
- cell 执行：
  - `ast.parse(..., "exec")`，带 `PyCF_ALLOW_TOP_LEVEL_AWAIT`；常驻 asyncio loop。
  - 最后一条表达式转换后 `repr()` 回显。
  - 每次 cell 前 `os.chdir(cwd or workspace)` 且把 cwd 放到 `sys.path[0]`。
  - 异常捕获为 traceback → `stderr`，`status=error` → `[exit code: 1]`，内核继续。
- 超时：发 `interrupt` 帧（`_thread.interrupt_main()`）；5s 内无 `done` → 杀进程并标记 `lost`。
- `reset`：杀进程并重建（不做 in-process 清命名空间）。
- 一次性 Python：起 runner → 一个 cell → `exit`，不缓存。

### 4.4 解释器解析

顺序：`LIORIUM_PYTHON` → `VIRTUAL_ENV` → `CONDA_PREFIX` → `<cwd>/.venv` → `<cwd>/venv` → `sys.executable` → PATH `python` / `python3`。每个候选 `-c "import sys; sys.exit(0)"` 探测；按 `(cwd, explicit)` 缓存。常驻内核的解释器在创建时固定，换 venv 需 `reset=True`。

### 4.5 HarnessPort

`liorium/core/ports.py`：

```
@dataclass(frozen=True, slots=True)
class ToolDescriptor:
    name: str
    description: str
    schema: Mapping[str, Any]

class HarnessPort(Protocol):
    def info() -> Mapping[str, Any]
    def list_tools() -> Sequence[ToolDescriptor]
    async def invoke_tool(name, args) -> Any
    def emit(name, data) -> None
    async def usage() -> Mapping[str, Any]
    def status() -> Mapping[str, Any]
```

- `AgentHarnessPort(agent, realm_id)` 在 `liorium-agent` 实现。
- `Agent` 在 `_prepare_runtime` 保存**过滤后**的原始工具表 `_raw_tools`；`invoke_tool` 只查这张表，保证子代理 `toolsets` 不被桥绕过。
- `execute` 在 `invoke_tool` 里直接拒绝。
- `RealmManager` 新增 `harness_factory`，构造 `RealmContext(harness=...)`；`TreeRealmContext._FORBIDDEN` 加 `harness`。
- `info` 字段：`agent_id`、`thread_id`、`turn_id`、`workspace_root`、`model`、`api_format`、`realms`、`bridge_version`。
- `usage` / `status` 用 `dataclasses.asdict` + tuple→list + Path→str 序列化。

### 4.6 环回桥

- `ToolRuntime` 懒启动 `ThreadingHTTPServer`（daemon thread，绑 `127.0.0.1:0`，`ProxyHandler({})` 客户端）。
- token：`secrets.token_urlsafe(32)`，仅经 env 传给子进程。
- 注入 env：
  - `LIORIUM_BRIDGE_URL` / `LIORIUM_BRIDGE_TOKEN` / `LIORIUM_BRIDGE_SESSION`
  - `PYTHONPATH=<client_dir>[:...]`
  - `PATH=<launcher_dir>[:...]`
- 线协议：`POST /rpc`，`Authorization: Bearer`，`{method, params}` → `{ok, result|error}`；请求/响应各 16 MiB；单次 300s。
- 方法：
  - `tool.list` / `tool.call`
  - `vfs.stat|exists|list|find|tree|read_text|read_bytes|write_text|edit_text|mkdir|remove`
  - `artifacts.get|summary|exists|put`
  - `harness.info|log|emit|usage|status`
- 线程安全：handler 线程统一 `asyncio.run_coroutine_threadsafe` 到宿主 loop；同步方法用 `loop.call_soon_threadsafe`。
- 关闭：`aclose()` 先杀 Runner 会话，再 `server.shutdown()`、`server_close()`、join、删临时目录；幂等。

### 4.7 客户端

- `liorium_bridge.py`：纯标准库；`BridgeError`、同步 `Client`、`tool`/`vfs`/`harness` 代理。
- Python 内核 prelude 注入 async 代理：`await tool.read({...})`、`await vfs.read_text("agent://x")`、`await harness.info()`。
- Shell CLI：
  `liorium-bridge rpc|tool|vfs|artifacts|harness ...`；文本默认纯输出，`--json` 输出完整响应；错误进 stderr，退出码非 0。
- 启动器由 `ToolRuntime` 生成到临时目录（POSIX shell 脚本 / Windows `.cmd`），用绝对解释器路径。

### 4.8 文档挂载

`CoreToolRealm` 持有只读 `VirtualFileSystem`，`mounts()` 返回：

```
{"/docs/core": VfsMount(prefix="/docs/core", vfs=self._docs_vfs, readonly=True, description="核心工具文档")}
```

文档文件：`packages/liorium-core-tool/src/liorium/core_tool/docs/EXECUTE.md`、`BRIDGE.md`，用 `importlib.resources` 读取。

## 5. 文件改动

| 文件 | 改动 |
|---|---|
| `packages/liorium-core-tool/src/liorium/core_tool/runner/`（新） | `types.py` / `one_shot.py` / `shell_session.py` / `python_session.py` / `python_runner.py` / `pool.py` / `python_resolve.py` |
| `packages/liorium-core-tool/src/liorium/core_tool/bridge/`（新） | `server.py` / `service.py` / `client/liorium_bridge.py` / `launcher.py` |
| `.../core_tool/execute.py` | 只留工具外壳；`shell_plan` 移入 runner；删除 `DefaultProcessRunner` |
| `.../core_tool/runtime.py` | 加 `harness` / `runner_factory` / `runner_pool` / `bridge` / `aclose()`；删 `process_runner` / `run_process` |
| `.../core_tool/tools.py` | 不变（仍按名字装配） |
| `.../core_tool/docs/EXECUTE.md`、`BRIDGE.md`（新） | 随包文档 |
| `packages/liorium-core-tool-realm/.../realm.py` | 保存 runtime；`on_stop` 调 `aclose()`；`mounts()` 挂 docs |
| `packages/liorium-core/src/liorium/core/ports.py` | 加 `HarnessPort` / `ToolDescriptor`；删 `ProcessRunner` |
| `packages/liorium-realm-base/.../base.py` | `RealmContext.harness`；`TreeRealmContext` 禁用 `harness` |
| `packages/liorium-agent/.../agent.py` | `_raw_tools`；`_make_harness_port`；`harness_factory` 传给 `RealmManager` |
| `packages/liorium-agent/.../realm/harness_port.py`（新） | `AgentHarnessPort` |
| `packages/liorium-agent/.../realm/manager.py` | `harness_factory` + 注入 |
| `docs/design/execute-runner.md`（新） | 冻结行为 |
| `docs/API.md`、`docs/GUIDE.md`、`packages/liorium-core-tool/README.md` | 更新端口/签名 |
| `docs/design/vfs-output-mw.md` §3 | 删除过时签名，指向新文档 |
| `.github/workflows/ci.yml` | Windows smoke job |

## 6. 结果文本

```
[Shell: powershell.exe -NoLogo -NoProfile -Command -]   # 或 [Python: C:\...\python.exe]
[Session: new|reset|restarted|lost]                      # 仅非 reused 时出现
...stdout...
[stderr]
...
[exit code: N]
```

`reused` 不输出。`exit code` 仅在非零时输出；Python 异常视为 1。

## 7. 测试

- `packages/liorium-core-tool/tests/test_execute.py`：现有用例按新默认更新；新增持久化/重置/一次性/Python/cwd/超时/多行/会话丢失。
- `packages/liorium-core-tool/tests/test_runner.py`（新）：RunnerPool、OneShotRunner、Execution、shell 选择、解释器解析。
- `packages/liorium-core-tool/tests/test_bridge.py`（新）：tool/vfs/artifacts/harness；token 拒绝；递归拒绝；CLI；清理。
- `packages/liorium-core-tool-realm/tests/`：docs 挂载；`on_stop` 调用 `aclose`。
- `packages/liorium-agent/tests/test_harness_port.py`（新）：过滤后的工具表、info、emit、usage/status、TreeRealmContext 禁用。
- Windows 专属用例 `skipif(os.name != "nt")`；Ubuntu CI 跑 POSIX `sh` / Python / bridge。
- Windows smoke job：`uv sync --all-packages` + core-tool tests + harness port tests。

## 8. 验收

1. `execute` 默认常驻，`persistent=False` 一次性，`reset` 只重建所选 language；`language="python"` 全链路可用。
2. Shell：变量/`export`/`cd` 跨调用保留；PowerShell 多行可用；`cmd` 多行拒绝；POSIX `sh` 同语义。
3. Python：命名空间/导入保留；表达式回显；top-level await；异常 → traceback + `[exit code: 1]` 且内核存活；一次性 Python 也走 runner。
4. 超时：Shell 杀进程树并销毁会话；Python 先中断，5s 不响应再杀。
5. 桥：`tool.*` / `vfs.*` / `artifacts.*` / `harness.*`；token + 回环 + 16 MiB；Python 预置对象 + Shell CLI。
6. 生命周期：`ToolRuntime.aclose()` 关会话/服务器/临时目录；`CoreToolRealm.on_stop` 接入；无孤儿进程与监听端口。
7. 文档：design doc、API.md、README、`vfs-output-mw.md` §3；`agent://docs/core/EXECUTE.md` 与 `BRIDGE.md`。
8. 测试：Ubuntu 全量通过；Windows smoke job；现有 `test_execute.py` 按新默认更新；桥/会话/超时/恢复各有回归。

## 9. 实施顺序

1. Runner 类型 + `OneShotRunner` + `RunnerPool` + 删除 `ProcessRunner`；现有 `execute` 切到 pool（仍一次性）→ 跑通现有测试。
2. Shell 会话 + 持久化/cwd/超时/reset 测试。
3. Python runner + 解释器解析 + REPL/await/异常/一次性测试。
4. `HarnessPort` + `AgentHarnessPort` + `_raw_tools` + RealmManager 注入 + 测试。
5. 桥服务器 + 客户端 + CLI + 安全边界 + 测试。
6. 文档挂载 + design doc + API/README 更新 + Windows CI。
7. 全量回归；删除 `DefaultProcessRunner` 残留与过时文档引用。

## 10. 风险

- PowerShell 从 stdin 读取命令时的提示符/编码/多行解析：用 `-NoLogo -NoProfile -NonInteractive`、启动时统一 UTF-8、Windows 实机测试覆盖。
- `cmd /Q /D /K` 的提示符与 `%ERRORLEVEL%` 行：直接测试并调整。
- Python runner 的 fd 重定向在 Windows 的行为：单测覆盖 `subprocess` 子进程输出不污染控制帧。
- 桥线程与宿主 loop 的交互：全部经 `run_coroutine_threadsafe`，禁止 bridge handler 直接操作 asyncio 原语。
- 孤儿进程：会话与 `aclose` 绑定；超时与服务关闭都走进程树终止。
- 现有测试默认值变化：先做第 1 步迁移，确保旧行为在 `persistent=False` 下仍可通过。
