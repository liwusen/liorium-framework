"""``execute`` 工具：常驻 Shell / 常驻 Python / 一次性逃生口。

完整行为见 ``docs/design/execute-runner.md`` 与 ``agent://docs/core/EXECUTE.md``。
返回文本首行是 ``[Shell: ...]`` 或 ``[Python: ...]``；只有会话状态不是 ``reused``
时才多一行 ``[Session: ...]``。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

from langchain_core.tools import tool

from .runner import SHELL_CHOICES, ExecResult, shell_plan
from .runtime import ToolRuntime

_MAX_TIMEOUT = 3600.0
"""超时上限（秒）。"""


def _format_result(result: ExecResult, *, language: str) -> str:
    kind = "Python" if language == "python" else "Shell"
    parts: list[str] = [f"[{kind}: {result.label or kind.lower()}]"]
    if result.session_state != "reused":
        parts.append(f"[Session: {result.session_state}]")
    out = result.stdout.strip().replace("\r\n", "\n")
    err = result.stderr.strip().replace("\r\n", "\n")
    if out:
        parts.append(out)
    if err:
        parts.append(f"[stderr]\n{err}")
    if result.returncode != 0:
        parts.append(f"[exit code: {result.returncode}]")
    if len(parts) == 1 or (len(parts) == 2 and parts[1].startswith("[Session:")):
        parts.append("(无输出)")
    return "\n".join(parts)


def _clamp_timeout(value: float | None, default: float) -> float:
    """``None``/非正数 → 默认值；超过上限截到 3600s。"""
    try:
        timeout = default if value is None else float(value)
    except (TypeError, ValueError):
        timeout = default
    if timeout <= 0:
        timeout = default
    return min(timeout, _MAX_TIMEOUT)


def _format_seconds(value: float) -> str:
    return f"{value:g}"


def _cmd_newline_warning(label: str) -> str:
    return (
        f"[Shell: {label}]\n"
        "错误: 命令里含换行，cmd.exe 会在第一个换行处截断（后面的内容被静默丢弃，"
        "退出码仍是 0）。三种改法：改成单行并用 `&&` 串联；传 `shell=\"powershell\"`；"
        "或把脚本写进文件再执行。"
    )


def _timeout_message(result: ExecResult, language: str, limit: float) -> str:
    """超时文案：工具层只有命令超时，不暴露内部 124/130 退出码。"""
    kind = "Python" if language == "python" else "Shell"
    parts = [f"[{kind}: {result.label or kind.lower()}]"]
    if result.session_state != "reused":
        parts.append(f"[Session: {result.session_state}]")
    parts.append(f"命令超时 ({_format_seconds(limit)}s)")
    return "\n".join(parts)


def _with_tool_media(text: str, result: ExecResult) -> str:
    """本次 cell 产生媒体引用时，把常规输出和三类引用合成多模态工具结果。"""
    by_kind: dict[str, list[str]] = {"image": [], "video": [], "audio": []}
    for item in tuple(getattr(result, "tool_mm_refs", ()) or ()):
        if isinstance(item, Mapping):
            kind = str(item.get("kind") or "")
            uri = str(item.get("uri") or "")
        else:  # 兼容旧调用方传入纯 URI（按图片处理）
            kind, uri = "image", str(item)
        if kind in by_kind and uri:
            by_kind[kind].append(uri)
    if not any(by_kind.values()):
        return text
    payload: dict[str, object] = {
        "kind": "multimodal_tool_result",
        "text": text,
    }
    for kind in ("image", "video", "audio"):
        if by_kind[kind]:
            payload[f"{kind}_refs"] = by_kind[kind]
    return json.dumps(payload, ensure_ascii=False)


def make_execute_tool(runtime: ToolRuntime):
    """构造绑定 ``runtime`` 的 ``execute`` 工具。"""

    @tool
    async def execute(
        command: str,
        cwd: str = "",
        timeout: float | None = None,
        shell: str = "auto",
        language: str = "shell",
        persistent: bool = True,
        reset: bool = False,
    ) -> str:
        """执行命令（Shell）或 Python cell；默认在同一 Agent 内常驻，状态跨调用保留。

        适合：跑测试、构建、git、装好的命令行工具；Python 里做多步计算、批量文件操作、
        JSON/表格解析、重复调用工具或桥能力。一次 Python cell 完成整条流水线，比多轮
        execute / Shell 拼接更快，也避免重复启动和丢失状态。
        不适合：需要交互输入的命令（stdin 恒为 NUL/EOF）；长期驻留的服务。
        单文件读取、写入、编辑与搜索优先用 read / write / edit / search / find；跨多个
        文件的批处理、结构化解析、脚本化调用再用 execute。

        Shell：
        - 默认常驻：变量、`export`、`cd` 跨调用保留；`cwd` 参数会在本命令前永久切换目录。
        - Windows 默认 PowerShell；`shell="cmd"` 开独立 cmd 会话（多行仍拒绝）。
        - `persistent=False` 回到一次一个子进程的旧语义。

        Python：
        - `language="python"` 打开常驻内核；导入 / 变量跨 cell 保留，最后表达式自动 `repr`，
          支持顶层 `await`；异常打印 traceback 且内核继续。
        - 每次 cell 开始都会切到 `cwd`（或工作区），cell 内的 `os.chdir` 不影响下一次。
        - 常驻会话保留变量、导入和模块缓存；先复用，只有状态损坏或需要隔离才 `reset=True`。
        - 一次性 Python 同样走内核（`persistent=False`）。

        会话：
        - 每个 Agent 每种语言最多一个会话；`reset=True` 杀掉并重建所选语言后照常执行。
        - 超时：Shell 杀整棵进程树并丢弃会话；Python 先中断，5 秒不响应再杀内核。
        - 首行 `[Shell: ...]` / `[Python: ...]`；非 `reused` 时多一行 `[Session: ...]`。

        桥（被执行的代码可回调当前 Agent）：
        - Python 内核预置 `tool` / `vfs` / `harness` / `artifacts` / `toolMMOutput`（async）。
        - 先 `await tool.list()` / `await harness.info()` 确认能力；工具用
          `await tool.call(name, args)` 或 `await tool.<name>(args)`，VFS 用 `await vfs.*`，
          产物用 `await artifacts.*`，不要用 Shell 拼 JSON 调桥。
        - 多模态输出：`await toolMMOutput.put(base64_str, mime="")`（音视频必须提供 mime）
          或 `await toolMMOutput.putFile(path, mime="")`；媒体校验后自动并入本次工具结果，
          与 stdout/stderr 一起成为 `multimodal_tool_result`。不要把 base64 打印到 stdout。
        - Shell 里用 `liorium-bridge` CLI（`liorium-bridge --help`）。
        - 完整文档：`read agent://docs/core/EXECUTE.md`、`read agent://docs/core/BRIDGE.md`。

        Args:
            command (str): Shell 命令或 Python 代码。
            cwd (str): 工作目录；默认 Agent 工作区。
            timeout (float): 超时秒数；省略用运行时默认值，上限 3600s。
            shell (str): `auto` / `cmd` / `powershell` / `sh`；Python 只能 `auto`。
            language (str): `shell`（默认）/ `python`。
            persistent (bool): 默认 `True`；`False` 走一次性执行。
            reset (bool): 先销毁所选语言的会话再执行；不能与 `persistent=False` 同用。
        """
        text = str(command or "").strip()
        if not text:
            return "错误: command 不能为空"

        lang = str(language or "shell").strip().lower() or "shell"
        if lang not in ("shell", "python"):
            return f"错误: language 只能是 shell/python，收到 {language!r}"

        chosen = str(shell or "auto").strip().lower() or "auto"
        if chosen not in SHELL_CHOICES:
            return f"错误: shell 只能是 {'/'.join(SHELL_CHOICES)}，收到 {shell!r}"
        if lang == "python" and chosen != "auto":
            return '错误: language="python" 时 shell 只能是 "auto"'
        if reset and not persistent:
            return "错误: reset=True 需要 persistent=True（一次性执行没有会话可重置）"

        plan = shell_plan(text, chosen, persistent=persistent)
        if lang == "shell" and os.name == "nt" and chosen == "cmd" and (
            "\n" in text or "\r" in text
        ):
            return _cmd_newline_warning(plan.session_label if persistent else plan.label)

        limit = _clamp_timeout(timeout, runtime.default_timeout)
        explicit_cwd = bool(str(cwd or "").strip())
        workdir = Path(str(cwd).strip()) if explicit_cwd else runtime.workspace_root
        if not workdir.is_absolute():
            workdir = runtime.workspace_root / workdir
        if not workdir.is_dir():
            return f"工作目录不存在: {workdir}"

        try:
            result = await runtime.run_execute(
                language=lang,
                shell=chosen,
                code=text,
                cwd=(workdir if lang == "python" or explicit_cwd else None),
                timeout=limit,
                persistent=persistent,
                reset=reset,
            )
        except FileNotFoundError as exc:
            kind = "Python" if lang == "python" else "Shell"
            return f"[{kind}: {exc.filename or kind.lower()}]\n找不到命令解释器: {exc}"
        except OSError as exc:
            kind = "Python" if lang == "python" else "Shell"
            return f"[{kind}: {kind.lower()}]\n命令执行失败: {exc}"
        except Exception as exc:  # noqa: BLE001 - 启动期错误要变成可读结果
            kind = "Python" if lang == "python" else "Shell"
            return f"[{kind}: {kind.lower()}]\n命令执行失败: {exc}"

        if result.timed_out:
            return _with_tool_media(_timeout_message(result, lang, limit), result)
        return _with_tool_media(_format_result(result, language=lang), result)

    return execute


__all__ = ["make_execute_tool"]
