"""Windows 屏幕/进程树状态机 + fake backend 测试（CI 默认全部运行）。

真实 WGC / WASAPI 的集成测试标 ``native``，默认不被 root addopts 选中；显式
``pytest -m native`` 且设置 ``LIORIUM_VIDEO_NATIVE=1`` 时才运行。
"""

from __future__ import annotations

import ctypes
import os
from collections.abc import Sequence
from typing import Any

import numpy as np
import pytest
from liorium.video.pipeline import AudioBlock
from liorium.video.sources import (
    AudioUnavailableError,
    SourceError,
    SourceSpec,
    UnsupportedPlatformError,
)
from liorium.video.windows_screen import (
    LOOPBACK_FALLBACK_BITS,
    LOOPBACK_FALLBACK_CHANNELS,
    LOOPBACK_FALLBACK_SAMPLE_RATE,
    ActiveWindowTracker,
    MonitorSnapshot,
    ProcessTreeTracker,
    ScreenSnapshot,
    ScreenSource,
    WASAPIProcessLoopback,
    WASAPISystemLoopback,
    WindowSnapshot,
    WindowsNativeBackend,
    _decode_audio_packet,
    _loopback_format_plan,
    _read_packet,
    require_windows,
)


class Clock:
    def __init__(self, step: float = 0.2) -> None:
        self.value = 0.0
        self.step = step

    def __call__(self) -> float:
        self.value += self.step
        return self.value


def window(hwnd: int, pid: int, title: str = "", *, visible: bool = True) -> WindowSnapshot:
    return WindowSnapshot(
        hwnd=hwnd,
        pid=pid,
        title=title or f"win-{hwnd}",
        visible=visible,
        rect=(0, 0, 64, 48),
    )


def snapshot(
    windows: Sequence[WindowSnapshot],
    *,
    foreground: int | None = None,
    pids: Sequence[int] = (),
) -> ScreenSnapshot:
    return ScreenSnapshot(
        windows=tuple(windows),
        foreground_hwnd=foreground,
        pids=tuple(pids),
        monitors=(
            MonitorSnapshot(index=0, hmonitor=7, name="\\\\.\\DISPLAY1", rect=(0, 0, 64, 48)),
        ),
        at_ms=0,
    )


# ---------------------------------------------------------------------------
# 纯状态机
# ---------------------------------------------------------------------------


def test_active_window_tracker_focus_switch_and_disappear() -> None:
    tracker = ActiveWindowTracker()
    a = window(1, 10)
    b = window(2, 11)

    first = tracker.observe([a], tracked_pids=(10, 11), foreground_hwnd=1, now_ms=100)
    assert first.window is not None and first.window.hwnd == 1
    assert first.changed is True

    steady = tracker.observe([a], tracked_pids=(10, 11), foreground_hwnd=1, now_ms=200)
    assert steady.changed is False

    switched = tracker.observe([a, b], tracked_pids=(10, 11), foreground_hwnd=2, now_ms=300)
    assert switched.window is not None and switched.window.hwnd == 2
    assert switched.changed is True

    missing = tracker.observe([], tracked_pids=(10, 11), foreground_hwnd=None, now_ms=400)
    assert missing.window is None
    assert missing.changed is True
    assert missing.reason == "no_active_window"

    back = tracker.observe([a], tracked_pids=(10, 11), foreground_hwnd=None, now_ms=500)
    assert back.window is not None and back.window.hwnd == 1


def test_active_window_tracker_ignores_other_processes_and_closes() -> None:
    tracker = ActiveWindowTracker()
    mine = window(1, 10)
    other = window(2, 99)
    tracker.observe([mine], tracked_pids=(10,), foreground_hwnd=1, now_ms=100)
    selection = tracker.observe([other], tracked_pids=(10,), foreground_hwnd=2, now_ms=200)
    assert selection.window is None
    assert selection.reason == "no_active_window"


class _FakeProcess:
    def __init__(self, pid: int, children: Sequence[_FakeProcess] = ()) -> None:
        self.pid = pid
        self._children = list(children)

    def children(self, recursive: bool = False) -> list[_FakeProcess]:
        return list(self._children)


