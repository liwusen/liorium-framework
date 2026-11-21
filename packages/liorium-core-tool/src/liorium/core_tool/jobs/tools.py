"""``job`` / ``wait_for_job`` 工具。"""

from __future__ import annotations

import os
from pathlib import Path

from langchain_core.tools import tool

from .manager import clamp_deadline, format_timeout, snapshot_text
from .models import JobSpec

_MAX_TIMEOUT = 3600.0
_REMINDERS = ("auto_major", "environment")


def _clamp_wait_timeout(value: float | None) -> float | None:
    if value is None:
        return 300.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 300.0
    if number == 0:
        return 0.0
    return min(max(number, 1.0), _MAX_TIMEOUT)


def _workdir(runtime, raw: str) -> Path | None:
    text = str(raw or "").strip()
    root = runtime.workspace_root
    candidate = Path(text) if text else root
    if not candidate.is_absolute():
        candidate = root / candidate
    if not candidate.is_dir():
        return None
    return candidate


def _validate(language: str, shell: str) -> str | None:
    if language not in ("shell", "python"):
        return f"错误: language 只能是 shell/python，收到 {language!r}"
    if shell not in ("auto", "cmd", "powershell", "sh"):
        return f"错误: shell 只能是 auto/cmd/powershell/sh，收到 {shell!r}"
    if language == "python" and shell != "auto":
        return '错误: language="python" 时 shell 只能是 "auto"'
    return None


def make_job_tool(runtime):
    @tool
    async def job(
        command: str,
        cwd: str = "",
        timeout: float | None = None,
        shell: str = "auto",
        language: str = "shell",
        reminder: str = "auto_major",
    ) -> str:
        """创建有限后台任务并立即返回；用 wait_for_job 或 jobs:// 取结果。

        与 execute 不同：job 永远启动独立进程，不复用常驻会话；stdin 可用
        `write jobs://<id>/stdin` 写入，`remove jobs://<id>/process` 终止。
        完整说明：`read agent://docs/core/JOBS.md`。

        Args:
            command (str): Shell 命令或 Python cell。
            cwd (str): 工作目录；默认工作区。
            timeout (float): deadline 秒数；省略 300s，0 表示不设上限，上限 3600s。
            shell (str): `auto` / `cmd` / `powershell` / `sh`；Python 只能 `auto`。
            language (str): `shell`（默认）/ `python`。
            reminder (str): `auto_major`（默认，完成会唤醒/注入当前回合）/ `environment`（只搭车）。
        """
        text = str(command or "").strip()
        if not text:
            return "错误: command 不能为空"
        lang = str(language or "shell").strip().lower() or "shell"
        chosen = str(shell or "auto").strip().lower() or "auto"
        invalid = _validate(lang, chosen)
        if invalid:
            return invalid
        reminder_value = str(reminder or "auto_major").strip().lower() or "auto_major"
        if reminder_value not in _REMINDERS:
            return f"错误: reminder 只能是 {'/'.join(_REMINDERS)}，收到 {reminder!r}"
        if lang == "shell" and os.name == "nt" and chosen == "cmd" and (
            "\n" in text or "\r" in text
        ):
            return "错误: cmd 不支持多行命令；改用 shell=\"powershell\" 或单行命令"
        workdir = _workdir(runtime, cwd)
        if workdir is None:
            return f"工作目录不存在: {cwd}"
        deadline = clamp_deadline(timeout)
        manager = await runtime.jobs()
        try:
            record = await manager.create(
                JobSpec(
                    command=text,
                    cwd=workdir,
                    timeout=deadline,
                    shell=chosen,
                    language=lang,
                    reminder=reminder_value,
                )
            )
        except RuntimeError as exc:
            return f"错误: {exc}"
        return "\n".join(
            [
                f"[Job: {record.id}]",
                "[Status: running]",
                f"[Timeout: {format_timeout(deadline)}]",
                f"[Reminder: {reminder_value}]",
                f'完成/失败/取消会按 reminder 通知；需要时用 wait_for_job("{record.id}")。',
            ]
        )

    return job


def make_wait_for_job_tool(runtime):
    @tool
    async def wait_for_job(job_id: str, timeout: float | None = None) -> str:
        """等待后台任务或取当前快照；不消费通知。

        Args:
            job_id (str): `job_1` 形式的 id。
            timeout (float): 默认 300s；0 只取快照；正数夹到 1..3600。
        """
        job_id_value = str(job_id or "").strip()
        if not job_id_value:
            return "错误: job_id 不能为空"
        limit = _clamp_wait_timeout(timeout)
        manager = await runtime.jobs()
        record = await manager.wait(job_id_value, limit)
        if record is None:
            return f"不存在或已删除: {job_id_value}"
        return snapshot_text(record)

    return wait_for_job


__all__ = ["make_job_tool", "make_wait_for_job_tool"]
