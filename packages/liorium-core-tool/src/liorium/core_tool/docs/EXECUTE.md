# execute

`execute` 在同一 Agent 内维护最多两个常驻会话：一个 Shell、一个 Python。

需要运行脚本、测试、构建、安装命令，或在 Python 里调用 Agent 工具时使用。
读写文件优先用 `read` / `write` / `edit`；需要独立后台任务用 `job`。

## 何时使用

- 运行项目脚本、测试、构建、格式化、包管理器命令；
- 需要在 Python 里通过桥调用 `tool.*` / `vfs.*` / `harness.*` / `artifacts.*`；
- 需要跨多次调用保留 Shell 变量、`cd` 或 Python 命名空间。

不要用它绕开专用工具：读文件用 `read`，写文件用 `write` / `edit`，找内容用
`search` / `find`。`execute` 只做前台执行，stdin 恒为 NUL/EOF；后台任务见
`agent://docs/core/JOBS.md`。

## 参数

```python
execute(
    command: str,
    cwd: str = "",
    timeout: float | None = None,
    shell: str = "auto",
    language: str = "shell",
    persistent: bool = True,
    reset: bool = False,
)
```

- `language="shell"`：命令交给常驻 Shell；变量 / `export` / `cd` 跨调用保留。
- `language="python"`：代码交给常驻 Python 内核；命名空间 / 导入保留，最后表达式回显，
  支持顶层 `await`。
- `persistent=False`：一次一个子进程（Shell）或一个一次性内核（Python），不保留状态。
- `reset=True`：先销毁所选语言的会话，再执行本次命令；不能与 `persistent=False` 同用。
- `cwd`：本次命令的工作目录。Shell 的 `cd` 会永久改变会话目录；Python 每次 cell 前重置。
- `timeout`：秒；省略用运行时默认值，上限 3600s。

## 结果

```
[Shell: powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ps_agent.ps1]
[Session: new]
...
[stderr]
...
[exit code: 1]
```

`[Session: ...]` 只在状态不是 `reused` 时出现：`new` / `reset` / `restarted` / `lost`。
空输出显示 `(无输出)`。非零退出码不会让工具失败。

## 超时

- Shell：杀掉整棵进程树，会话丢失；下一次调用自动重建。
- Python：先发中断；内核 5 秒内响应则保留，否则杀掉并重建。

## 桥

被执行的代码可以回调当前 Agent：

- Python：`await tool.read({"path": "..."})`、`await vfs.read_text("agent://...")`、
  `await harness.info()`、`await artifacts.get("...")`。
- Shell：`liorium-bridge --help`。

完整 API 见 `agent://docs/core/BRIDGE.md`。

## 注意

- `execute` 只做前台执行；stdin 恒为 NUL/EOF。后台任务用 `job`，见 `agent://docs/core/JOBS.md`。
- Shell 中启动的后台进程如果继续写 stdout，可能串到下一条命令的结果里。
- Windows 默认 PowerShell；`shell="cmd"` 显式开 cmd 会话，多行命令仍会被拒绝。