def test_process_tree_tracker_add_remove_and_missing_root() -> None:
    child_a = _FakeProcess(11)
    child_b = _FakeProcess(12)
    processes = {10: _FakeProcess(10, [child_a])}

    tracker = ProcessTreeTracker(10, process_factory=processes.__getitem__)
    assert tracker.refresh(now=1.0) == (10, 11)

    processes[10] = _FakeProcess(10, [child_a, child_b])
    assert tracker.refresh(now=1.0) == (10, 11)  # 未到刷新间隔：保留缓存
    assert tracker.refresh(now=2.0) == (10, 11, 12)

    del processes[10]
    from liorium.video.sources import SourceUnavailableError

    with pytest.raises(SourceUnavailableError):
        tracker.refresh(now=3.0)


# ---------------------------------------------------------------------------
# fake backend
# ---------------------------------------------------------------------------


class FakeAudioSession:
    reason = None

    def __init__(self) -> None:
        self._block = AudioBlock(
            samples=np.zeros(8_000, dtype=np.float32), start_ms=0, sample_rate=16_000
        )
        self.closed = False

    def read(self, timeout_ms: int = 200) -> AudioBlock | None:
        block, self._block = self._block, None
        return block

    def close(self) -> None:
        self.closed = True


class FakeScreenBackend:
    def __init__(self, snapshots: Sequence[ScreenSnapshot], *, allow_display: bool = False) -> None:
        self._snapshots = list(snapshots)
        self._index = 0
        self._audio = FakeAudioSession()
        self._allow_display = allow_display
        self.closed = False
        self.display_calls = 0

    def open(self) -> None:
        return None

    def snapshot(self) -> ScreenSnapshot:
        value = self._snapshots[min(self._index, len(self._snapshots) - 1)]
        self._index += 1
        return value

    def describe(self) -> dict[str, Any]:
        return {"backend": "fake", "width": 64, "height": 48}

    def capture_display(self, monitor: MonitorSnapshot) -> np.ndarray | None:
        self.display_calls += 1
        if not self._allow_display:
            raise AssertionError("进程模式不允许全屏捕获")
        return np.full((48, 64, 3), 7, dtype=np.uint8)

    def capture_window(self, target: WindowSnapshot) -> np.ndarray | None:
        image = np.zeros((48, 64, 3), dtype=np.uint8)
        image[:, :, 0] = target.hwnd % 255
        return image

    def open_audio(self, *, root_pid: int | None, display_index: int | None) -> FakeAudioSession:
        return self._audio

    def close(self) -> None:
        self.closed = True


def _process_spec() -> SourceSpec:
    return SourceSpec(
        scheme="screen",
        kind="screen_process",
        normalized="screen://process/10",
        raw="screen://process/10",
        root_pid=10,
    )


def _collect(
    source: ScreenSource,
    *,
    limit: int = 200,
) -> list[Any]:
    items: list[Any] = []
    generator = source.items()
    for _ in range(limit):
        try:
            item = next(generator)
        except StopIteration:
            break
        items.append(item)
        if len(items) >= 12:
            source.close()
    source.close()
    return items


def test_screen_source_window_switch_no_window_and_audio() -> None:
    a = window(1, 10)
    b = window(2, 11)
    snapshots = [
        snapshot([a], foreground=1, pids=(10, 11)),
        snapshot([a], foreground=1, pids=(10, 11)),
        snapshot([a], foreground=1, pids=(10, 11)),
        snapshot([a], foreground=1, pids=(10, 11)),
        snapshot([a, b], foreground=2, pids=(10, 11)),
        snapshot([a, b], foreground=2, pids=(10, 11)),
        snapshot([], foreground=None, pids=(10, 11)),
        snapshot([a], foreground=1, pids=(10, 11)),
        snapshot([a], foreground=1, pids=(10, 11)),
        snapshot([a], foreground=1, pids=(10, 11)),
    ]
    backend = FakeScreenBackend(snapshots)
    source = ScreenSource(
        _process_spec(),
        analysis_fps=2,
        backend=backend,
        clock=Clock(),
        sleep=lambda _seconds: None,
    )
    source.open()
    assert source.info.kind == "screen_process"
    items = _collect(source)

    events = [item.event for item in items if item.event]
    assert "screen.window_switch" in events
    assert "screen.no_window" in events
    frames = [item.frame for item in items if item.frame is not None]
    assert frames, "fake backend 应该产出 RGB 帧"
    assert frames[0].image.ndim == 3 and frames[0].image.shape[2] == 3
    audio = [item.audio for item in items if item.audio is not None]
    assert audio and audio[0].sample_rate == 16_000
    assert backend.display_calls == 0
    assert backend._audio.closed is True


