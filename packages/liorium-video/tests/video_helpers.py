"""liorium-video P4 测试共用道具（仓库约定：包里不放 conftest.py）。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from liorium.realm_base import JsonStateStore, RealmContext
from liorium.vfs import VirtualFileSystem
from liorium.video.config import HostPolicy, ResolvedConfig, resolve_config
from liorium.video.realm import StreamRealm


class FakeHost:
    """记录 push 的宿主端口；不装配事件流时 ``subscribe_events`` 不存在。"""

    def __init__(self) -> None:
        self.pushes: list[tuple[str, dict[str, Any]]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.muted: list[Any] = []

    def emit(self, name: str, data: Mapping[str, Any]) -> None:
        self.events.append((name, dict(data)))

    def push_internal(self, text: str, **kwargs: Any) -> None:
        self.pushes.append((text, dict(kwargs)))

    def push(self, text: str, **kwargs: Any) -> str:
        self.pushes.append((text, dict(kwargs)))
        return "realm:stream:1"

    def interrupt(self, reason: str = "realm") -> bool:
        return False

    def turn_info(self) -> Any:
        return None

    @property
    def inputs(self) -> list[str]:
        return [str(payload.get("id") or "") for _text, payload in self.pushes]

    def pushes_with_bucket(self, bucket: str) -> list[tuple[str, dict[str, Any]]]:
        return [
            (text, payload)
            for text, payload in self.pushes
            if str(payload.get("bucket") or "") == bucket
        ]


class FakeLease:
    def __init__(self, instance_id: str = "watch:test") -> None:
        self.name = "VIDEO"
        self.instance_id = instance_id
        self.released = False

    def release(self) -> None:
        self.released = True


class FakeStream:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def fresh_realm(
    tmp_path: Path,
    *,
    config: Mapping[str, Any] | None = None,
    host: Any = None,
    monkeypatch: Any = None,
) -> tuple[StreamRealm, RealmContext]:
    """构造并 start 一个独立 StreamRealm；默认把处理器启动替换成 fake。"""

    inbox = Path(tmp_path) / "agent"
    inbox.mkdir(parents=True, exist_ok=True)
    state = JsonStateStore(inbox / "realm_state" / "stream.json", realm_id="stream")
    state.load()
    ctx = RealmContext(
        realm_id="stream",
        vfs=VirtualFileSystem(owner_id="test"),
        state=state,
        inbox_dir=inbox,
        host=host if host is not None else FakeHost(),
        config=dict(config or {}),
    )
    realm = StreamRealm()
    realm.config = dict(config or {})
    realm.params = realm.config
    if monkeypatch is not None:
        fake = FakeWatchStarter()
        monkeypatch.setattr(StreamRealm, "_start_watch_processor", fake.start)
        monkeypatch.setattr(StreamRealm, "_release_lease", fake.release)
    return realm, ctx


class FakeWatchStarter:
    """把 ``_start_watch_processor`` 换成不拉真子进程的占位启动。"""

    def __init__(self) -> None:
        self.leases: list[FakeLease] = []

    async def start(self, watch: Any) -> None:
        lease = FakeLease(instance_id=f"watch:{watch.watch_id}")
        self.leases.append(lease)
        watch.lease = lease
        watch.stream = FakeStream()
        watch.ready.set_result({"uri": watch.spec.normalized})
        watch.status.state = "running"
        watch.source_info = {"uri": watch.spec.normalized, "kind": watch.spec.kind}

    async def release(self, lease: Any) -> None:
        lease.release()


async def start_realm(
    tmp_path: Path,
    *,
    config: Mapping[str, Any] | None = None,
    host: Any = None,
    monkeypatch: Any = None,
) -> tuple[StreamRealm, RealmContext]:
    realm, ctx = fresh_realm(tmp_path, config=config, host=host, monkeypatch=monkeypatch)
    await realm.start(ctx)
    return realm, ctx


def ensure_worker_paths(monkeypatch: Any) -> None:
    """让真子进程也能 import 源码布局里的 ``liorium.video.processor``。

    ``ProcessorManager`` 用同一个解释器、按脚本路径拉起 worker；worker 只把
    ``liorium.processor`` 的包根写进 ``sys.path``，所以新加的 ``liorium-video``
    若还没 editable 安装，子进程就找不到注册模块。父进程里的 ``sys.path`` 注入
    不会传下去，这里显式补 ``PYTHONPATH``（安装布局下也无害）。
    """

    repo = Path(__file__).resolve().parents[3]
    paths = [
        str(pkg / "src") for pkg in sorted((repo / "packages").glob("*")) if (pkg / "src").is_dir()
    ]
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        paths.append(existing)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(paths))


async def wait_until(predicate: Callable[[], bool], *, timeout: float = 30.0) -> None:
    """轮询等待测试条件（只在测试里用；生产代码没有这种轮询）。"""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"等待条件超时（{timeout}s）")


def make_config(
    profile: str = "generic",
    options: Mapping[str, Any] | None = None,
    *,
    policy: HostPolicy | None = None,
) -> ResolvedConfig:
    return resolve_config(profile, options, policy=policy)


# ---------------------------------------------------------------------------
# 媒体 / 合成数据
# ---------------------------------------------------------------------------


def ffmpeg_available() -> bool:
    import shutil

    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_short_video(path: Path, *, duration_s: float = 2.0, faststart: bool = False) -> Path:
    """用 ffmpeg 生成带合成音轨的短视频（testsrc + sine）。

    ``faststart=True`` 把 moov atom 放到文件开头：经 HTTP 当实时流读取时，
    ffprobe 只需要开头几个块就能就绪。
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=160x120:rate=10",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=16000",
        "-t",
        str(duration_s),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        *(["-movflags", "+faststart"] if faststart else []),
        str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return path


