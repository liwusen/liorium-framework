"""后台 job 与通用 remove 的行为回归。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from liorium.core.types import Text
from liorium.core_tool.jobs.tools import make_job_tool, make_wait_for_job_tool
from liorium.core_tool.jobs.vfs import mount_node
from liorium.core_tool.remove import make_remove_tool
from liorium.core_tool.runtime import ToolRuntime
from liorium.vfs import VirtualFileSystem, VfsNode


def _job_id(output: str) -> str:
    first = output.splitlines()[0]
    assert first.startswith("[Job: ") and first.endswith("]"), output
    return first[len("[Job: ") : -1]


def _tools(runtime: ToolRuntime):
    runtime.vfs.mount_node("/jobs", mount_node(runtime.jobs_now()), readonly=False)
    return {
        "remove": make_remove_tool(runtime),
        "job": make_job_tool(runtime),
        "wait": make_wait_for_job_tool(runtime),
    }


# ---------------------------------------------------------------------------
# remove：真实文件系统
# ---------------------------------------------------------------------------


async def test_remove_real_file_dir_and_recursive(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
    )
    remove = make_remove_tool(runtime)
    try:
        (workspace / "a.txt").write_text("a", encoding="utf-8")
        output = await remove.ainvoke({"path": "a.txt"})
        assert "已删除" in output
        assert not (workspace / "a.txt").exists()

        (workspace / "dir").mkdir()
        (workspace / "dir" / "x.txt").write_text("x", encoding="utf-8")
        refused = await remove.ainvoke({"path": "dir"})
        assert "recursive" in refused
        deleted = await remove.ainvoke({"path": "dir", "recursive": True})
        assert "已删除" in deleted
        assert not (workspace / "dir").exists()

        await remove.ainvoke({"path": "missing.txt"})
        assert "不存在" in await remove.ainvoke({"path": "missing.txt"})
    finally:
        await runtime.aclose()


async def test_remove_real_outside_requires_force(workspace: Path, tmp_path: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
    )
    remove = make_remove_tool(runtime)
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    try:
        refused = await remove.ainvoke({"path": str(outside)})
        assert "force=True" in refused
        assert outside.exists()
        ok = await remove.ainvoke({"path": str(outside), "force": True})
        assert "已删除" in ok
        assert not outside.exists()
        assert "根" in await remove.ainvoke({"path": str(workspace)})
        assert "根" in await remove.ainvoke({"path": str(Path(workspace.anchor)), "force": True})
        assert "祖先" in await remove.ainvoke({"path": str(workspace.parent)})
    finally:
        await runtime.aclose()


@pytest.mark.skipif(os.name == "nt", reason="symlink 权限在 Windows 测试机上不可靠")
async def test_remove_symlink_only_removes_link(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
    )
    remove = make_remove_tool(runtime)
    target = workspace / "target.txt"
    target.write_text("x", encoding="utf-8")
    link = workspace / "link.txt"
    link.symlink_to(target)
    try:
        assert "已删除" in await remove.ainvoke({"path": "link.txt"})
        assert not link.exists()
        assert target.exists()
    finally:
        await runtime.aclose()


async def test_remove_vfs_handler_ack_is_shown(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
    )
    remove = make_remove_tool(runtime)
    runtime.vfs.root.add_child(
        VfsNode(
            name="x",
            content=Text("x"),
            removable=True,
            remove_handler=lambda _node, _recursive: (True, "副作用完成"),
        )
    )
    try:
        output = await remove.ainvoke({"path": "agent://x"})
        assert "已删除 agent://x" in output
        assert "↳ 副作用完成" in output
    finally:
        await runtime.aclose()


async def test_remove_unknown_vfs_scheme_is_rejected(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
    )
    remove = make_remove_tool(runtime)
    try:
        output = await remove.ainvoke({"path": "nope://x"})
        assert "未知 VFS scheme" in output
    finally:
        await runtime.aclose()


async def test_remove_vfs_force_is_rejected(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
    )
    remove = make_remove_tool(runtime)
    try:
        await runtime.vfs.write("/a.txt", Text("a"))
        refused = await remove.ainvoke({"path": "agent://a.txt", "force": True})
        assert "force" in refused
        assert runtime.vfs.exists("/a.txt")
    finally:
        await runtime.aclose()


# ---------------------------------------------------------------------------
# job
# ---------------------------------------------------------------------------


async def test_shell_job_wait_output_and_remove_record(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke({"command": "echo hello", "timeout": 10})
        job_id = _job_id(output)
        waited = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 10})
        assert "已完成" in waited
        assert "hello" in await runtime.vfs.read_text(f"/jobs/{job_id}/output.md")
        removed = await tools["remove"].ainvoke({"path": f"jobs://{job_id}"})
        assert "已删除" in removed
        assert await runtime.vfs.stat(f"/jobs/{job_id}") is None
    finally:
        await runtime.aclose()


async def test_running_job_record_remove_requires_process_remove(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke(
            {"command": "import time; time.sleep(30)", "language": "python", "timeout": 0}
        )
        job_id = _job_id(output)
        refused = await tools["remove"].ainvoke({"path": f"jobs://{job_id}"})
        assert "仍在运行" in refused
        stopped = await tools["remove"].ainvoke({"path": f"jobs://{job_id}/process"})
        assert "终止" in stopped or "结束" in stopped
        waited = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 10})
        assert "取消" in waited
        removed = await tools["remove"].ainvoke({"path": f"jobs://{job_id}"})
        assert "已删除" in removed
    finally:
        await runtime.aclose()


async def test_job_timeout_marks_timed_out(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke(
            {"command": "import time; time.sleep(30)", "language": "python", "timeout": 1}
        )
        job_id = _job_id(output)
        waited = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 10})
        assert "超时" in waited
    finally:
        await runtime.aclose()


async def test_python_job_reads_stdin(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke(
            {
                "command": "name=input()\nprint('hi', name)",
                "language": "python",
                "timeout": 30,
            }
        )
        job_id = _job_id(output)
        written = await runtime.vfs.write_async(f"/jobs/{job_id}/stdin", Text("bob\n"))
        assert written == "已写入 stdin"
        closed = await runtime.vfs.remove(f"/jobs/{job_id}/stdin")
        assert closed[0] is True
        waited = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 30})
        assert "已完成" in waited
        assert "hi bob" in await runtime.vfs.read_text(f"/jobs/{job_id}/output.md")
    finally:
        await runtime.aclose()


async def test_job_completion_notifier_and_artifact(workspace: Path, store) -> None:
    seen: list[object] = []
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"),
        workspace_root=workspace,
        artifacts=store,
        max_output_chars=0,
        job_notifier=lambda record: seen.append(record),
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke(
            {"command": f"{sys.executable} -c \"print('x' * 20)\"", "timeout": 10}
        )
        job_id = _job_id(output)
        waited = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 10})
        assert "完整输出" in waited
        assert seen and seen[0].id == job_id
        assert "artifact://fake_" in waited
    finally:
        await runtime.aclose()


async def test_wait_timeout_returns_snapshot(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke(
            {"command": "import time; time.sleep(30)", "language": "python", "timeout": 0}
        )
        job_id = _job_id(output)
        snapshot = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 0})
        assert "[Status: starting]" in snapshot or "[Status: running]" in snapshot
        await runtime.vfs.remove(f"/jobs/{job_id}/process")
    finally:
        await runtime.aclose()


async def test_aclose_terminates_running_job(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    output = await tools["job"].ainvoke(
        {"command": "import time; time.sleep(30)", "language": "python", "timeout": 0}
    )
    assert _job_id(output)
    await runtime.aclose()
    assert runtime._jobs is None


async def test_job_manager_limits_and_waiter_wakeup(workspace: Path, store) -> None:
    from liorium.core_tool.jobs.manager import JobManager
    from liorium.core_tool.jobs.models import JobSpec

    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    manager = JobManager(runtime, max_running=1, max_terminal_records=1)
    try:
        first = await manager.create(
            JobSpec(
                command=f'"{sys.executable}" -c "import time; time.sleep(30)"',
                cwd=workspace,
                timeout=0,
                shell="auto",
                language="shell",
                reminder="environment",
            )
        )
        with pytest.raises(RuntimeError, match="上限"):
            await manager.create(
                JobSpec(
                    command="echo x",
                    cwd=workspace,
                    timeout=10,
                    shell="auto",
                    language="shell",
                    reminder="environment",
                )
            )
        waiter = asyncio.create_task(manager.wait(first.id, None))
        await manager.cancel(first.id)
        assert await asyncio.wait_for(waiter, timeout=10) is not None
        assert manager.get(first.id) is not None
        assert await manager.remove_record(first.id) == (True, "已删除任务记录 job_1")

        for _ in range(2):
            record = await manager.create(
                JobSpec(
                    command="echo x",
                    cwd=workspace,
                    timeout=10,
                    shell="auto",
                    language="shell",
                    reminder="environment",
                )
            )
            await manager.wait(record.id, 10)
        assert len(manager.records()) == 1
    finally:
        await manager.aclose()
        await runtime.aclose()


async def test_wait_returns_none_after_record_deleted(workspace: Path, store) -> None:
    runtime = ToolRuntime(
        vfs=VirtualFileSystem(owner_id="test"), workspace_root=workspace, artifacts=store
    )
    tools = _tools(runtime)
    try:
        output = await tools["job"].ainvoke(
            {"command": "import time; time.sleep(30)", "language": "python", "timeout": 0}
        )
        job_id = _job_id(output)
        await tools["remove"].ainvoke({"path": f"jobs://{job_id}/process"})
        await tools["wait"].ainvoke({"job_id": job_id, "timeout": 10})
        await tools["remove"].ainvoke({"path": f"jobs://{job_id}"})
        result = await tools["wait"].ainvoke({"job_id": job_id, "timeout": 0})
        assert "不存在" in result
    finally:
        await runtime.aclose()