def test_screen_source_display_uses_monitor() -> None:
    backend = FakeScreenBackend([snapshot([], pids=())], allow_display=True)
    spec = SourceSpec(
        scheme="screen", kind="screen", normalized="screen://0", raw="screen://0", index=0
    )
    source = ScreenSource(
        spec,
        analysis_fps=4,
        backend=backend,
        clock=Clock(step=0.3),
        sleep=lambda _seconds: None,
    )
    source.open()
    items = _collect(source)
    assert backend.display_calls > 0
    assert any(item.event is None and item.frame is not None for item in items)


def test_screen_source_rejects_pid_outside_policy() -> None:
    from liorium.video.config import HostPolicy

    policy = HostPolicy(allowed_process_root_pids=(100, 200))
    source = ScreenSource(
        _process_spec(),
        analysis_fps=2,
        policy=policy,
        backend=FakeScreenBackend([snapshot([], pids=())]),
        clock=Clock(),
        sleep=lambda _seconds: None,
    )
    with pytest.raises(SourceError, match="不在宿主允许区间"):
        source.open()


def test_require_windows_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "posix")
    with pytest.raises(UnsupportedPlatformError):
        require_windows()


def test_loopback_format_prefers_float32_mix_then_official_pcm16_fallback() -> None:
    """进程环回虚拟设备没有 mix format（E_NOTIMPL）不是失败：按官方示例固定 PCM16。"""

    missing = _loopback_format_plan(mix_hr=0x80004001 - (1 << 32))
    assert missing == {
        "source": "fallback_pcm16",
        "sample_format": "pcm16",
        "sample_rate": LOOPBACK_FALLBACK_SAMPLE_RATE,
        "channels": LOOPBACK_FALLBACK_CHANNELS,
        "bits": LOOPBACK_FALLBACK_BITS,
    }

    # 有 mix format 但不是 32-bit float（例如 PCM16）也走固定格式，不静默错误转换。
    non_float = _loopback_format_plan(
        mix_hr=0, format_tag=1, bits=16, sample_rate=48_000, channels=1
    )
    assert non_float["source"] == "fallback_pcm16"
    assert non_float["sample_format"] == "pcm16"

    # 可用的 mix format 仍然优先（48k 立体声 float32）。
    usable = _loopback_format_plan(
        mix_hr=0, format_tag=3, bits=32, sample_rate=48_000, channels=2
    )
    assert usable == {
        "source": "mix_format",
        "sample_format": "float32",
        "sample_rate": 48_000,
        "channels": 2,
        "bits": 32,
    }


def test_decode_audio_packet_converts_pcm16_and_float32() -> None:
    import struct

    pcm16 = struct.pack("<4h", -32_768, 0, 32_767, 16_384)
    decoded = _decode_audio_packet(pcm16, 2, "pcm16")
    assert decoded.shape == (2, 2)
    assert decoded.dtype == np.float32
    assert decoded[0, 0] == -1.0
    assert decoded[0, 1] == 0.0
    assert abs(float(decoded[1, 0]) - 32_767 / 32_768) < 1e-6
    assert decoded[1, 1] == 0.5

    floats = np.array([0.25, -0.5], dtype="<f4").tobytes()
    decoded_float = _decode_audio_packet(floats, 1, "float32")
    assert decoded_float.shape == (2, 1)
    assert decoded_float[:, 0].tolist() == [0.25, -0.5]


@pytest.mark.skipif(os.name != "nt", reason="WASAPI activation is Windows-only")
def test_wasapi_process_loopback_reads_with_plan_format(monkeypatch: pytest.MonkeyPatch) -> None:
    """activation 返回 fallback 计划时，读取侧必须按 PCM16 解码（不是硬编码 float32）。"""

    plan = _loopback_format_plan(mix_hr=0x80004001 - (1 << 32))
    monkeypatch.setattr("liorium.video.windows_screen.windows_build", lambda: 26300)
    monkeypatch.setattr(
        "liorium.video.windows_screen._activate_process_loopback",
        lambda pid: (None, object(), 0, plan),
    )
    calls: list[tuple[int, str]] = []

    def fake_read(capture: Any, channels: int, *, sample_format: str = "float32"):
        calls.append((channels, sample_format))
        return None, 0

    monkeypatch.setattr("liorium.video.windows_screen._read_packet", fake_read)
    loop = WASAPIProcessLoopback(root_pid=4321)
    try:
        assert loop._sample_format == "pcm16"
        assert loop._channels == LOOPBACK_FALLBACK_CHANNELS
        assert loop._sample_rate == LOOPBACK_FALLBACK_SAMPLE_RATE
        assert loop.read(timeout_ms=0) is None
    finally:
        loop.close()
    assert calls and set(calls) == {(LOOPBACK_FALLBACK_CHANNELS, "pcm16")}


