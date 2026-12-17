"""manager / worker 端到端：真子进程、引用计数、超时、崩溃、prune。"""

from __future__ import annotations

import asyncio
import time

import processor_samples  # noqa: F401 - import 副作用：登记测试用 Processor
import psutil
import pytest
from liorium.processor import errors
from liorium.processor import protocol as proto
from liorium.processor.base import (
    read_setup_marker,
    resolve_data_dir,
    resolve_setup_dir,
    write_setup_marker,
)
from liorium.processor.manager import ProcessorManager

READY_TIMEOUT = 60.0
#: spawn/stop 回归上限：3.12+ ``Server.wait_closed()`` 等活跃控制连接会让启动永久挂起
SPAWN_REGRESSION_TIMEOUT = 20.0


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


async def test_real_worker_spawn_and_stop_finish_promptly(manager: ProcessorManager) -> None:
    """回归：3.12+ 的 ``Server.wait_closed()`` 会等活跃控制连接，spawn/teardown 不能挂。

    真子进程 + 当前解释器：启动、invoke、停止都必须在上限内完成；成功后不应留下
    listener 排空等待任务（见 ``ProcessorHandle._server_wait_tasks``）。
    """
    started = time.monotonic()
    lease = await manager.startRequire("TEST_ECHO", requirer="spawn-regression")
    try:
        await asyncio.wait_for(
            lease.wait_until_ready(timeout=SPAWN_REGRESSION_TIMEOUT),
            timeout=SPAWN_REGRESSION_TIMEOUT,
        )
        pid = lease.handle.pid
        assert pid is not None
        assert await lease.invoke({"n": 1}) == {"echo": {"n": 1}}
    finally:
        lease.release()

    await asyncio.wait_for(manager.stop("TEST_ECHO"), timeout=SPAWN_REGRESSION_TIMEOUT)
    elapsed = time.monotonic() - started
    assert elapsed < SPAWN_REGRESSION_TIMEOUT
    handle = manager.handle("TEST_ECHO")
    assert handle.state == "STOPPED"
    assert not psutil.pid_exists(int(pid))
    assert handle._server_wait_tasks == set()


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
    manager: ProcessorManager, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("LIORIUM_PROCESSOR_DATA", str(tmp_path / "data"))
    setup_a = resolve_setup_dir("TEST_FINGERPRINT", None, "1:a")
    setup_b = resolve_setup_dir("TEST_FINGERPRINT", None, "1:b")

    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "a"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert await lease.invoke({}) == {"tag": "a"}
    lease.release()
    await manager.stop("TEST_FINGERPRINT")

    handle = manager.handle("TEST_FINGERPRINT")
    assert handle.setup_dir == setup_a
    assert (setup_a / "setup_runs.txt").read_text(encoding="utf-8").count("setup") == 1
    assert read_setup_marker(setup_a)["fingerprint"] == "1:a"

    # 同一 config 再启动：marker 命中，不重跑 setup
    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "a"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    lease.release()
    await manager.stop("TEST_FINGERPRINT")
    assert handle.setup_dir == setup_a
    assert (setup_a / "setup_runs.txt").read_text(encoding="utf-8").count("setup") == 1

    # 指纹变化（config 变）→ 换到独立的 setup 目录并重跑
    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "b"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert await lease.invoke({}) == {"tag": "b"}
    lease.release()
    assert handle.setup_dir == setup_b != setup_a
    assert (setup_b / "setup_runs.txt").read_text(encoding="utf-8").count("setup") == 1
    assert read_setup_marker(setup_b)["fingerprint"] == "1:b"
    assert (setup_a / "setup_runs.txt").read_text(encoding="utf-8").count("setup") == 1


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
    handle = manager.handle("TEST_SLOW")
    async with manager.require("TEST_SLOW", requirer="t1") as lease:
        await lease.wait_until_ready(timeout=READY_TIMEOUT)
        results = await asyncio.gather(
            *(lease.invoke({"seq": i, "sleep": 0.05}, timeout=10) for i in range(1, 6))
        )
        assert [item["seq"] for item in results] == [1, 2, 3, 4, 5]

    lines = (handle.setup_dir / "seq.txt").read_text(encoding="utf-8").split()
    events = list(zip(lines[0::2], lines[1::2], strict=False))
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


# ── 多实例 ────────────────────────────────────────────────


