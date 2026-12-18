# execute：常驻会话、Runner 与环回桥

状态：已实施（2026-11-21）
决策记录：`docs/plans/2026-11-21-execute-runner-bridge.md`

## 1. 接口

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

- `language`：`"shell"` / `"python"`。Python 时 `shell` 只能是 `"auto"`。
- `persistent=True`（默认）：同一 Agent 同一 language 复用一个会话。
- `persistent=False`：Shell 一次一个子进程；Python 起一个一次性内核。
- `reset=True`：先销毁所选语言的会话再执行；不能与 `persistent=False` 同用。
- `cwd`：本次执行的工作目录。
  - Shell：在命令前永久 `cd`（与手动 `cd` 等价）。
  - Python：每个 cell 前 `os.chdir`；cell 内的 `chdir` 不影响下一次。
- `timeout`：省略用 `ToolRuntime.default_timeout`，上限 3600s。

会话归 `ToolRuntime`（每个 Agent 一份，含子代理）。`CoreToolRealm.on_stop()` 调
`ToolRuntime.aclose()`：杀会话、关桥、删临时启动器。

## 2. 返回文本

```
[Shell: powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ps_agent.ps1]
[Session: new]
stdout...
[stderr]
stderr...
[exit code: 1]
```

- Python 首行是 `[Python: <解释器路径>]`。
- `[Session: ...]` 只在状态不是 `reused` 时出现：`new` / `reset` / `restarted` / `lost`。
- `[exit code: N]` 只在非零时出现；Python 异常视为 1。
- 全空输出显示 `(无输出)`。
- 超时只输出 `命令超时 (Ns)`，不输出 124/130。
- Python cell 调过 `toolMMOutput.put` 时，返回
  `{"kind":"multimodal_tool_result","text":<上面的文本>,"image_refs":[artifact://...]}`；
  refs 只属于本次 cell，由 mm_bridge 在请求期还原。

## 3. Runner 抽象

`liorium.core_tool.runner`：

```python
RunnerSpec(language, shell, cwd, workspace_root, env,
           persistent, initial_state, bridge_env, python)
ExecRequest(code, cwd, timeout, env)
ExecResult(returncode, stdout, stderr, duration,
           session_state, timed_out, tool_mm_refs, label)

Execution: await wait(timeout=None); await cancel(reason)
Runner:    label; alive; submit(req) -> Execution; reset(); aclose()
RunnerFactory: create(spec) -> Runner
RunnerPool: 每个 language 至多一个常驻 Runner
```

- `OneShotRunner`：Shell 一次性，保留旧的 `cmd` / PowerShell 路由。
- `ShellSessionRunner`：常驻 shell。
- `PythonSessionRunner`：常驻 Python 内核。
- `RunnerPool.run()` 是 `submit + wait` 的糖；后台任务由 `job` / `JobManager`
  独立管理（`docs/plans/2026-11-21-jobs-remove-protocol.md`），不复用常驻会话，不需要改工具层。
- 删除旧端口 `liorium.core.ports.ProcessRunner` / `ToolRuntime.run_process`；
  宿主自定义执行器改注入 `ToolRuntime.runner_factory`。

## 4. Shell 会话

- Windows 默认 PowerShell：`powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ps_agent.ps1`。
  命令走回环 TCP 控制通道，进程 stdin 恒为 NUL。
- `shell="cmd"`：`cmd.exe /Q /D /K`；多行命令在执行前拒绝。
- `shell="sh"`：Windows 需要 PATH 里有 `sh`；POSIX 恒为 `sh`。
- POSIX 会话 `sh`。
- 每条命令后写随机 nonce 标记到 stdout 与 stderr；读到标记即拿到退出码：
  - POSIX：`$?` + `printf`；
  - cmd：`%ERRORLEVEL%` + `echo`；
  - PowerShell：`$LASTEXITCODE` / `$?` + `[Console]::Out/Error.WriteLine`。
