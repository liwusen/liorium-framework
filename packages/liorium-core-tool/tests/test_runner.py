"""RunnerPool / ShellPlan / 解释器解析的单元测试。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from liorium.core_tool.runner.models import ExecRequest, RunnerSpec
from liorium.core_tool.runner.one_shot import OneShotRunner
from liorium.core_tool.runner.pool import RunnerPool
from liorium.core_tool.runner.process import decode_output, ensure_utf8_env
from liorium.core_tool.runner.shell_session import ShellSessionRunner
from liorium.core_tool.runner.python_resolve import resolve_python
from liorium.core_tool.runner.shell_plan import shell_plan

IS_WINDOWS = sys.platform == "win32"


async def _no_env() -> dict[str, str]:
    return {}


@pytest.fixture
def pool(workspace: Path) -> RunnerPool:
    return RunnerPool(workspace_root=workspace, bridge_env=_no_env)


async def test_one_shot_runner(workspace: Path) -> None:
    runner = OneShotRunner(
        RunnerSpec(language="shell", workspace_root=workspace, persistent=False)
    )
    result = await runner.submit(ExecRequest(code="echo hi", timeout=20)).wait()
    assert result.returncode == 0
    assert result.stdout.strip() == "hi"
    assert result.session_state == "reused"


async def test_one_shot_cancel_kills_process(workspace: Path) -> None:
    runner = OneShotRunner(
        RunnerSpec(language="shell", workspace_root=workspace, persistent=False)
    )
    execution = runner.submit(
        ExecRequest(
            code=f'"{sys.executable}" -c "import time; time.sleep(30)"',
            timeout=None,
        )
    )
    await asyncio.sleep(0.3)
    await execution.cancel()
    assert runner._procs == set()
    await runner.aclose()


async def test_pool_reuses_session(pool: RunnerPool, workspace: Path) -> None:
    first = await pool.run(
        language="shell",
        shell="auto",
        code="echo hi",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    second = await pool.run(
        language="shell",
        shell="auto",
        code="echo again",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    assert first.session_state == "new"
    assert second.session_state == "reused"
    assert second.stdout.strip() == "again"
    await pool.aclose()


async def test_pool_reset_state(pool: RunnerPool, workspace: Path) -> None:
    await pool.run(
        language="shell",
        shell="auto",
        code="$x = 5" if IS_WINDOWS else "x=5",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    result = await pool.run(
        language="shell",
        shell="auto",
        code="echo $x" if IS_WINDOWS else "echo ${x:-empty}",
        cwd=workspace,
        timeout=20,
        persistent=True,
        reset=True,
    )
    assert result.session_state == "reset"
    assert ("$x" not in result.stdout) if IS_WINDOWS else ("empty" in result.stdout)
    await pool.aclose()


async def test_pool_one_shot_is_not_cached(pool: RunnerPool, workspace: Path) -> None:
    first = await pool.run(
        language="shell",
        shell="auto",
        code="echo one",
        cwd=workspace,
        timeout=20,
        persistent=False,
    )
    second = await pool.run(
        language="shell",
        shell="auto",
        code="echo two",
        cwd=workspace,
        timeout=20,
        persistent=False,
    )
    assert first.session_state == "reused"
    assert second.session_state == "reused"
    assert second.stdout.strip() == "two"
    await pool.aclose()


@pytest.mark.skipif(not IS_WINDOWS, reason="cmd 会话只在 Windows")
async def test_pool_shell_change_restarts(pool: RunnerPool, workspace: Path) -> None:
    await pool.run(
        language="shell",
        shell="powershell",
        code="echo ps",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    result = await pool.run(
        language="shell",
        shell="cmd",
        code="echo cmd",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    assert result.session_state == "restarted"
    assert "cmd" in result.label.lower()
    assert result.stdout.strip().lower().endswith("cmd")
    await pool.aclose()


async def test_pool_python_state(pool: RunnerPool, workspace: Path) -> None:
    first = await pool.run(
        language="python",
        shell="auto",
        code="x=3",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    second = await pool.run(
        language="python",
        shell="auto",
        code="x*2",
        cwd=workspace,
        timeout=20,
        persistent=True,
    )
    assert first.session_state == "new"
    assert second.session_state == "reused"
    assert second.stdout.strip() == "6"
    assert "python" in second.label.lower()
    await pool.aclose()


def test_shell_plan_labels() -> None:
    plan = shell_plan("echo hi", "auto", persistent=True)
    if IS_WINDOWS:
        assert plan.session_kind == "powershell"
        assert "powershell" in plan.session_label.lower()
        cmd = shell_plan("echo hi", "cmd", persistent=True)
        assert cmd.session_kind == "cmd"
        one = shell_plan("echo hi", "auto", persistent=False)
        assert one.session_kind == "cmd"
    else:
        assert plan.session_kind == "sh"
        assert plan.session_label == "sh"


def test_resolve_python_returns_executable(workspace: Path) -> None:
    found = resolve_python(workspace)
    assert Path(found).exists()
    assert "python" in Path(found).name.lower()


async def test_shell_aclose_kills_process(workspace: Path) -> None:
    runner = ShellSessionRunner(
        RunnerSpec(language="shell", workspace_root=workspace, persistent=True)
    )
    await runner.submit(ExecRequest(code="echo hi", timeout=20)).wait()
    proc = runner._proc
    assert proc is not None and proc.returncode is None
    await runner.aclose()
    assert proc.returncode is not None


def test_ensure_utf8_env_overrides_legacy_locale() -> None:
    env = ensure_utf8_env({"PYTHONUTF8": "0", "PYTHONIOENCODING": "gbk", "X": "1"})
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["X"] == "1"


def test_decode_output_is_utf8_only() -> None:
    assert decode_output("中文🚀".encode("utf-8")) == "中文🚀"
    assert "\ufffd" in decode_output(b"bad \xff")
