# execute

`execute` 在同一 Agent 内维护最多两个常驻会话：一个 Shell、一个 Python。

需要运行脚本、测试、构建、安装命令，或在 Python 里调用 Agent 工具时使用。
读写文件优先用 `read` / `write` / `edit`；需要独立后台任务用 `job`。

## 何时使用

- 运行项目脚本、测试、构建、格式化、包管理器命令；
- 需要在 Python 里通过桥调用 `tool.*` / `vfs.*` / `harness.*` / `artifacts.*`；
- 需要跨多次调用保留 Shell 变量、`cd` 或 Python 命名空间。

单文件读写/搜索优先用 `read` / `write` / `edit` / `search` / `find`。跨多个文件的
批处理、结构化解析、重复调用工具或桥能力时，用一次 `execute(language="python")`
cell 完成整条流水线：少开进程、少写临时脚本、状态可复用。`execute` 只做前台执行，
stdin 恒为 NUL/EOF；后台任务见 `agent://docs/core/JOBS.md`。

## 编程化用法

```python
# 一个 cell 完成：列 VFS、批量读取、结构化汇总
await vfs.list("agent://notes")
for path in await vfs.find("*.md", "agent://notes"):
    text = await vfs.read_text(path)
    print(path, len(text.splitlines()))
```

- 先 `await tool.list()` / `await harness.info()` 确认当前可见能力与 `mounts`；不要猜工具名或 scheme。
- 工具：`await tool.call("read", {"path": ...})` 或 `await tool.read({...})`。
- VFS：`await vfs.read_text / write_text / find / search / tree / edit_text / remove`。
- 产物：`await artifacts.list()` / `await artifacts.get(...)` / `await artifacts.put(...)`；
  回查历史输出用 `await vfs.search(pattern, "artifacts://")` 或 `await vfs.search(pattern, "memories://")`
  （记忆优先 `memory_search`）。能力包模块先用 `await modules.names()` 查名字。
- 会话：变量、导入、`cd` 跨调用保留；同一任务先复用，只有状态损坏或需要隔离才
  `reset=True`。需要长期驻留的命令用 `job`，不要占住 `execute`。
- 图片 / 视频 / 音频：`await toolMMOutput.put(base64_str, mime="")`（音视频必须给 `mime`；
  图片可省略）或 `await toolMMOutput.putFile(path, mime="")`；不要把原始 base64 打印到
  stdout。媒体经磁盘暂存 / 源文件复制进 OutputStore，结果只带 `*_refs` 引用。
- 输出统一 UTF-8：Python 子进程设置 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`，
  PowerShell 设置 UTF-8 输出；stdout/stderr 只按 UTF-8 解码，不再回退系统代码页。
  需要完整中文/emoji 时用默认 PowerShell；显式 `shell="cmd"` 仍受 cmd 控制台代码页限制。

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

Python cell 里用 `await toolMMOutput.put(...)` / `putFile(...)` 放入的媒体会自动并入本次
结果：返回 `{"kind":"multimodal_tool_result","text":<常规输出>,"image_refs":[...],
"video_refs":[...],"audio_refs":[...]}`（只出现非空字段）；媒体由下一次模型请求按配置与
模型能力还原成原生块或显式文本。每次 cell 开始时清空，跨 cell 不累积。

## 超时

- Shell：杀掉整棵进程树，会话丢失；下一次调用自动重建。
- Python：先发中断；内核 5 秒内响应则保留，否则杀掉并重建。

## 桥

被执行的代码可以回调当前 Agent：

- Python：`await tool.read({"path": "..."})`、`await vfs.read_text("agent://...")`、
  `await vfs.search(pattern, "artifacts://")`、`await artifacts.list()`、`await harness.info()`、
  `await artifacts.get("...")`、`await modules.names()`、
  `await toolMMOutput.put(base64_str, mime="...")` / `putFile(path, mime="...")`
  （校验后自动并入本次多模态结果，只返回 artifact 引用）。
- Shell：`liorium-bridge --help`。

完整 API 见 `agent://docs/core/BRIDGE.md`。

## 注意

- `execute` 只做前台执行；stdin 恒为 NUL/EOF。后台任务用 `job`，见 `agent://docs/core/JOBS.md`。
- Shell 中启动的后台进程如果继续写 stdout，可能串到下一条命令的结果里。
- Windows 默认 PowerShell；`shell="cmd"` 显式开 cmd 会话，多行命令仍会被拒绝。