- 用户命令的 stdin 恒为 NUL/EOF：
  - POSIX：`{ ... } < /dev/null`（保留当前 shell 的变量 / cwd）；
  - cmd：`<nul`；
  - PowerShell：控制通道与 stdin 分离，原生子进程 stdin 直接是 NUL。
- PowerShell 多行 / 引号：命令以 JSON 帧发给 `ps_agent.ps1`，在同一个 runspace
  `Invoke-Expression`；启动时补 `&` 调用符。
- cmd 提示符设成随机 token，读取时剔除，避免混进 stdout。
- 启动时统一 UTF-8：所有子进程强制 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`；
  cmd 持久会话 `chcp 65001`；一次性 cmd 不注入 chcp（避免切换代码页后命令行解析异常）。
  PowerShell 设置
  `Console.OutputEncoding` / `$OutputEncoding`，InputEncoding 用 `try/catch`。
  `decode_output` 只按 UTF-8 解码（非法字节替换），不再回退系统代码页；jobs 也复用
  同一环境与解码。
- 超时：杀整棵进程树，会话标记 `lost`；下一次调用重建。
- 后台子进程继续写 stdout 的内容可能串到下一条结果；文档明确不要用 execute 起服务。

## 5. Python 内核

- 解释器解析顺序：`LIORIUM_PYTHON` → `VIRTUAL_ENV` → `CONDA_PREFIX` →
  `<cwd>/.venv` → `<cwd>/venv` → `sys.executable` → PATH `python` / `python3`；
  每个候选跑 `-c "import sys; sys.exit(0)"` 探测。结果按 `(workspace, cwd, explicit)` 缓存。
- 控制通道：宿主 `asyncio.start_server(127.0.0.1, 0)`，子进程带 token 连回；NDJSON。
  **不走 stdin/fd**：Windows 没有可移植的额外 fd 继承，回环 TCP 是跨平台最稳的私有通道。
- 用户 stdin 是 NUL/EOF；用户 stdout/stderr 是普通管道，与控制通道隔离。
- cell 语义：
  - 命名空间跨 cell 保留；
  - 最后表达式 `repr()` 回显；
  - top-level `await`（`PyCF_ALLOW_TOP_LEVEL_AWAIT` + 常驻 asyncio loop）；
  - 异常 → traceback 到 stderr + `[exit code: 1]`，内核继续；
  - 每次 cell 前 `os.chdir(cwd or workspace)`，并把 cwd 放进 `sys.path[0]`；
  - 预置 `tool` / `vfs` / `harness` / `artifacts`（async 代理）。
- 超时：控制帧 `interrupt` 设置标志；cell 的 trace 函数在每个 line 事件抛
  `KeyboardInterrupt`。5 秒内没 `done` 才杀进程。
  （`_thread.interrupt_main` 在 CPython 3.11 的裸 `while True: pass` 上可能变成
  不可捕获异常，所以用 trace 标志。）
- 阻塞在 C 调用（如 `time.sleep(30)`）时 trace 不触发，5 秒后杀内核并标记 `lost`。
- `reset`：杀进程重建，不做 in-process 清命名空间。

## 6. 环回桥

- Python 内核额外注入 `toolMMOutput`：`put(data_base64, mime="")` 在 Python 侧解码并
  写临时文件到宿主注入的 `LIORIUM_BRIDGE_STAGING`，再调 `artifacts.put_media(path,
  mime, cleanup=True)`；`putFile(path, mime="")` 解析为绝对路径后调 `put_media(cleanup=False)`。
  每次成功把 `{"kind","uri"}` 记在本 cell；`done` 帧回传 `tool_mm_refs`（结构化 dict 元组），
  由 `execute` 合并为 `image_refs` / `video_refs` / `audio_refs`，绝不把媒体字节塞进 graph state。
- `BridgeServer.start()` 创建独立 staging 目录并通过 `env_overlay()` 注入
  `LIORIUM_BRIDGE_STAGING`；`aclose()` 清理。
- `ToolRuntime` 懒启动 `ThreadingHTTPServer`，绑 `127.0.0.1:0`。
- token：`secrets.token_urlsafe(32)`，只经环境变量交给子进程。
- 注入：
  - `LIORIUM_BRIDGE_URL` / `LIORIUM_BRIDGE_TOKEN` / `LIORIUM_BRIDGE_SESSION` /
    `LIORIUM_BRIDGE_STAGING`
  - `PYTHONPATH=<client_dir>:...`
  - `PATH=<launcher_dir>:...`
- 线协议：`POST /rpc`，`Authorization: Bearer <token>`，
  `{"method","params"}` → `{"ok":true,"result"}` / `{"ok":false,"error":{code,message}}`。
  请求/响应各 16 MiB，单次 RPC 默认 3600s（可用 LIORIUM_BRIDGE_TIMEOUT 调整）。
- 方法：
  - `tool.list` / `tool.call`（`execute` 递归拒绝）
  - `vfs.stat|exists|list|find|tree|read_text|read_bytes|write_text|write_bytes|edit_text|mkdir|remove`
  - `artifacts.get|summary|exists|put|put_media`（`put_media` 只传路径，校验普通文件/后缀/签名/MIME/大小；图片 8 MiB、音频 64 MiB、视频 256 MiB；`cleanup=True` 只删 staging 内文件）
  - `harness.info|log|emit|usage|status`
- VFS 路径只接受 `scheme://`；`file://` / 裸路径报错。
- 客户端 `liorium_bridge.py` 纯标准库；启动器 `liorium-bridge` 由 `ToolRuntime` 生成到
  临时目录（POSIX shell 脚本 / Windows `.cmd`）。