async def test_named_instances_run_isolated_workers_and_configs(
    manager: ProcessorManager,
) -> None:
    first = await manager.startRequire(
        "TEST_STREAM", requirer="watch:a", config={"tag": "a"}, instance_id="watch:a"
    )
    second = await manager.startRequire(
        "TEST_STREAM", requirer="watch:b", config={"tag": "b"}, instance_id="watch:b"
    )
    await asyncio.gather(
        first.wait_until_ready(timeout=READY_TIMEOUT),
        second.wait_until_ready(timeout=READY_TIMEOUT),
    )

    handle_a = manager.handle("TEST_STREAM", "watch:a")
    handle_b = manager.handle("TEST_STREAM", "watch:b")
    assert first.handle is handle_a and second.handle is handle_b
    assert first.instance_id == "watch:a" and handle_a.instance_id == "watch:a"
    assert handle_a.pid != handle_b.pid
    assert handle_a.pid_alive and handle_b.pid_alive

    assert await first.invoke({}) == {"config": {"tag": "a"}, "pid": handle_a.pid}
    assert await second.invoke({}) == {"config": {"tag": "b"}, "pid": handle_b.pid}

    items_a = [item async for item in first.invoke_stream({"count": 4, "sleep": 0.01})]
    items_b = [item async for item in second.invoke_stream({"count": 3, "sleep": 0.01})]
    assert [item["i"] for item in items_a] == [0, 1, 2, 3]
    assert [item["i"] for item in items_b] == [0, 1, 2]
    assert {item["tag"] for item in items_a} == {"a"}
    assert {item["tag"] for item in items_b} == {"b"}
    assert {item["pid"] for item in items_a} == {handle_a.pid}
    assert {item["pid"] for item in items_b} == {handle_b.pid}

    # setup 按指纹隔离：不同 config → 不同目录、各自跑过一次
    assert handle_a.setup_dir != handle_b.setup_dir
    assert handle_a.fingerprint != handle_b.fingerprint
    assert (handle_a.setup_dir / "pid.txt").read_text(encoding="utf-8") == str(handle_a.pid)
    assert (handle_b.setup_dir / "pid.txt").read_text(encoding="utf-8") == str(handle_b.pid)

    rows = {
        row["instance_id"]: row for row in manager.status() if row["name"] == "TEST_STREAM"
    }
    assert set(rows) == {"watch:a", "watch:b"}
    assert rows["watch:a"]["state"] == "ACTIVE"
    assert rows["watch:a"]["setup_dir"] == str(handle_a.setup_dir)
    assert rows["watch:a"]["config"] == {"tag": "a"}

    first.release()
    second.release()


