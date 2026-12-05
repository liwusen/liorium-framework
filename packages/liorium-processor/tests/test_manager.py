"""manager / worker 端到端：真子进程、引用计数、超时、崩溃、prune。"""

from __future__ import annotations

import asyncio

import psutil
import pytest

import processor_samples  # noqa: F401 - import 副作用：登记测试用 Processor
from liorium.processor import errors
from liorium.processor.base import read_setup_marker, resolve_data_dir
from liorium.processor.manager import ProcessorManager

READY_TIMEOUT = 60.0


@pytest.fixture
async def manager():
    """每个用例独立的 ProcessorManager；退出时统一 shutdown。"""
    instance = ProcessorManager()
    try:
        yield instance
    finally:
        await instance.shutdown()


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)


# ── 生命周期 ──────────────────────────────────────────────


async def test_lifecycle_status_invoke_and_release(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_ECHO", requirer="t1")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)

    snapshot = manager.handle("TEST_ECHO").status()
    assert snapshot["state"] == "ACTIVE"
    assert snapshot["owner"] == "test"
    assert snapshot["refcount"] == 1
    assert snapshot["holders"] == {"t1": 1}
    assert snapshot["pid"] and snapshot["pid_alive"] is True
    assert snapshot["setup_done"] is True
    assert snapshot["uptime_seconds"] is not None

    assert await lease.invoke({"n": 1}) == {"echo": {"n": 1}}
    assert manager.handle("TEST_ECHO").invokes_total == 1

    # stdout 与 ctx.log 都被采集（stdout 行到达略晚，等一小会儿）
    for _ in range(40):
        logs = await lease.get_log()
        if any(item["source"] == "stdout" for item in logs) and any(
            item["message"] == "echo 已 start" for item in logs
        ):
            break
        await asyncio.sleep(0.05)
    assert any(item["message"] == "echo 已 start" for item in logs)
    assert any(
        item["source"] == "stdout" and "stdout 也能被采集" in item["message"] for item in logs
    )

    lease.release()
    assert manager.handle("TEST_ECHO").refcount == 0
    assert manager.handle("TEST_ECHO").state == "ACTIVE"  # 归零不自动停，交给 prune


async def test_setup_marker_skips_rerun_and_fingerprint_change_reruns(
    manager: ProcessorManager,
) -> None:
    data_dir = resolve_data_dir("TEST_FINGERPRINT", None)
    runs_file = data_dir / "setup_runs.txt"

    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "a"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert await lease.invoke({}) == {"tag": "a"}
    lease.release()
    await manager.stop("TEST_FINGERPRINT")

    assert runs_file.read_text(encoding="utf-8").count("setup") == 1
    assert read_setup_marker(data_dir)["fingerprint"] == "1:a"

    # 同一 config 再启动：marker 命中，不重跑 setup
    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "a"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    lease.release()
    await manager.stop("TEST_FINGERPRINT")
    assert runs_file.read_text(encoding="utf-8").count("setup") == 1

    # 指纹变化（config 变）→ setup 重跑
    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "b"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert await lease.invoke({}) == {"tag": "b"}
    lease.release()
    assert runs_file.read_text(encoding="utf-8").count("setup") == 2
    assert read_setup_marker(data_dir)["fingerprint"] == "1:b"


async def test_setup_and_start_failures_surface_start_error(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_FAIL_SETUP", requirer="t1")
    with pytest.raises(errors.ProcessorStartError) as excinfo:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert "模型下载失败" in str(excinfo.value)
    assert "模型下载失败" in (manager.handle("TEST_FAIL_SETUP").last_error or "")
    assert manager.handle("TEST_FAIL_SETUP").state == "STOPPED"
    assert any(
        "ValueError" in item["message"]
        for item in await manager.handle("TEST_FAIL_SETUP").get_log(level="ERROR")
    )
    lease.release()

    lease = await manager.startRequire("TEST_FAIL_START", requirer="t1")
    with pytest.raises(errors.ProcessorStartError) as excinfo:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert "权重文件损坏" in str(excinfo.value)
    assert manager.handle("TEST_FAIL_START").state == "STOPPED"
    lease.release()


async def test_start_timeout_is_reported_as_start_error(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_SLOW_START", requirer="t1")
    with pytest.raises(errors.ProcessorStartError) as excinfo:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert "start 超时" in str(excinfo.value)
    assert manager.handle("TEST_SLOW_START").state == "STOPPED"
    lease.release()


async def test_handshake_token_mismatch_raises_start_error(
    manager: ProcessorManager, monkeypatch
) -> None:
    """握手 token 校验失败必须报 ProcessorStartError，而不是无限等就绪。"""
    monkeypatch.setattr(
        "liorium.processor.manager.secrets.compare_digest", lambda *_args, **_kwargs: False
    )
    lease = await manager.startRequire("TEST_ECHO", requirer="t1")
    with pytest.raises(errors.ProcessorStartError) as excinfo:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert "握手" in str(excinfo.value)
    assert manager.handle("TEST_ECHO").state == "STOPPED"
    lease.release()


async def test_invoke_requires_active_state(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_ECHO", requirer="t1")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    await manager.stop("TEST_ECHO")
    with pytest.raises(errors.ProcessorNotReadyError):
        await lease.invoke({"n": 1})
    lease.release()


async def test_shutdown_stops_all_workers(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_ECHO", requirer="t1")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    pid = manager.handle("TEST_ECHO").pid

    await manager.shutdown()

    snapshot = manager.handle("TEST_ECHO").status()
    assert snapshot["state"] == "STOPPED"
    assert snapshot["pid"] is None
    assert not psutil.pid_exists(int(pid))


# ── 引用计数 / lease ──────────────────────────────────────


async def test_reference_counting_reuses_one_start_and_end_require(
    manager: ProcessorManager,
) -> None:
    first = await manager.startRequire("TEST_ECHO", requirer="chat")
    second = await manager.startRequire("TEST_ECHO", requirer="chat")
    third = await manager.startRequire("TEST_ECHO", requirer="ui")

    handle = manager.handle("TEST_ECHO")
    assert handle.refcount == 3
    assert handle.holders == {"chat": 2, "ui": 1}
    start_task = handle._start_task
    assert start_task is not None
    await first.wait_until_ready(timeout=READY_TIMEOUT)
    assert handle._start_task is start_task  # 三次 acquire 复用同一次启动
    assert second.handle is handle and third.handle is handle

    await manager.endRequire("TEST_ECHO", "chat")
    await manager.endRequire("TEST_ECHO", "chat")
    await manager.endRequire("TEST_ECHO", "ui")
    assert handle.refcount == 0
    assert handle.holders == {}
    assert handle.idle_since is not None

    with pytest.raises(errors.ProcessorLeaseError):
        await manager.endRequire("TEST_ECHO", "nobody")


async def test_lease_lifecycle_errors(manager: ProcessorManager) -> None:
    lease = manager.require("TEST_ECHO", requirer="chat")
    with pytest.raises(errors.ProcessorLeaseError):
        lease.release()  # 未 acquire 就 release

    await lease.acquire()
    with pytest.raises(errors.ProcessorLeaseError):
        await lease.acquire()  # 重复 acquire
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    lease.release()
    with pytest.raises(errors.ProcessorLeaseError):
        lease.release()  # 重复 release
    with pytest.raises(errors.ProcessorLeaseError):
        await lease.invoke({"n": 1})  # 已 release 的 lease 不能再用


async def test_async_with_releases_reference(manager: ProcessorManager) -> None:
    async with manager.require("TEST_ECHO", requirer="ws:1") as lease:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
        assert manager.handle("TEST_ECHO").holders == {"ws:1": 1}
    assert manager.handle("TEST_ECHO").refcount == 0


# ── 崩溃 / 超时 / config ──────────────────────────────────


async def test_invoke_error_keeps_worker_alive(manager: ProcessorManager) -> None:
    async with manager.require("TEST_BOOM", requirer="t1") as lease:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
        with pytest.raises(errors.ProcessorInvokeError) as excinfo:
            await lease.invoke("boom")
        assert excinfo.value.error_type == "ValueError"
        assert "输入不合法" in excinfo.value.traceback_text
        assert manager.handle("TEST_BOOM").state == "ACTIVE"
        assert await lease.invoke("fine") == {"ok": "fine"}


async def test_worker_crash_fails_inflight_and_restart_works(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_CRASH", requirer="t1")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    pid = manager.handle("TEST_CRASH").pid

    with pytest.raises(errors.ProcessorCrashedError) as excinfo:
        await asyncio.wait_for(lease.invoke("die"), 30)
    assert excinfo.value.exit_code == 7

    handle = manager.handle("TEST_CRASH")
    assert handle.state == "STOPPED"
    assert "7" in (handle.last_error or "")

    await manager.endRequire("TEST_CRASH", "t1")
    lease = await manager.startRequire("TEST_CRASH", requirer="t1")  # 崩溃后重新 require 才重启
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert manager.handle("TEST_CRASH").pid != pid
    assert await lease.invoke("hello") == {"ok": "hello"}
    lease.release()


async def test_invoke_timeout_recycles_worker(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_SLOW", requirer="t1")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    pid = manager.handle("TEST_SLOW").pid

    with pytest.raises(errors.ProcessorTimeoutError) as excinfo:
        await lease.invoke({"seq": 1, "sleep": 5.0}, timeout=0.5)
    assert excinfo.value.phase == "invoke"

    handle = manager.handle("TEST_SLOW")
    assert handle.state == "STOPPED"
    assert "invoke 超时" in (handle.last_error or "")
    await _wait_for(lambda: not psutil.pid_exists(int(pid)), 5.0)
    assert not psutil.pid_exists(int(pid))
    lease.release()


async def test_invoke_is_fifo_and_serial(manager: ProcessorManager) -> None:
    data_dir = resolve_data_dir("TEST_SLOW", None)
    async with manager.require("TEST_SLOW", requirer="t1") as lease:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
        results = await asyncio.gather(
            *(lease.invoke({"seq": i, "sleep": 0.05}, timeout=10) for i in range(1, 6))
        )
        assert [item["seq"] for item in results] == [1, 2, 3, 4, 5]

    lines = (data_dir / "seq.txt").read_text(encoding="utf-8").split()
    events = list(zip(lines[0::2], lines[1::2]))
    expected = [(kind, str(i)) for i in range(1, 6) for kind in ("start", "end")]
    assert events == expected


async def test_config_mismatch_raises_and_change_restarts(manager: ProcessorManager) -> None:
    first = await manager.startRequire(
        "TEST_CONFIG_ECHO", requirer="chat", config={"langs": ["en"]}
    )
    await first.wait_until_ready(timeout=READY_TIMEOUT)
    first_pid = manager.handle("TEST_CONFIG_ECHO").pid
    assert await first.invoke({}) == {"config": {"langs": ["en"]}}

    with pytest.raises(errors.ProcessorConfigMismatchError):
        await manager.startRequire(
            "TEST_CONFIG_ECHO", requirer="other", config={"langs": ["ch_sim"]}
        )
    assert manager.handle("TEST_CONFIG_ECHO").config == {"langs": ["en"]}
    first.release()

    lease = await manager.startRequire(
        "TEST_CONFIG_ECHO", requirer="chat", config={"langs": ["ch_sim", "en"]}
    )
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert await lease.invoke({}) == {"config": {"langs": ["ch_sim", "en"]}}
    assert manager.handle("TEST_CONFIG_ECHO").pid != first_pid
    lease.release()


# ── prune ─────────────────────────────────────────────────


async def test_prune_reports_and_recycles_idle_worker(manager: ProcessorManager) -> None:
    report = await manager.prune(timeout=0.0, whitelist=["TEST_ECHO"])
    assert report.as_dict() == {
        "timeout": 0.0,
        "items": [{"name": "TEST_ECHO", "action": "skipped", "reason": "already stopped"}],
    }

    lease = await manager.startRequire("TEST_ECHO", requirer="chat")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    report = await manager.prune(timeout=0.0, whitelist=["TEST_ECHO"])
    assert report.items[0]["action"] == "skipped"
    assert "referenced by" in report.items[0]["reason"]
    assert manager.handle("TEST_ECHO").state == "ACTIVE"
    lease.release()

    report = await manager.prune(timeout=60.0, whitelist=["TEST_ECHO"])
    assert report.items[0]["action"] == "skipped"
    assert "idle" in report.items[0]["reason"]
    assert manager.handle("TEST_ECHO").state == "ACTIVE"

    pid = manager.handle("TEST_ECHO").pid
    report = await manager.prune(timeout=0.0, whitelist=["TEST_ECHO"])
    assert report.as_dict()["timeout"] == 0.0
    assert report.items[0]["action"] == "stopped"
    snapshot = manager.handle("TEST_ECHO").status()
    assert snapshot["state"] == "STOPPED"
    assert snapshot["pid"] is None
    assert not psutil.pid_exists(int(pid))

    with pytest.raises(errors.ProcessorNotFoundError):
        await manager.prune(timeout=0.0, whitelist=["NOT_REGISTERED"])


async def test_prune_loop_reads_settings_and_recycles(
    manager: ProcessorManager, monkeypatch
) -> None:
    lease = await manager.startRequire("TEST_ECHO", requirer="chat")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    lease.release()

    monkeypatch.setenv("LIORIUM_PROCESSOR_PRUNE_INTERVAL", "0.1")
    monkeypatch.setenv("LIORIUM_PROCESSOR_IDLE_TIMEOUT", "0")
    task = asyncio.create_task(manager.prune_loop())
    try:
        await _wait_for(lambda: manager.handle("TEST_ECHO").state == "STOPPED", 10.0)
        assert manager.handle("TEST_ECHO").state == "STOPPED"
    finally:
        task.cancel()
        await task  # prune_loop 自己吞掉 CancelledError 后正常返回


# ── 插件入口 ──────────────────────────────────────────────


async def test_plugin_api_acquires_waits_and_releases(
    manager: ProcessorManager, monkeypatch
) -> None:
    from liorium.processor import plugin_api

    monkeypatch.setattr(plugin_api, "get_processor_manager", lambda: manager)

    assert await plugin_api.invoke_processor("TEST_ECHO", {"n": 1}, requirer="plug") == {
        "echo": {"n": 1}
    }
    assert manager.handle("TEST_ECHO").refcount == 0  # 引用已归还，不会泄漏

    with pytest.raises(errors.ProcessorStartError):
        await plugin_api.invoke_processor("TEST_FAIL_START", {}, requirer="plug")
    assert manager.handle("TEST_FAIL_START").refcount == 0

    with pytest.raises(errors.ProcessorNotFoundError):
        await plugin_api.invoke_processor("NOPE", {}, requirer="plug")

    status = plugin_api.processor_status("TEST_ECHO")
    assert status["name"] == "TEST_ECHO" and "last_error" in status
