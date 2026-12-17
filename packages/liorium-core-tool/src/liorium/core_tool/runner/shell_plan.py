"""Shell 选择：一次性执行与常驻会话共用的计划。

与旧 ``execute.shell_plan`` 的差别：

- 一次性语义保持原样（Windows 单行默认 cmd，多行自动 PowerShell）；
- 常驻语义按 2026-11-21 决策：Windows 默认 PowerShell，``shell="cmd"`` 显式开 cmd 会话；
- 额外返回 ``session_kind`` / ``session_argv`` / ``session_label``，供会话 Runner 使用。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SHELL_CHOICES = ("auto", "cmd", "powershell", "sh")
"""``execute(shell=...)`` 的合法取值。"""

_POWERSHELL_EXIT_WRAP = "$global:LASTEXITCODE = 0\n{command}\nexit $LASTEXITCODE"
"""一次性 PowerShell：``-Command`` 不传播原生命令退出码，先归零再 ``exit``。"""

_POWERSHELL_UTF8 = (
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Console]::OutputEncoding; "
)


@dataclass(frozen=True, slots=True)
class ShellPlan:
    label: str
    """``[Shell: ...]`` 首行。"""
    argv: tuple[str, ...] | None
    """非空 ⇒ 一次性执行用 ``create_subprocess_exec``；空 ⇒ ``create_subprocess_shell``。"""
    text: str
    """一次性执行真正交给子进程的文本。"""
    session_kind: str
    """``cmd`` / ``powershell`` / ``sh``。"""
    session_label: str
    """常驻会话的展示标签。"""
    session_argv: tuple[str, ...] = ()
    """常驻会话的启动 argv。"""


def _has_newline(command: str) -> bool:
    return "\n" in command or "\r" in command


def _comspec() -> str:
    return os.environ.get("COMSPEC") or "cmd.exe"


def _comspec_name() -> str:
    return Path(_comspec()).name or "cmd.exe"


def _powershell_command(command: str) -> str:
    """一次性 PowerShell：补 ``&`` 调用符 + 退出码收尾。"""
    body = command.lstrip()
    if body[:1] in ("\"", "'"):
        body = "& " + body
    return _POWERSHELL_UTF8 + _POWERSHELL_EXIT_WRAP.format(command=body)


def _windows_plan(command: str, shell: str, *, persistent: bool) -> ShellPlan:
    comspec = _comspec()
    cmd_name = _comspec_name()
    if shell == "cmd":
        return ShellPlan(
            label=f"{cmd_name} /c",
            argv=None,
            text=command,
            session_kind="cmd",
            session_label=f"{cmd_name} /Q /D /K",
            session_argv=(comspec, "/Q", "/D", "/K"),
        )
    if shell == "sh":
        return ShellPlan(
            label="sh -c",
            argv=("sh", "-c"),
            text=command,
            session_kind="sh",
            session_label="sh",
            session_argv=("sh",),
        )
    # persistent=True 时 auto 也走 PowerShell（2026-11-21 决策）；
    # 一次性仍保留「单行 cmd / 多行 PowerShell」的旧行为。
    if shell == "powershell" or persistent or _has_newline(command):
        return ShellPlan(
            label="powershell.exe -NoProfile -Command",
            argv=("powershell.exe", "-NoProfile", "-NonInteractive", "-Command"),
            text=_powershell_command(command),
            session_kind="powershell",
            session_label="powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ps_agent.ps1",
            session_argv=(
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "ps_agent.ps1",
            ),
        )
    return ShellPlan(
        label=f"{cmd_name} /c",
        argv=None,
        text=command,
        session_kind="cmd",
        session_label=f"{cmd_name} /Q /D /K",
        session_argv=(comspec, "/Q", "/D", "/K"),
    )


def shell_plan(command: str, shell: str = "auto", *, persistent: bool = False) -> ShellPlan:
    """决定这条命令交给谁执行。

    - POSIX：恒为 ``sh``（一次性 ``sh -c``；常驻 ``sh``）；
    - Windows ``cmd``：一次性 ``cmd /c``；常驻 ``cmd /Q /D /K``；
    - Windows ``powershell`` / 常驻 ``auto`` / 一次性多行：PowerShell；
    - Windows 一次性单行 ``auto``：cmd（保持旧行为）。
    """
    chosen = shell if shell in SHELL_CHOICES else "auto"
    if os.name != "nt":
        return ShellPlan(
            label="sh -c",
            argv=None,
            text=command,
            session_kind="sh",
            session_label="sh",
            session_argv=("sh",),
        )
    return _windows_plan(command, chosen, persistent=persistent)


__all__ = ["SHELL_CHOICES", "ShellPlan", "shell_plan"]