class _FakeCaptureClient:
    """假的 ``IAudioCaptureClient``：``_com_call`` 被替换后直接分发 GetBuffer/ReleaseBuffer。"""

    def __init__(self, packets: Sequence[tuple[int, int, bytes]]) -> None:
        self._packets = list(packets)
        self._buffers: list[Any] = []
        self.released: list[int] = []

    def get_buffer(self, _this: Any, data_ptr: Any, frames_ptr: Any, flags_ptr: Any, *_rest: Any) -> int:
        frames_out = ctypes.cast(frames_ptr, ctypes.POINTER(ctypes.c_ulong))
        flags_out = ctypes.cast(flags_ptr, ctypes.POINTER(ctypes.c_ulong))
        data_out = ctypes.cast(data_ptr, ctypes.POINTER(ctypes.c_void_p))
        if not self._packets:
            frames_out[0] = 0
            flags_out[0] = 0
            data_out[0] = None
            return 0
        frame_count, flags, payload = self._packets.pop(0)
        frames_out[0] = frame_count
        flags_out[0] = flags
        if payload:
            buffer = ctypes.create_string_buffer(payload, len(payload))
            self._buffers.append(buffer)
            data_out[0] = ctypes.cast(buffer, ctypes.c_void_p)
        else:
            data_out[0] = None
        return 0

    def release_buffer(self, _this: Any, frames: Any) -> int:
        self.released.append(int(getattr(frames, "value", frames)))
        return 0

    def push(self, frame_count: int, flags: int, payload: bytes = b"") -> None:
        self._packets.append((frame_count, flags, payload))


def _fake_com(pointer: Any, index: int, restype: Any, *argtypes: Any) -> Any:
    if index == 3:
        return pointer.get_buffer
    if index == 4:
        return pointer.release_buffer
    raise AssertionError(f"unexpected vtable index {index}")


def _bare_loopback(capture: Any) -> WASAPIProcessLoopback:
    """绕过 COM 激活，只装配读取路径（不依赖 Windows / 真实音频设备）。"""

    loop = WASAPIProcessLoopback.__new__(WASAPIProcessLoopback)
    loop.root_pid = 1
    loop.reason = None
    loop._client = None
    loop._capture = capture
    loop._event = None
    loop._pending = np.zeros(0, dtype=np.float32)
    loop._sample_rate = LOOPBACK_FALLBACK_SAMPLE_RATE
    loop._channels = LOOPBACK_FALLBACK_CHANNELS
    loop._sample_format = "pcm16"
    loop._emitted_samples = 0
    loop._closed = False
    return loop


def test_read_packet_expands_silent_packet_to_frame_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """SILENT 包也带有效帧数：必须返回同样帧数的零样本，并保留 flags。"""

    frames = 1_234
    capture = _FakeCaptureClient([(frames, 0x00000002, b"")])
    monkeypatch.setattr("liorium.video.windows_screen._com_call", _fake_com)
    data, flags = _read_packet(capture, 2, sample_format="pcm16")
    assert data is not None and data.shape == (frames, 2)
    assert data.dtype == np.float32 and not data.any()
    assert flags & 0x00000002
    assert capture.released == [frames]


def test_silent_packets_advance_loopback_audio_timeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """500ms 静音包必须推进时间轴：下一块 start_ms 从 500 开始，而不是被压缩到 0。"""

    frames = 22_050  # 44.1 kHz 下正好 500 ms
    tone = np.full(frames * 2, 4_096, dtype="<i2").tobytes()
    capture = _FakeCaptureClient([(frames, 0x00000002, b"")])  # 0–500ms 静音
    monkeypatch.setattr("liorium.video.windows_screen._com_call", _fake_com)
    loop = _bare_loopback(capture)
    first = loop.read(timeout_ms=0)
    capture.push(frames, 0, tone)  # 接下来 500ms 有声音
    second = loop.read(timeout_ms=0)
    assert first is not None and second is not None
    assert first.start_ms == 0 and second.start_ms == 500
    assert first.samples.shape == (8000,) and first.samples.dtype == np.float32
    assert not first.samples.any()
    assert second.samples.shape == (8000,)
    # PCM16 4096 / 32768 = 0.125；左右声道相同 → 单声道仍是 0.125。
    assert np.allclose(second.samples, 0.125, atol=1e-6)
    assert capture.released == [frames, frames]