def synthetic_frames(count: int, *, width: int = 64, height: int = 48, step_ms: int = 500) -> list[Any]:
    from liorium.video.pipeline import VideoFrame

    frames = []
    for index in range(count):
        image = np.full((height, width, 3), (index * 23) % 255, dtype=np.uint8)
        image[0 : max(2, height // 4), 0 : max(2, width // 4)] = (index * 61) % 255
        frames.append(VideoFrame(image=image, timestamp_ms=index * step_ms))
    return frames


def synthetic_audio(count: int, *, step_ms: int = 500, sample_rate: int = 16_000) -> list[Any]:
    from liorium.video.pipeline import AudioBlock

    samples = sample_rate * step_ms // 1000
    return [
        AudioBlock(
            samples=np.full(samples, 0.01 * (index + 1), dtype=np.float32),
            start_ms=index * step_ms,
            sample_rate=sample_rate,
        )
        for index in range(count)
    ]


class FakeRealtimeSource:
    """注入 ``open_realtime_source`` 的确定性源：帧 / 音频 / 事件交错。"""

    def __init__(
        self,
        *,
        uri: str = "screen://0",
        kind: str = "screen",
        frames: Sequence[Any] = (),
        audio: Sequence[Any] = (),
        events: Sequence[tuple[str, dict[str, Any]]] = (),
        on_item: Callable[[Any], None] | None = None,
    ) -> None:
        from liorium.video.sources import SourceInfo, SourceItem

        self.info = SourceInfo(
            uri=uri, kind=kind, width=64, height=48, audio=bool(audio), seekable=False
        )
        self._frames = list(frames)
        self._audio = list(audio)
        self._events = list(events)
        self._on_item = on_item
        self._SourceItem = SourceItem
        self.closed = False

    def open(self) -> None:
        return None

    def items(self, cancel: Any = None) -> Any:
        item = self._SourceItem
        for frame, block in zip(
            self._frames, self._audio or [None] * len(self._frames), strict=False
        ):
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                return
            yield item(frame=frame)
            if block is not None:
                yield item(audio=block)
        for name, data in self._events:
            yield item(event=name, data=data)

    def close(self) -> None:
        self.closed = True


def write_manifest_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class _ProcessorCtx:
    config: dict[str, Any] = {}

    def log(self, message: Any, level: str = "INFO") -> None:
        return None


def realtime_segment_item(
    monkeypatch: Any,
    watch: Any,
    *,
    frames: int = 6,
    audio: int = 6,
) -> dict[str, Any]:
    """用真实 VIDEO processor（进程内）生成一个 segment item，但不跨子进程。"""

    from liorium.video import processor as processor_module

    source = FakeRealtimeSource(
        frames=synthetic_frames(frames),
        audio=synthetic_audio(audio),
        events=[("screen.window_switch", {"hwnd": 1, "pid": 2, "title": "demo"})],
    )
    monkeypatch.setattr(processor_module, "open_realtime_source", lambda spec, **kwargs: source)
    payload = {
        "mode": "watch",
        "operation_id": watch.watch_id,
        "source": watch.spec.to_dict(),
        "source_kind": watch.spec.kind,
        "config": watch.config.snapshot(),
        "output_root": str(watch.staging_root),
    }
    generator = processor_module.VideoProcessor().invoke_stream(_ProcessorCtx(), payload, None)
    items: list[dict[str, Any]] = []
    try:
        while True:
            items.append(next(generator))
    except StopIteration:
        pass
    segments = [item for item in items if item["kind"] == "segment"]
    assert segments
    return segments[0]