- 关闭：`ToolRuntime.aclose()` 幂等；先杀 Runner 会话，再 `shutdown` / `server_close` /
  join / 删临时目录。

## 7. HarnessPort

`liorium.core.ports`：

```python
ToolDescriptor(name, description, schema)
HarnessPort:
    info() -> Mapping
    list_tools() -> Sequence[ToolDescriptor]
    async invoke_tool(name, args) -> Any
    emit(name, data) -> None
    log(level, message, **fields) -> None
    async usage() -> Mapping
    status() -> Mapping
```

- `AgentHarnessPort` 在 `liorium.agent.realm.harness_port` 实现。
- `Agent._raw_tools` 保存**按 toolsets 过滤后的**原始工具；桥只查这张表。
- `AgentHarnessPort.invoke_tool` 直接调原始实现，绕过 OutputStore 包装；`execute` 拒绝。
- `RealmContext.harness` 由 `RealmManager` 注入；`TreeRealmContext` 禁止访问。
- 刻意不含 `inject` / `push` / `completion` / 子代理管理。

## 8. 文档挂载

`CoreToolRealm.mounts()` 返回只读挂载：

```
/docs/core  → agent://docs/core
  EXECUTE.md
  BRIDGE.md
```

文件随包放在 `liorium/core_tool/docs/`，通过 `importlib.resources` 读取。

## 9. 测试

- `packages/liorium-core-tool/tests/test_execute.py`：持久化 / reset / 一次性 /
  Python 状态与 await / 异常保活 / cwd / 超时 / 多行 / Shell 披露。
- `test_runner.py`：RunnerPool、会话复用、shell 切换、解释器解析。
- `test_bridge.py`：Python 预置对象、Shell CLI、token、路径边界、递归拒绝、关闭端口。
- `test_execute.py`：`toolMMOutput` 文本+图片合并、跨 cell 清空、非法图片 / MIME 拒绝。
- `test_runtime.py`：RunnerFactory 注入、harness 协议校验。
- `packages/liorium-core-tool-realm/tests`：docs 挂载、harness 注入、on_stop 关闭 runtime。
- `packages/liorium-agent/tests/test_harness_port.py`：过滤后的工具表、递归拒绝、事件、
  usage/status、TreeRealmContext 禁用。