def test_backend_display_audio_uses_system_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """screen://N 走默认渲染端点的全局系统环回，不再报“未实现”。"""

    opened: list[str] = []

    class FakeSystemLoopback:
        reason = None

        def __init__(self) -> None:
            opened.append("system")

        def read(self, timeout_ms: int = 200) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "liorium.video.windows_screen.WASAPISystemLoopback", FakeSystemLoopback
    )
    backend = WindowsNativeBackend.__new__(WindowsNativeBackend)
    session = backend.open_audio(root_pid=None, display_index=0)
    assert isinstance(session, FakeSystemLoopback)
    assert opened == ["system"]


def test_wasapi_system_loopback_activates_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        "liorium.video.windows_screen._co_initialize_multithreaded", lambda: None
    )
    called: list[str] = []

    def fake_activate() -> Any:
        called.append("system")
        raise AudioUnavailableError("测试短路：不真的开 COM")

    monkeypatch.setattr(
        "liorium.video.windows_screen._activate_system_loopback", fake_activate
    )
    with pytest.raises(AudioUnavailableError):
        WASAPISystemLoopback()
    assert called == ["system"]


def test_decode_audio_packet_converts_pcm32() -> None:
    raw = np.array([0, 1_073_741_824, -1_073_741_824], dtype="<i4").tobytes()
    decoded = _decode_audio_packet(raw, 1, "pcm32")
    assert decoded.shape == (3, 1)
    assert np.allclose(decoded[:, 0], [0.0, 0.5, -0.5])


def test_wasapi_process_loopback_requires_min_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr("liorium.video.windows_screen.windows_build", lambda: 19044)
    with pytest.raises(UnsupportedPlatformError, match="20348"):
        WASAPIProcessLoopback(root_pid=10)


def test_wasapi_process_loopback_one_activation_targets_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """进程环回只允许一次 activation；目标根 PID 由 params 携带（原生包含后代）。"""

    captured: dict[str, Any] = {}

    def fake_activate(root_pid: int) -> Any:
        captured["root_pid"] = root_pid
        raise AudioUnavailableError("测试短路：不真的开 COM")

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr("liorium.video.windows_screen.windows_build", lambda: 26300)
    monkeypatch.setattr("liorium.video.windows_screen._activate_process_loopback", fake_activate)
    with pytest.raises(AudioUnavailableError):
        WASAPIProcessLoopback(root_pid=4321)
    assert captured == {"root_pid": 4321}


@pytest.mark.native
def test_native_windows_screen_smoke() -> None:
    if os.name != "nt":
        pytest.skip("Windows only")
    if os.environ.get("LIORIUM_VIDEO_NATIVE") != "1":
        pytest.skip("set LIORIUM_VIDEO_NATIVE=1 to run native capture tests")
    pytest.importorskip(
        "winrt.windows.graphics.capture",
        reason="winrt-Windows.Graphics.Capture not installed",
    )
    backend = WindowsNativeBackend()
    backend.open()
    try:
        snap = backend.snapshot()
        if not snap.monitors:
            pytest.skip("no display monitors available")
        image = backend.capture_display(snap.monitors[0])
        if image is None:
            pytest.skip("WGC returned no frame (headless / black desktop)")
        assert image.ndim == 3 and image.shape[2] == 3
    finally:
        backend.close()


@pytest.mark.native
def test_native_system_loopback_smoke() -> None:
    if os.name != "nt":
        pytest.skip("Windows only")
    if os.environ.get("LIORIUM_VIDEO_NATIVE") != "1":
        pytest.skip("set LIORIUM_VIDEO_NATIVE=1 to run native capture tests")
    try:
        session = WASAPISystemLoopback()
    except AudioUnavailableError as exc:
        pytest.skip(f"no default render endpoint: {exc}")
    try:
        block = None
        for _ in range(5):
            block = session.read(timeout_ms=200)
            if block is not None:
                break
        if block is not None:
            assert block.sample_rate == 16_000
            assert block.samples.ndim == 1
    finally:
        session.close()
