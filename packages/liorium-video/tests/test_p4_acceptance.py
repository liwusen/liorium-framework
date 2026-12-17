"""P4 验收：真实 VIDEO 子进程、交付语义、ASR 时间戳回退与过期降级。

覆盖计划 §13 P4 的验收条目（每条都在这里被执行，而不是靠读源码推断）：

- 真实 ``VIDEO`` worker（``ProcessorManager`` 子进程）端到端：ffmpeg 短视频 +
  合成音轨 + Realm 侧假 ASR，离线 ``process`` 零 push、只返回一份 manifest；
- 真实 worker 的实时 watch：源自然结束后 worker / staging / gate / 活动槽位全部
  释放，通知固定 ``MAJOR + AUTO + flags=0``（没有 BATCHED / 定时合批）；
- 真实 worker 的多源并行与硬取消：``unwatch`` 只杀目标实例，另一个 watch 继续跑；
- 实时通知不经过 Agile gateway（``push`` 一次都不调），手工 muted 释放 gate 且
  下一条带遗漏范围；没有事件就不重推（无定时器）；
- ASR 有无句段时间：``segments=None`` 回退整槽区间，``segments=()`` 不伪造时间，
  有时间时按槽位起点平移并裁剪；
- TTL 到期后同一 ``stream://`` URI 在 VFS 上干净消失（可被读取方安全降级）。
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from liorium.core.errors import NodeNotFoundError
from liorium.core.types import Image
from liorium.processor.manager import ProcessorManager
from liorium.speech import Transcript, TranscriptSegment
from liorium.video import realm as realm_module
from liorium.video.realm import _PendingNotification
from video_helpers import (
    FakeHost,
    ensure_worker_paths,
    ffmpeg_available,
    make_short_video,
    realtime_segment_item,
    start_realm,
    wait_until,
)

requires_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")

HTTP_POLICY = {"allowed_schemes": ["file", "camera", "screen", "http"]}


# ---------------------------------------------------------------------------
# 真子进程 / 本地 HTTP“实时流”道具
# ---------------------------------------------------------------------------


@pytest.fixture
async def real_manager(monkeypatch: pytest.MonkeyPatch) -> ProcessorManager:
    """每个用例独立的管理器（不污染进程级单例，也不复用别处绑过的 loop）。"""

    manager = ProcessorManager()
    monkeypatch.setattr("liorium.processor.get_processor_manager", lambda: manager)
    try:
        yield manager
    finally:
        await manager.shutdown()


_STREAMABLE_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
_STREAM_REMUX_LOCK = threading.Lock()


def _streamable_media(path: Path, cache_dir: Path) -> Path:
    """把普通 MP4 重封装成 moov 前置的 fragmented MP4。

    普通 MP4 的 moov 常在文件尾；HTTP 服务不支持 Range 时 FFmpeg 无法回退
    seek，会把一条完全合法的“实时流”判成坏流。真实实时流是顺序可解码的，
    所以这里保持非 seekable 的语义，只把素材换成流式封装。
    """

    if path.suffix.lower() not in _STREAMABLE_SUFFIXES:
        return path
    stat = path.stat()
    key = hashlib.sha1(
        f"{path.resolve().as_posix()}|{stat.st_size}|{stat.st_mtime_ns}".encode()
    ).hexdigest()[:20]
    destination = cache_dir / f"{key}.frag{path.suffix.lower()}"
    if destination.is_file():
        return destination
    with _STREAM_REMUX_LOCK:
        if destination.is_file():
            return destination
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:  # pragma: no cover - requires_ffmpeg 已拦截
            return path
        partial = cache_dir / f"{key}.part{path.suffix.lower()}"
        completed = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-movflags",
                "+frag_keyframe+empty_moov+default_base_moof",
                "-f",
                "mp4",
                str(partial),
            ],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if completed.returncode != 0 or not partial.is_file():
            partial.unlink(missing_ok=True)
            return path
        os.replace(partial, destination)
    return destination


class _MediaHandler(http.server.SimpleHTTPRequestHandler):
    """按字节限速的静态视频服务：把本地 mp4 伪装成一条持续流。"""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆写签名
        return None

    def _serving_path(self) -> str:
        path = self.translate_path(self.path)
        cache = getattr(self.server, "stream_cache", None)
        if cache is not None and os.path.isfile(path):
            return str(_streamable_media(Path(path), Path(cache)))
        return path

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
        throttle = float(getattr(self.server, "throttle_bps", 0.0) or 0.0)
        if throttle <= 0:
            return super().do_GET()
        path = self._serving_path()
        if not os.path.isfile(path):
            self.send_error(404, "not found")
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        chunk = 8192
        delay = chunk / throttle
        try:
            with open(path, "rb") as handle:
                while True:
                    payload = handle.read(chunk)
                    if not payload:
                        break
                    self.wfile.write(payload)
                    self.wfile.flush()
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


@contextlib.contextmanager
def serve_media(root: Path, *, throttle_bps: float = 0.0):
    handler = functools.partial(_MediaHandler, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.throttle_bps = throttle_bps  # type: ignore[attr-defined]
    with tempfile.TemporaryDirectory(
        prefix="liorium-stream-", ignore_cleanup_errors=True
    ) as cache:
        server.stream_cache = cache  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


def _stop_worker(manager: ProcessorManager, handle_name: str, instance_id: str) -> None:
    handle = manager.handle(handle_name, instance_id)
    assert handle.state == "STOPPED", handle.status()
    assert handle.pid is None or not psutil.pid_exists(int(handle.pid)), handle.status()


def _vfs_path(uri: str) -> str:
    assert uri.startswith("stream://"), uri
    return uri.replace("stream://", "/", 1)


# ---------------------------------------------------------------------------
# 真实 VIDEO 子进程
# ---------------------------------------------------------------------------


@requires_ffmpeg
async def test_real_worker_offline_process_zero_push_one_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_manager: ProcessorManager
) -> None:
    """ffmpeg 短视频 + 假 ASR：process 全程零 push，只落一份 manifest，VFS 可读图。"""

    ensure_worker_paths(monkeypatch)
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.0)
    host = FakeHost()
    calls: list[tuple[str, str, str | None]] = []

    async def fake_transcribe(audio, *, filename, mime, config=None, provider=None):
        calls.append((filename, mime, provider))
        return Transcript(
            text="离线文本",
            language="zh",
            segments=(TranscriptSegment(0, 100, "离线"), TranscriptSegment(100, 300, "文本")),
        )

    monkeypatch.setattr(realm_module, "transcribe", fake_transcribe)
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=None)
    try:
        result = await realm.process(
            str(media),
            "generic",
            {"asr": {"enabled": True, "provider": "whisper"}, "analysis_fps": 2},
        )
        # 离线：不触发任何 Agent 事件，一次返回有序清单。
        assert host.pushes == []
        assert result["segment_count"] >= 1
        assert result["manifest_uri"] == f"stream://results/{result['process_id']}/manifest.json"

        # 磁盘上同一 process 只有一份 manifest，staging 已清理。
        manifests = sorted((realm._store.root / "results").glob("*/manifest.json"))
        assert manifests == [realm._store.root / "results" / result["process_id"] / "manifest.json"]
        assert not (realm._store.root / ".staging" / result["process_id"]).exists()

        vfs = realm.mounts()["/stream"].vfs
        manifest = json.loads(await vfs.read_text(_vfs_path(result["manifest_uri"])))
        assert len(manifest["segments"]) == result["segment_count"]
        full_audio_uri = manifest["full_audio_uri"]
        assert full_audio_uri == f"stream://results/{result['process_id']}/media/audio.wav"
        full_audio = await vfs.read(_vfs_path(full_audio_uri))
        assert full_audio.mime == "audio/wav" and full_audio.data
        segment = manifest["segments"][0]

        # 代表帧必须可读；拼图不是单帧 Segment 的强制产物。
        frame_uris = list(segment["frames"])
        assert frame_uris, "每个 Segment 至少要有可读代表帧"
        image_uris = list(frame_uris)
        if segment["contact_sheet_uri"] is not None:
            image_uris.insert(0, segment["contact_sheet_uri"])
        for uri in image_uris[:3]:
            content = await vfs.read(_vfs_path(uri))
            assert isinstance(content, Image) and content.data
        assert segment["full_resolution"]
        for uri in segment["full_resolution"][:2]:
            content = await vfs.read(_vfs_path(uri))
            assert isinstance(content, Image) and content.data

        metadata = json.loads(await vfs.read_text(_vfs_path(segment["metadata_uri"])))
        # manifest 的拼图引用必须与 metadata 一致；单帧不伪造拼图 URI。
        assert (segment["contact_sheet_uri"] is None) == (metadata["contact_sheet"] is None)
        if metadata["contact_sheet"] is not None:
            assert segment["contact_sheet_uri"].endswith(
                f"/{metadata['contact_sheet']['file']}"
            )
        if len(metadata["frames"]) == 1:
            assert segment["contact_sheet_uri"] is None
        timeline = metadata["timeline"]
        done = [slot for slot in metadata["asr"] if slot["status"] == "done"]
        assert done and done[0]["text"] == "离线文本"
        for slot in metadata["asr"]:
            # 全时间轴 VAD 允许句子跨 segment 边界；只要求与本段重叠。
            assert slot["start_ms"] < timeline["end_ms"]
            assert slot["end_ms"] > timeline["start_ms"]
        # 宿主允许列表里的 Provider 透传到 speech 栈；音频是 16k WAV。
        assert calls and {mime for _file, mime, _provider in calls} == {"audio/wav"}
        assert {provider for _file, _mime, provider in calls} == {"whisper"}

        # TTL 到期：同一 URI 干净消失（VFS 逐次读盘，不返回旧 bytes）。
        realm._store.cleanup(now_ms=int(timeline["end_ms"]) + 0)  # 仍保留
        realm._store.cleanup(now_ms=int(metadata["expires_at_ms"]) + 1)
        probe_uri = segment["contact_sheet_uri"] or frame_uris[0]
        with pytest.raises(NodeNotFoundError):
            await vfs.read(_vfs_path(probe_uri))
        assert await vfs.stat(_vfs_path(probe_uri)) is None
        assert await vfs.stat(_vfs_path(full_audio_uri)) is None

        _stop_worker(real_manager, "VIDEO", f"process:{result['process_id']}")
    finally:
        await realm.stop(ctx)


@requires_ffmpeg
async def test_real_worker_realtime_watch_natural_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_manager: ProcessorManager
) -> None:
    """真实 worker + ffmpeg 实时源：自然结束释放 worker/staging/gate，通知固定 MAJOR+AUTO。"""

    ensure_worker_paths(monkeypatch)
    make_short_video(tmp_path / "clip.mp4", duration_s=3.0, faststart=True)
    host = FakeHost()
    providers: list[str | None] = []

    async def fake_transcribe(audio, *, filename, mime, config=None, provider=None):
        providers.append(provider)
        return Transcript(
            text="实时文本",
            language="zh",
            segments=(TranscriptSegment(0, 120, "实时"), TranscriptSegment(120, 300, "文本")),
        )

    monkeypatch.setattr(realm_module, "transcribe", fake_transcribe)
    realm, ctx = await start_realm(
        tmp_path, host=host, config=HTTP_POLICY, monkeypatch=None
    )
    try:
        with serve_media(tmp_path) as base:
            info = await realm.watch(
                f"{base}/clip.mp4",
                "screen",
                {
                    "asr": {"enabled": True, "grace_ms": 1_000, "provider": "whisper"},
                    "analysis_fps": 2,
                },
            )
            watch_id = info["watch_id"]
            instance_id = f"watch:{watch_id}"
            # 源很短时可能在 ``watch()`` 返回前就结束；pid 只作辅助证据。
            watch = realm._watches.get(watch_id)
            pid = int(watch.lease.handle.pid) if watch is not None else None

            # 源自然结束 → 先从活动表移除，再等 worker 真正退出。
            await wait_until(lambda: watch_id not in realm._watches, timeout=60)
            await wait_until(
                lambda: real_manager.handle("VIDEO", instance_id).state == "STOPPED", timeout=30
            )

        status = await realm.status(watch_id)
        assert status["state"] == "ended"
        assert status["segment_count"] >= 1
        assert status["asr_status"] == "done", status
        full_audio_uri = status["media"]["full_audio_uri"]
        assert full_audio_uri == f"stream://watches/{watch_id}/media/audio.wav"

        # 实时投递：固定 major + auto + flags=0（没有 BATCHED，也没有别的 bucket）。
        assert host.pushes, "实时片段必须有通知"
        assert providers and {provider for provider in providers} == {"whisper"}
        for text, payload in host.pushes:
            assert payload["bucket"] == "major"
            assert payload["auto"] is True
            assert payload["flags"] == 0
            assert payload["origin"] == f"stream:{watch_id}"
            assert payload["id"].startswith(f"stream:{watch_id}:")
            assert payload["images"], "contact sheet / 原帧引用必须随通知入站"
            assert all(uri.startswith("stream://watches/") for uri in payload["images"])
            assert payload["videos"] == ()
            assert payload["audios"]
            assert all(
                uri.startswith(f"stream://watches/{watch_id}/segments/")
                and uri.endswith("/audio.wav")
                for uri in payload["audios"]
            )
            assert "BATCHED" not in text

        # 自然结束发布的完整音频与 status 的 media 引用一致，且不被 owner 叠加覆盖。
        vfs = realm.mounts()["/stream"].vfs
        full_audio = await vfs.read(_vfs_path(full_audio_uri))
        assert full_audio.mime == "audio/wav" and full_audio.data
        owner_children = {node.name for node in await vfs.list(_vfs_path(f"stream://watches/{watch_id}"))}
        assert {"status.json", "segments", "media"} <= owner_children

        # 通知里的 URI 能读到拼图与原帧；ASR 结果合并进 metadata。
        segment_ids = realm._store.list_segment_ids("watch", watch_id)
        assert segment_ids
        stored = realm._store.get_segment("watch", watch_id, segment_ids[0])
        assert stored is not None
        assert stored.metadata.asr and all(slot.status == "done" for slot in stored.metadata.asr)
        assert stored.metadata.contact_sheet is not None
        base_uri = f"stream://watches/{watch_id}/segments/{segment_ids[0]}"
        contact = await vfs.read(_vfs_path(f"{base_uri}/{stored.metadata.contact_sheet.file}"))
        assert isinstance(contact, Image) and contact.data
        frame_uri = f"{base_uri}/{stored.metadata.frames[0].file}"
        frame = await vfs.read(_vfs_path(frame_uri))
        assert isinstance(frame, Image) and frame.data

        # 自然结束：worker / staging / gate / 活动槽位都释放。
        if pid is not None:
            assert not psutil.pid_exists(pid)
        _stop_worker(real_manager, "VIDEO", instance_id)
        assert not (realm._store.root / ".staging" / watch_id).exists()
        assert watch_id not in realm._gates
        assert watch_id not in realm._watches

        # 没有定时器 / 空闲轮询：结束之后不会再有补推。
        pushed = len(host.pushes)
        await asyncio.sleep(0.5)
        assert len(host.pushes) == pushed
    finally:
        await realm.stop(ctx)


@requires_ffmpeg
async def test_real_worker_multi_source_parallel_and_unwatch_hard_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_manager: ProcessorManager
) -> None:
    """两个真实 worker 并行；unwatch 只硬取消目标，另一个继续存活。"""

    ensure_worker_paths(monkeypatch)
    make_short_video(tmp_path / "a.mp4", duration_s=60.0, faststart=True)
    shutil.copyfile(tmp_path / "a.mp4", tmp_path / "b.mp4")
    host = FakeHost()
    realm, ctx = await start_realm(
        tmp_path, host=host, config=HTTP_POLICY, monkeypatch=None
    )
    watch_a = watch_b = None
    try:
        # 限速 60 KB/s：120s 内容约 16s 才读完，留出取消窗口。
        with serve_media(tmp_path, throttle_bps=60_000) as base:
            options = {
                "analysis_fps": 2,
                "segment": {
                    "min_ms": 1_000,
                    "max_ms": 3_000,
                    "chunk_min_ms": 1_000,
                    "chunk_max_ms": 2_000,
                },
            }
            first = await realm.watch(f"{base}/a.mp4", "screen", options)
            second = await realm.watch(f"{base}/b.mp4", "screen", options)
            watch_a, watch_b = first["watch_id"], second["watch_id"]
            assert watch_a != watch_b
            assert {row["watch_id"] for row in await realm.list()} == {watch_a, watch_b}
            lease_a = realm._watches[watch_a].lease
            lease_b = realm._watches[watch_b].lease
            assert lease_a.instance_id == f"watch:{watch_a}"
            assert lease_b.instance_id == f"watch:{watch_b}"
            pid_a = int(lease_a.handle.pid)
            pid_b = int(lease_b.handle.pid)
            assert pid_a != pid_b and psutil.pid_exists(pid_a) and psutil.pid_exists(pid_b)

            # A 真的在解码 / 产出片段（不是只挂了个 worker）。
            await wait_until(
                lambda: realm._watches[watch_a].status.segment_count >= 1, timeout=30
            )
            a_ids = {
                payload["id"]
                for _text, payload in host.pushes
                if payload["id"].startswith(f"stream:{watch_a}:")
            }
            assert a_ids

            await realm.unwatch(watch_a)
            await wait_until(
                lambda: real_manager.handle("VIDEO", f"watch:{watch_a}").state == "STOPPED",
                timeout=30,
            )
            assert not psutil.pid_exists(pid_a)
            assert watch_a not in realm._watches and watch_a not in realm._gates
            assert not (realm._store.root / ".staging" / watch_a).exists()

            # 另一个 watch 完全不受影响：还在活动表、worker 还活着、状态还是 running。
            assert watch_b in realm._watches
            assert psutil.pid_exists(pid_b)
            assert realm._watches[watch_b].status.state == "running"
            assert real_manager.handle("VIDEO", f"watch:{watch_b}").state == "ACTIVE"

            # 取消后不再有 A 的迟到通知。
            def _a_pushes() -> int:
                return sum(
                    1
                    for _text, payload in host.pushes
                    if payload["id"].startswith(f"stream:{watch_a}:")
                )

            a_pushes = _a_pushes()
            await asyncio.sleep(0.3)
            assert _a_pushes() == a_pushes
            await realm.unwatch(watch_b)
            await wait_until(
                lambda: real_manager.handle("VIDEO", f"watch:{watch_b}").state == "STOPPED",
                timeout=30,
            )
            assert not psutil.pid_exists(pid_b)
            assert not (realm._store.root / ".staging" / watch_b).exists()
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# 交付语义（不跨子进程，直接驱动 Realm 的 gate / 事件订阅）
# ---------------------------------------------------------------------------


class _AgileGuardHost(FakeHost):
    """模拟“装配了 Agile”：任何走 gateway 的 push 都算失败。"""

    def __init__(self) -> None:
        super().__init__()
        self.gateway_pushes: list[Any] = []
        self._queue: asyncio.Queue[Any] | None = None

    def push(self, text: str, **kwargs: Any) -> str:  # pragma: no cover - 不该被调用
        self.gateway_pushes.append((text, dict(kwargs)))
        raise AssertionError("视频实时通知不得经过 Agile gateway（Mute/Escalate 都不生效）")

    def subscribe_events(self):
        queue: asyncio.Queue[Any] = asyncio.Queue()
        self._queue = queue

        async def stream():
            while True:
                yield await queue.get()

        return stream()

    def send_input(self, input_id: str, state: str) -> None:
        from liorium.core.types import ev_input

        assert self._queue is not None
        self._queue.put_nowait(ev_input(input_id, state))


async def test_realtime_push_bypasses_agile_and_mute_releases_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _AgileGuardHost()
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    try:
        await asyncio.sleep(0)  # 让事件订阅任务开始登记
        info = await realm.watch(
            "screen://0",
            "screen",
            {"analysis_fps": 2, "notifications": {"pending_deliveries": 1, "pending_segments": 2}},
        )
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        await realm._finish_realtime_segment(watch, item)
        input_id = f"stream:{info['watch_id']}:{item['segment_id']}"
        gate = watch.gate
        assert gate is not None and gate.inflight == 1
        assert host.gateway_pushes == []
        text, payload = host.pushes[0]
        assert payload["bucket"] == "major" and payload["auto"] is True
        assert payload["flags"] == 0
        assert payload["id"] == input_id

        # 手工 muted（Agile 层只能把条目标成 muted）：释放额度，下一条带遗漏范围。
        second = _PendingNotification(
            segment_id="seg-2", text="第二条", images=(), start_ms=1_000, end_ms=2_000
        )
        third = _PendingNotification(
            segment_id="seg-3", text="第三条", images=(), start_ms=2_000, end_ms=3_000
        )
        await gate.submit(second)
        assert gate.waiting == 1
        host.send_input(input_id, "delivered")
        await wait_until(lambda: gate.inflight == 1 and len(host.pushes) == 2, timeout=5)
        assert host.pushes[1][1]["id"] == f"stream:{info['watch_id']}:seg-2"

        await gate.submit(third)
        assert gate.waiting == 1
        host.send_input(f"stream:{info['watch_id']}:seg-2", "muted")
        await wait_until(lambda: len(host.pushes) == 3, timeout=5)
        assert gate.stats["muted"] == 1
        assert host.pushes[2][1]["id"] == f"stream:{info['watch_id']}:seg-3"
        assert "遗漏片段: 1000-2000ms" in host.pushes[2][0]
        # muted 不会把视频通知升级成 IMMEDIATE、也不会改成非 AUTO。
        assert host.pushes[2][1]["bucket"] == "major"
        assert host.pushes[2][1]["auto"] is True
        assert host.pushes[2][1]["flags"] == 0

        # 已投递后迟到 ASR：无图片 ENVIRONMENT 补充，仍然绕过 gateway。
        await gate.late_update(item["segment_id"], "迟到文本", ())
        assert host.gateway_pushes == []
        environment = host.pushes_with_bucket("environment")
        assert environment and "迟到文本" in environment[-1][0]
        assert not environment[-1][1].get("images")
        assert environment[-1][1]["auto"] is False

        # 没有任何事件就不重推：没有定时器 / 空闲轮询。
        pushes = len(host.pushes)
        await asyncio.sleep(0.4)
        assert len(host.pushes) == pushes
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# ASR 时间戳有无 + 槽位平移裁剪
# ---------------------------------------------------------------------------


async def _segment_with_transcript(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    uri: str,
    transcript: Transcript,
    provider: str | None = None,
) -> tuple[Any, dict[str, Any], Any]:
    host = FakeHost()
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    seen: list[str | None] = []

    async def fake_transcribe(audio, *, filename, mime, config=None, provider=None):
        seen.append(provider)
        return transcript

    monkeypatch.setattr(realm_module, "transcribe", fake_transcribe)
    options: dict[str, Any] = {"asr": {"enabled": True, "grace_ms": 1_000}, "analysis_fps": 2}
    if provider:
        options["asr"]["provider"] = provider
    info = await realm.watch(uri, "screen", options)
    watch = realm._watches[info["watch_id"]]
    item = realtime_segment_item(monkeypatch, watch, frames=4, audio=4)
    await realm._finish_realtime_segment(watch, item)
    stored = realm._store.get_segment("watch", info["watch_id"], item["segment_id"])
    assert stored is not None
    return realm, stored.metadata, seen


async def test_asr_without_timestamps_falls_back_to_slot_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, metadata, seen = await _segment_with_transcript(
        tmp_path,
        monkeypatch,
        uri="screen://0",
        transcript=Transcript(text="没有时间戳", language="zh", segments=None),
    )
    try:
        assert all(slot.status == "done" for slot in metadata.asr)
        slot = metadata.asr[0]
        assert [seg.text for seg in slot.segments] == ["没有时间戳"] * len(slot.segments)
        assert all(seg.start_ms == slot.start_ms and seg.end_ms == slot.end_ms for seg in slot.segments)
        assert seen and all(provider is None for provider in seen)
    finally:
        await realm.stop(realm.ctx)


async def test_asr_empty_segments_do_not_fabricate_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, metadata, _seen = await _segment_with_transcript(
        tmp_path,
        monkeypatch,
        uri="screen://1",
        transcript=Transcript(text="静音", language="zh", segments=()),
    )
    try:
        slot = metadata.asr[0]
        assert slot.status == "done"
        assert slot.text == "静音"
        assert slot.segments == ()  # 有能力但本次无片段：不插值伪造
    finally:
        await realm.stop(realm.ctx)


async def test_asr_timestamps_are_offset_and_clipped_to_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    realm, metadata, seen = await _segment_with_transcript(
        tmp_path,
        monkeypatch,
        uri="screen://2",
        transcript=Transcript(
            text="偏移",
            language="zh",
            segments=(
                TranscriptSegment(0, 100, "一"),
                TranscriptSegment(100, 100_000, "越界"),
            ),
        ),
        provider="whisper",
    )
    try:
        slot = metadata.asr[0]
        first, second = slot.segments
        assert first.start_ms == slot.start_ms and first.end_ms == slot.start_ms + 100
        assert second.start_ms == slot.start_ms + 100
        assert second.end_ms == slot.end_ms  # 超出槽位时裁剪，不越过逻辑片段
        assert {provider for provider in seen} == {"whisper"}
    finally:
        await realm.stop(realm.ctx)