async def test_shared_instance_and_same_fingerprint_reuse_one_setup(
    manager: ProcessorManager, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("LIORIUM_PROCESSOR_DATA", str(tmp_path / "data"))
    shared = await manager.startRequire("TEST_ECHO", requirer="t1")
    named = await manager.startRequire("TEST_ECHO", requirer="watch", instance_id="watch:9")
    await asyncio.gather(
        shared.wait_until_ready(timeout=READY_TIMEOUT),
        named.wait_until_ready(timeout=READY_TIMEOUT),
    )

    handle_shared = manager.handle("TEST_ECHO")
    handle_named = manager.handle("TEST_ECHO", "watch:9")
    assert handle_shared.instance_id == "shared"
    assert handle_named.instance_id == "watch:9"
    assert handle_shared.pid != handle_named.pid
    # 同指纹并发启动：锁 + 二次判定保证 setup 只跑一次
    assert handle_shared.setup_dir == handle_named.setup_dir
    runs = (handle_shared.setup_dir / "setup_runs.txt").read_text(encoding="utf-8")
    assert runs.count("setup") == 1
    assert read_setup_marker(handle_shared.setup_dir)["fingerprint"] == handle_named.fingerprint

    assert await shared.invoke({"n": 1}) == {"echo": {"n": 1}}
    assert await named.invoke({"n": 2}) == {"echo": {"n": 2}}

    await manager.stop("TEST_ECHO")  # 不指定 instance → 停全部实例
    assert handle_shared.state == "STOPPED"
    assert handle_named.state == "STOPPED"


async def test_legacy_setup_dir_only_reused_when_marker_matches(
    manager: ProcessorManager, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("LIORIUM_PROCESSOR_DATA", str(tmp_path / "data"))
    legacy = resolve_data_dir("TEST_FINGERPRINT", None)
    setup_a = resolve_setup_dir("TEST_FINGERPRINT", None, "1:a")
    legacy.mkdir(parents=True, exist_ok=True)
    write_setup_marker(legacy, "1:a")
    (legacy / "artifact.txt").write_text("old-a", encoding="utf-8")

    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "a"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    handle = manager.handle("TEST_FINGERPRINT")
    assert handle.setup_dir == setup_a
    assert (setup_a / "artifact.txt").read_text(encoding="utf-8") == "old-a"
    assert not (setup_a / "setup_runs.txt").exists()  # 已验证的旧目录不再重跑 setup
    lease.release()
    await manager.stop("TEST_FINGERPRINT")

    # 旧 marker 与当前指纹不符 → 不复用，重跑 setup
    setup_b = resolve_setup_dir("TEST_FINGERPRINT", None, "1:b")
    write_setup_marker(legacy, "1:zzz")
    (legacy / "artifact.txt").write_text("old-z", encoding="utf-8")
    lease = await manager.startRequire("TEST_FINGERPRINT", requirer="t1", config={"tag": "b"})
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    assert handle.setup_dir == setup_b
    assert (setup_b / "setup_runs.txt").read_text(encoding="utf-8").count("setup") == 1
    assert not (setup_b / "artifact.txt").exists()
    assert (legacy / "artifact.txt").read_text(encoding="utf-8") == "old-z"
    lease.release()


async def test_require_and_stop_are_instance_scoped(manager: ProcessorManager) -> None:
    first = await manager.startRequire(
        "TEST_STREAM", requirer="watch", config={"tag": "a"}, instance_id="a"
    )
    second = await manager.startRequire(
        "TEST_STREAM", requirer="watch", config={"tag": "b"}, instance_id="b"
    )
    await asyncio.gather(
        first.wait_until_ready(timeout=READY_TIMEOUT),
        second.wait_until_ready(timeout=READY_TIMEOUT),
    )
    handle_a = manager.handle("TEST_STREAM", "a")
    handle_b = manager.handle("TEST_STREAM", "b")

    await manager.endRequire("TEST_STREAM", "watch", instance_id="a")
    assert handle_a.refcount == 0
    assert handle_b.refcount == 1

    pid_a, pid_b = handle_a.pid, handle_b.pid
    await manager.stop("TEST_STREAM", instance_id="a")
    assert handle_a.state == "STOPPED"
    assert handle_b.state == "ACTIVE"
    await _wait_for(lambda: not psutil.pid_exists(int(pid_a)), 5.0)
    assert not psutil.pid_exists(int(pid_a))
    assert psutil.pid_exists(int(pid_b))
    assert await second.invoke({}) == {"config": {"tag": "b"}, "pid": pid_b}

    with pytest.raises(errors.ProcessorLeaseError):
        await manager.endRequire("TEST_STREAM", "nobody", instance_id="b")
    second.release()


# ── 流式调用 ──────────────────────────────────────────────


async def test_stream_items_are_ordered_and_complete_normally(
    manager: ProcessorManager,
) -> None:
    lease = await manager.startRequire("TEST_STREAM", requirer="watch", instance_id="s")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    handle = lease.handle
    pid = handle.pid

    items = [item async for item in lease.invoke_stream({"count": 5, "sleep": 0.01})]
    assert [item["i"] for item in items] == [0, 1, 2, 3, 4]
    assert handle._streams == {}
    assert handle.state == "ACTIVE"
    assert handle.pid == pid and psutil.pid_exists(int(pid))
    assert handle.status()["streams_total"] == 1
    assert handle.status()["streams_failed"] == 0

    # 正常结束后 worker 仍可服务普通 invoke 与下一次流
    assert await lease.invoke({"probe": 1}) == {"config": {}, "pid": pid}
    again = [item async for item in lease.invoke_stream({"count": 2})]
    assert [item["i"] for item in again] == [0, 1]
    await manager.stop("TEST_STREAM", instance_id="s")
    lease.release()


async def test_stream_parent_queue_is_bounded(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_STREAM", requirer="watch", instance_id="s")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    call = lease.invoke_stream({"count": 300})
    assert (await call.__anext__())["i"] == 0
    await asyncio.sleep(0.5)

    states = list(lease.handle._streams.values())
    assert len(states) == 1
    limit = processor_samples.StreamProcessor.STREAM_QUEUE_SIZE
    assert states[0].queue.qsize() <= limit
    assert lease.handle.status()["streams_active"] == 1

    await call.aclose()
    assert lease.handle._streams == {}
    await manager.stop("TEST_STREAM", instance_id="s")
    lease.release()


async def test_closing_one_stream_does_not_affect_other_instances(
    manager: ProcessorManager,
) -> None:
    first = await manager.startRequire(
        "TEST_STREAM", requirer="watch:a", config={"tag": "a"}, instance_id="a"
    )
    second = await manager.startRequire(
        "TEST_STREAM", requirer="watch:b", config={"tag": "b"}, instance_id="b"
    )
    shared = await manager.startRequire("TEST_ECHO", requirer="t1")
    await asyncio.gather(
        first.wait_until_ready(timeout=READY_TIMEOUT),
        second.wait_until_ready(timeout=READY_TIMEOUT),
        shared.wait_until_ready(timeout=READY_TIMEOUT),
    )
    handle_a = manager.handle("TEST_STREAM", "a")
    handle_b = manager.handle("TEST_STREAM", "b")
    handle_shared = manager.handle("TEST_ECHO")

    call_a = first.invoke_stream({"count": 1000, "sleep": 0.02})
    assert (await call_a.__anext__())["tag"] == "a"
    call_b = second.invoke_stream({"count": 1000, "sleep": 0.02})
    assert (await call_b.__anext__())["tag"] == "b"
    pid_a, pid_b = handle_a.pid, handle_b.pid

    await call_a.aclose()
    assert handle_a.state == "ACTIVE"
    assert handle_a.pid == pid_a
    assert handle_a._streams == {}
    assert handle_a.last_error is None  # 协作取消不是错误
    assert handle_a.status()["streams_cancelled"] == 1

    # 另一实例的流继续产出，shared 实例照常服务
    assert (await call_b.__anext__())["tag"] == "b"
    assert await shared.invoke({"n": 7}) == {"echo": {"n": 7}}
    assert handle_shared.state == "ACTIVE"

    await call_b.aclose()
    assert handle_b.state == "ACTIVE"
    assert handle_b.pid == pid_b
    first.release()
    second.release()
    shared.release()


async def test_stream_cancel_timeout_kills_only_that_instance(
    manager: ProcessorManager,
) -> None:
    first = await manager.startRequire(
        "TEST_STREAM_STUBBORN", requirer="watch:a", config={"tag": "a"}, instance_id="a"
    )
    second = await manager.startRequire(
        "TEST_STREAM_STUBBORN", requirer="watch:b", config={"tag": "b"}, instance_id="b"
    )
    shared = await manager.startRequire("TEST_ECHO", requirer="t1")
    await asyncio.gather(
        first.wait_until_ready(timeout=READY_TIMEOUT),
        second.wait_until_ready(timeout=READY_TIMEOUT),
        shared.wait_until_ready(timeout=READY_TIMEOUT),
    )
    handle_a = manager.handle("TEST_STREAM_STUBBORN", "a")
    handle_b = manager.handle("TEST_STREAM_STUBBORN", "b")
    handle_shared = manager.handle("TEST_ECHO")

    call_a = first.invoke_stream({"hold": 30.0})
    assert (await call_a.__anext__())["i"] == 0
    call_b = second.invoke_stream({"hold": 30.0})
    assert (await call_b.__anext__())["i"] == 0
    pid_a, pid_b = handle_a.pid, handle_b.pid

    started = time.monotonic()
    await call_a.aclose()
    elapsed = time.monotonic() - started
    assert elapsed >= 0.25  # 先等 STREAM_CANCEL_TIMEOUT，再 kill
    assert elapsed < 15.0

    assert handle_a.state == "STOPPED"
    assert "流式取消超时" in (handle_a.last_error or "")
    await _wait_for(lambda: not psutil.pid_exists(int(pid_a)), 5.0)
    assert not psutil.pid_exists(int(pid_a))

    # 只有被取消的实例被 kill：另一实例与 shared 都还活着
    assert handle_b.state == "ACTIVE" and handle_b.pid == pid_b
    assert psutil.pid_exists(int(pid_b))
    assert handle_shared.state == "ACTIVE"
    assert await shared.invoke({"n": 3}) == {"echo": {"n": 3}}

    await call_b.aclose()
    assert handle_b.state == "STOPPED"

    # 该实例仍可按同一 config 重启（setup marker 命中，不重跑）
    first.release()
    restarted = await manager.startRequire(
        "TEST_STREAM_STUBBORN", requirer="watch:a2", config={"tag": "a"}, instance_id="a"
    )
    await restarted.wait_until_ready(timeout=READY_TIMEOUT)
    assert handle_a.state == "ACTIVE"
    assert handle_a.pid != pid_a
    assert (await restarted.invoke({}))["pid"] == handle_a.pid
    restarted.release()
    second.release()
    shared.release()


async def test_stream_sequence_violation_fails_the_stream(manager: ProcessorManager) -> None:
    lease = await manager.startRequire("TEST_STREAM", requirer="watch", instance_id="s")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    handle = lease.handle
    call = lease.invoke_stream({"count": 100, "sleep": 0.01})
    assert (await call.__anext__())["i"] == 0

    state = next(iter(handle._streams.values()))
    await handle._dispatch(
        proto.StreamItem(
            req_id=state.req_id, sequence=state.expected_sequence + 5, value="bogus"
        )
    )
    with pytest.raises(errors.ProcessorFrameError):
        for _ in range(16):
            await call.__anext__()
    assert handle._streams == {}
    await manager.stop("TEST_STREAM", instance_id="s")
    lease.release()


async def test_invoke_stream_requires_acquired_lease_and_active_worker(
    manager: ProcessorManager,
) -> None:
    lease = manager.require("TEST_STREAM", requirer="t1")
    with pytest.raises(errors.ProcessorLeaseError):
        lease.invoke_stream({})

    await lease.acquire()
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    await manager.stop("TEST_STREAM")
    call = lease.invoke_stream({})
    with pytest.raises(errors.ProcessorNotReadyError):
        await call.__anext__()
    lease.release()


async def test_status_and_prune_cover_all_instances(manager: ProcessorManager) -> None:
    first = await manager.startRequire(
        "TEST_STREAM", requirer="watch", config={"tag": "a"}, instance_id="a"
    )
    second = await manager.startRequire(
        "TEST_STREAM", requirer="watch", config={"tag": "b"}, instance_id="b"
    )
    await asyncio.gather(
        first.wait_until_ready(timeout=READY_TIMEOUT),
        second.wait_until_ready(timeout=READY_TIMEOUT),
    )
    rows = {
        row["instance_id"]: row for row in manager.status() if row["name"] == "TEST_STREAM"
    }
    assert set(rows) == {"a", "b"}
    assert rows["a"]["config"] == {"tag": "a"}
    assert rows["b"]["config"] == {"tag": "b"}

    first.release()
    second.release()
    report = await manager.prune(timeout=0.0, whitelist=["TEST_STREAM"])
    assert {(item["instance_id"], item["action"]) for item in report.items} == {
        ("a", "stopped"),
        ("b", "stopped"),
    }
    assert manager.handle("TEST_STREAM", "a").state == "STOPPED"
    assert manager.handle("TEST_STREAM", "b").state == "STOPPED"


async def test_stop_signals_active_stream_and_worker_exits(
    manager: ProcessorManager,
) -> None:
    lease = await manager.startRequire("TEST_STREAM", requirer="watch", instance_id="s")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    handle = lease.handle
    call = lease.invoke_stream({"count": 1000, "sleep": 0.02})
    assert (await call.__anext__())["i"] == 0
    pid = handle.pid

    started = time.monotonic()
    await manager.stop("TEST_STREAM")
    assert time.monotonic() - started < 10.0
    assert handle.state == "STOPPED"
    await _wait_for(lambda: not psutil.pid_exists(int(pid)), 5.0)
    assert not psutil.pid_exists(int(pid))

    with pytest.raises(errors.ProcessorError):
        for _ in range(16):
            await call.__anext__()
    lease.release()


async def test_stream_without_hook_fails_structurally_and_worker_survives(
    manager: ProcessorManager,
) -> None:
    lease = await manager.startRequire("TEST_ECHO", requirer="t1")
    await lease.wait_until_ready(timeout=READY_TIMEOUT)
    call = lease.invoke_stream({})
    with pytest.raises(errors.ProcessorInvokeError) as excinfo:
        await call.__anext__()
    assert excinfo.value.error_type == "NotImplementedError"
    assert lease.handle.state == "ACTIVE"
    assert lease.handle._streams == {}
    assert await lease.invoke({"n": 1}) == {"echo": {"n": 1}}
    lease.release()
