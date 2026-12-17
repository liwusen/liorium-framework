"""Windows 屏幕 / 进程树捕获：WGC 窗口捕获 + WASAPI 系统 / 进程环回。

设计约束（计划 §11.2，2026-12-09 Windows 原生调研修正）：

- ``screen://N`` 捕获指定显示器（WGC ``create_for_monitor(hmonitor)``），
  同时采集默认渲染端点的**全局系统声音**（WASAPI loopback）；
- ``screen://process/<pid>`` 捕获该进程树**最近活跃可见顶层窗口**
  （WGC ``create_for_window(hwnd)``），焦点切换记录为窗口切换事件；
- 绝不用全屏 union 裁剪冒充进程窗口（会泄露被遮挡窗口）；
- 进程音频是**一次** activation：``AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS`` +
  ``INCLUDE_TARGET_PROCESS_TREE`` 原生包含后代 PID，不需要逐 PID 采集混音。
  需要 Windows 10 build 20348+，否则明确 ``UnsupportedPlatformError``；
- 系统音频用默认渲染端点的真实 mix format；进程环回虚拟设备没有 mix format
  时按官方示例固定 PCM16 / 44.1k / stereo，绝不谎报“音频不可用”；
- 原生能力不可用时抛 ``CaptureUnavailableError`` / 记录 ``audio_reason``，
  不静默成功；
- 非 Windows 明确抛 :class:`UnsupportedPlatformError`；本模块顶层不 import 任何
  原生库（``psutil`` 之外），全部惰性导入。

可测试性：窗口选择 / 进程树增删是纯状态机（:class:`ProcessTreeTracker`、
:class:`ActiveWindowTracker`），测试用 fake backend 驱动，不需要真实桌面。
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from .pipeline import AudioBlock, VideoFrame
from .sources import (
    AudioUnavailableError,
    CaptureUnavailableError,
    RealtimeSource,
    SourceError,
    SourceInfo,
    SourceItem,
    SourceSpec,
    SourceUnavailableError,
    UnsupportedPlatformError,
)

#: 窗口快照 / 进程树刷新间隔（秒）。
TREE_REFRESH_S = 0.5
#: 进程环回音频块长度（毫秒）。
PROCESS_AUDIO_CHUNK_MS = 500
#: WASAPI process loopback 的最低 Windows build。
PROCESS_LOOPBACK_MIN_BUILD = 20348
#: WGC 最低 Windows build（1809）。
WGC_MIN_BUILD = 17763
#: WGC 捕获空闲时 ``try_get_next_frame`` 的轮询等待（秒）。
WGC_POLL_S = 0.02
#: 窗口/显示器捕获超时（秒）。
WGC_FRAME_TIMEOUT_S = 5.0
#: 连续捕获失败多少次后终止（窗口关闭是瞬态，持久失败才终止）。
MAX_CAPTURE_FAILURES = 3

_VIRTUAL_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
_CLSID_MM_DEVICE_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMM_DEVICE_ENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_IID_IAUDIO_CLIENT = "{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}"
_IID_IAUDIO_CAPTURE_CLIENT = "{C8ADBD64-E71E-48A0-A4DE-185C395CD317}"
_IID_IDXGIDEVICE = "{54EC77FA-1377-44E6-8C32-88FD5F44C84C}"
_CLSCTX_ALL = 23
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = "00000003-0000-0010-8000-00aa00389b71"
_KSDATAFORMAT_SUBTYPE_PCM = "00000001-0000-0010-8000-00aa00389b71"
_RPC_E_CHANGED_MODE = -2147417850
#: 进程环回虚拟设备没有 mix format：``IAudioClient::GetMixFormat`` 返回
#: ``E_NOTIMPL``（0x80004001）。官方 ApplicationLoopback 示例因此固定用
#: PCM16 / 44.1 kHz / 立体声初始化，并在读取侧自行转换。
_E_NOTIMPL = 0x80004001 - (1 << 32)
LOOPBACK_FALLBACK_SAMPLE_RATE = 44_100
LOOPBACK_FALLBACK_CHANNELS = 2
LOOPBACK_FALLBACK_BITS = 16


def windows_build() -> int:
    """当前 Windows build；非 Windows 返回 0（供测试注入 / 平台判断）。"""

    if os.name != "nt":
        return 0
    try:
        return int(sys.getwindowsversion().build)
    except Exception:  # pragma: no cover - 非 CPython Windows
        return 0


def require_windows() -> None:
    """非 Windows 平台明确拒绝（不降级成别的截图方式）。"""

    if os.name != "nt":
        raise UnsupportedPlatformError(
            "screen:// 目前只在 Windows 上实现（WGC + WASAPI 进程环回），"
            f"当前平台 {os.name!r} 不支持"
        )


# ---------------------------------------------------------------------------
# 纯状态机
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WindowSnapshot:
    hwnd: int
    pid: int
    title: str = ""
    visible: bool = True
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def area(self) -> int:
        return max(0, self.rect[2]) * max(0, self.rect[3])


@dataclass(frozen=True, slots=True)
class MonitorSnapshot:
    index: int
    hmonitor: int
    name: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)


@dataclass(frozen=True, slots=True)
class ScreenSnapshot:
    """backend 每次采样的只读视图：窗口、前台句柄、进程树 PID 与显示器。"""

    windows: tuple[WindowSnapshot, ...] = ()
    foreground_hwnd: int | None = None
    pids: tuple[int, ...] = ()
    monitors: tuple[MonitorSnapshot, ...] = ()
    at_ms: int = 0


@dataclass(frozen=True, slots=True)
class WindowSelection:
    window: WindowSnapshot | None
    changed: bool = False
    reason: str | None = None


class ProcessTreeTracker:
    """用 psutil 维护根 PID 的后代集合；根消失即报错。"""

    def __init__(
        self,
        root_pid: int,
        *,
        process_factory: Callable[[int], Any] | None = None,
    ) -> None:
        if int(root_pid) <= 0:
            raise SourceError("进程树根 PID 必须 > 0")
        self.root_pid = int(root_pid)
        self._factory = process_factory
        self._pids: tuple[int, ...] = ()
        self._last_refresh = 0.0

    def _process(self, pid: int) -> Any:
        if self._factory is not None:
            return self._factory(pid)
        import psutil  # noqa: PLC0415 - 惰性导入

        return psutil.Process(pid)

    def refresh(self, now: float | None = None) -> tuple[int, ...]:
        now = time.monotonic() if now is None else now
        if self._pids and now - self._last_refresh < TREE_REFRESH_S:
            return self._pids
        try:
            root = self._process(self.root_pid)
            children = root.children(recursive=True)
        except Exception as exc:  # noqa: BLE001 - psutil 异常类型随版本变化
            raise SourceUnavailableError(
                f"进程树根 PID {self.root_pid} 不可用: {exc}"
            ) from None
        pids = {int(self.root_pid)}
        for child in children:
            try:
                pids.add(int(child.pid))
            except Exception:  # noqa: BLE001 - 进程在枚举中退出
                continue
        self._pids = tuple(sorted(pids))
        self._last_refresh = now
        return self._pids


class ActiveWindowTracker:
    """从窗口快照里选“进程树最近活跃可见顶层窗口”。

    只依赖快照与当前时间，便于测试覆盖：焦点切换、窗口出现/消失、同 PID 多窗口、
    无窗口（输出 ``reason="no_active_window"``，绝不回退到别的窗口）。
    """

    def __init__(self) -> None:
        self._last_active: dict[int, int] = {}
        self._current: int | None = None

    def observe(
        self,
        windows: Sequence[WindowSnapshot],
        *,
        tracked_pids: Sequence[int] | None,
        foreground_hwnd: int | None,
        now_ms: int,
    ) -> WindowSelection:
        allowed = None if tracked_pids is None else {int(pid) for pid in tracked_pids}
        candidates = [
            window
            for window in windows
            if window.visible
            and window.area > 0
            and (allowed is None or window.pid in allowed)
        ]
        seen = {window.hwnd for window in candidates}
        for hwnd in list(self._last_active):
            if hwnd not in seen:
                self._last_active.pop(hwnd, None)
        for window in candidates:
            if window.hwnd not in self._last_active:
                # 首次见到：视为刚活跃，避免把早已消失的窗口当成“最近”。
                self._last_active[window.hwnd] = now_ms
            if foreground_hwnd is not None and window.hwnd == foreground_hwnd:
                self._last_active[window.hwnd] = now_ms
        if not candidates:
            changed = self._current is not None
            self._current = None
            return WindowSelection(window=None, changed=changed, reason="no_active_window")
        chosen = max(candidates, key=lambda window: (self._last_active[window.hwnd], window.hwnd))
        changed = chosen.hwnd != self._current
        self._current = chosen.hwnd
        return WindowSelection(window=chosen, changed=changed)

    @property
    def current_hwnd(self) -> int | None:
        return self._current


# ---------------------------------------------------------------------------
# 原生 backend 契约
# ---------------------------------------------------------------------------


class AudioSession(Protocol):
    """系统 / 进程树音频采集会话：每次 ``read`` 返回一个 16 kHz 单声道块或 None。"""

    reason: str | None

    def read(self, timeout_ms: int = 200) -> AudioBlock | None: ...

    def close(self) -> None: ...


class ScreenBackend(Protocol):
    def open(self) -> None: ...

    def snapshot(self) -> ScreenSnapshot: ...

    def describe(self) -> Mapping[str, Any]: ...

    def capture_display(self, monitor: MonitorSnapshot) -> np.ndarray | None: ...

    def capture_window(self, window: WindowSnapshot) -> np.ndarray | None: ...

    def open_audio(
        self,
        *,
        root_pid: int | None,
        display_index: int | None,
    ) -> AudioSession | None: ...

    def close(self) -> None: ...


# ---------------------------------------------------------------------------
# ScreenSource（实时源）
# ---------------------------------------------------------------------------


class ScreenSource(RealtimeSource):
    """Windows 显示器 / 进程树窗口实时源。"""

    def __init__(
        self,
        spec: SourceSpec,
        *,
        analysis_fps: float,
        policy: Any = None,
        backend: ScreenBackend | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if spec.kind not in {"screen", "screen_process"}:
            raise SourceError(f"ScreenSource 不接受 {spec.kind}")
        self.spec = spec
        self.analysis_fps = max(0.1, float(analysis_fps))
        self.policy = policy
        self._backend = backend
        self._clock = clock
        self._sleep = sleep
        self._opened = False
        self._closed = False
        self._tracker = ActiveWindowTracker()
        self._monitor: MonitorSnapshot | None = None
        self._audio: AudioSession | None = None
        self._audio_reason: str | None = None
        self._started_at: float | None = None
        self._index = 0
        self.info = SourceInfo(uri=spec.normalized, kind=spec.kind)

    # -- 生命周期 -------------------------------------------------------

    def open(self) -> None:
        if self._opened:
            return
        if self._backend is None:
            require_windows()
        if self.spec.kind == "screen_process":
            self._check_pid_policy(self.spec.root_pid)
        backend = self._backend or WindowsNativeBackend(
            root_pid=self.spec.root_pid,
            display_index=self.spec.index,
        )
        self._backend = backend
        backend.open()
        snapshot = backend.snapshot()
        if self.spec.kind == "screen":
            self._monitor = self._select_monitor(snapshot)
        try:
            self._audio = backend.open_audio(
                root_pid=self.spec.root_pid if self.spec.kind == "screen_process" else None,
                display_index=self.spec.index if self.spec.kind == "screen" else None,
            )
        except AudioUnavailableError as exc:
            self._audio = None
            self._audio_reason = str(exc)
        if self._audio is not None and self._audio.reason:
            self._audio_reason = self._audio.reason
        description = dict(backend.describe())
        width = int(description.pop("width", 0) or 0)
        height = int(description.pop("height", 0) or 0)
        if self._monitor is not None:
            width, height = self._monitor.rect[2], self._monitor.rect[3]
            description.setdefault("monitor", self._monitor.name)
        self.info = SourceInfo(
            uri=self.spec.normalized,
            kind=self.spec.kind,
            width=width,
            height=height,
            fps=self.analysis_fps,
            seekable=False,
            audio=self._audio is not None,
            audio_reason=self._audio_reason,
            metadata=description,
        )
        self._opened = True
        self._started_at = self._clock()

    def _select_monitor(self, snapshot: ScreenSnapshot) -> MonitorSnapshot:
        index = int(self.spec.index or 0)
        for monitor in snapshot.monitors:
            if monitor.index == index:
                return monitor
        raise CaptureUnavailableError(
            f"显示器 {index} 不存在（可用 0..{max(0, len(snapshot.monitors) - 1)}）"
        )

    def _check_pid_policy(self, root_pid: int | None) -> None:
        if root_pid is None:
            raise SourceError("screen://process 缺少根 PID")
        policy = self.policy
        allowed = getattr(policy, "allowed_process_root_pids", None) if policy is not None else None
        if allowed is None:
            return
        low, high = int(allowed[0]), int(allowed[1])
        if not (low <= root_pid <= high):
            raise SourceError(
                f"根 PID {root_pid} 不在宿主允许区间 [{low}, {high}]；"
                "不允许借 screen://process 观察未授权进程"
            )

    # -- 读取 -----------------------------------------------------------

    def items(self, cancel: Any = None) -> Any:
        if not self._opened:
            raise SourceError("ScreenSource 尚未 open()")
        interval = 1.0 / self.analysis_fps
        next_frame = self._clock()
        capture_failures = 0
        backend = self._backend
        if backend is None:  # pragma: no cover - open() 保证
            raise SourceError("ScreenSource 没有 backend")
        while not self._closed:
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                return
            now = self._clock()
            # 音频独立于帧率：每轮都非阻塞取一块。
            if self._audio is not None:
                block = self._audio.read(timeout_ms=0)
                if block is not None:
                    yield SourceItem(audio=block)
            if now < next_frame:
                self._sleep(min(0.05, next_frame - now))
                continue
            next_frame = now + interval
            snapshot = backend.snapshot()
            image: np.ndarray | None
            if self.spec.kind == "screen_process":
                pids = snapshot.pids
                selection = self._tracker.observe(
                    snapshot.windows,
                    tracked_pids=pids,
                    foreground_hwnd=snapshot.foreground_hwnd,
                    now_ms=int(self._clock() * 1000),
                )
                if selection.window is None:
                    if selection.changed:
                        yield SourceItem(
                            event="screen.no_window",
                            data={"pids": list(pids), "reason": selection.reason},
                        )
                    continue
                if selection.changed:
                    yield SourceItem(
                        event="screen.window_switch",
                        data={
                            "hwnd": selection.window.hwnd,
                            "pid": selection.window.pid,
                            "title": selection.window.title,
                        },
                    )
                try:
                    image = backend.capture_window(selection.window)
                    capture_failures = 0
                except CaptureUnavailableError as exc:
                    capture_failures += 1
                    self._tracker = ActiveWindowTracker()
                    yield SourceItem(
                        event="screen.capture_failed",
                        data={"hwnd": selection.window.hwnd, "error": str(exc)},
                    )
                    if capture_failures >= MAX_CAPTURE_FAILURES:
                        raise
                    continue
            else:
                monitor = self._monitor
                if monitor is None:
                    raise CaptureUnavailableError("显示器未选择")
                image = backend.capture_display(monitor)
            if image is None:
                continue
            rgb = _normalize_rgb(image)
            timestamp = int((self._clock() - (self._started_at or now)) * 1000)
            yield SourceItem(
                frame=VideoFrame(
                    image=rgb,
                    timestamp_ms=timestamp,
                    wall_clock_ms=int(time.time() * 1000),
                )
            )
            self._index += 1

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._audio is not None:
            try:
                self._audio.close()
            except Exception:  # noqa: BLE001 - 释放失败不影响退出
                pass
            self._audio = None
        if self._backend is not None:
            try:
                self._backend.close()
            except Exception:  # noqa: BLE001
                pass


def _normalize_rgb(image: Any) -> np.ndarray:
    array = np.asarray(image)
    if array.ndim == 2:
        array = np.stack([array, array, array], axis=-1)
    if array.shape[-1] == 4:
        array = array[..., :3]
    if array.dtype != np.uint8:
        array = np.clip(array, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(array)


# ---------------------------------------------------------------------------
# 原生 backend
# ---------------------------------------------------------------------------


class WindowsNativeBackend:
    """Win32 窗口 / 显示器枚举 + WGC 捕获 + WASAPI 进程环回。

    原生依赖全部惰性导入：

    - 窗口 / 显示器枚举：``ctypes`` user32 / dwmapi（Windows 自带）；
    - 进程树：``psutil``；
    - WGC：``winrt-Windows.Graphics.Capture[.Interop]`` + Direct3D11 读回；
    - 进程环回音频：``ctypes`` 调 ``Mmdevapi.dll``（无需 comtypes）。

    任一能力缺失都抛明确错误（``CaptureUnavailableError`` /
    ``AudioUnavailableError`` / ``UnsupportedPlatformError``），绝不静默降级。
    """

    def __init__(
        self,
        *,
        root_pid: int | None = None,
        display_index: int | None = None,
    ) -> None:
        require_windows()
        self.root_pid = root_pid
        self.display_index = display_index
        self._user32: Any = None
        self._dwmapi: Any = None
        self._tree: ProcessTreeTracker | None = None
        self._capture: _WgcCapture | None = None
        self._capture_key: tuple[str, int] | None = None
        self._audio: AudioSession | None = None
        self._width = 0
        self._height = 0
        self._opened = False

    def open(self) -> None:
        if self._opened:
            return
        if windows_build() < WGC_MIN_BUILD:
            raise UnsupportedPlatformError(
                f"Windows Graphics Capture 需要 build >= {WGC_MIN_BUILD}，"
                f"当前 build={windows_build()}"
            )
        try:
            self._user32 = ctypes.windll.user32
            self._dwmapi = ctypes.windll.dwmapi
        except Exception as exc:  # noqa: BLE001
            raise UnsupportedPlatformError(f"无法加载 user32/dwmapi: {exc}") from None
        if self.root_pid is not None:
            self._tree = ProcessTreeTracker(self.root_pid)
            self._tree.refresh()
        self._opened = True

    # -- 快照 -----------------------------------------------------------

    def snapshot(self) -> ScreenSnapshot:
        pids: tuple[int, ...] = ()
        if self._tree is not None:
            pids = self._tree.refresh()
        windows = tuple(self._enumerate_windows(pids if pids else None))
        foreground = int(self._user32.GetForegroundWindow() or 0) or None
        monitors = tuple(self._enumerate_monitors())
        return ScreenSnapshot(
            windows=windows,
            foreground_hwnd=foreground,
            pids=pids,
            monitors=monitors,
            at_ms=int(time.monotonic() * 1000),
        )

    def _enumerate_windows(self, allowed_pids: Sequence[int] | None) -> list[WindowSnapshot]:
        user32 = self._user32
        dwmapi = self._dwmapi
        result: list[WindowSnapshot] = []
        allowed = None if allowed_pids is None else {int(pid) for pid in allowed_pids}
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd: Any, _lparam: Any) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    return True
                ex_style = int(user32.GetWindowLongW(hwnd, -20))  # GWL_EXSTYLE
                if ex_style & 0x00000080:  # WS_EX_TOOLWINDOW
                    return True
                cloaked = ctypes.c_int(0)
                if dwmapi.DwmGetWindowAttribute(
                    hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)  # DWMWA_CLOAKED
                ) == 0 and cloaked.value:
                    return True
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                process_id = int(pid.value)
                if allowed is not None and process_id not in allowed:
                    return True
                length = int(user32.GetWindowTextLengthW(hwnd))
                buffer = ctypes.create_unicode_buffer(max(1, length + 1))
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                rect = _Rect()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                width = int(rect.right) - int(rect.left)
                height = int(rect.bottom) - int(rect.top)
                if width <= 0 or height <= 0:
                    return True
                result.append(
                    WindowSnapshot(
                        hwnd=int(hwnd),
                        pid=process_id,
                        title=buffer.value,
                        visible=True,
                        rect=(int(rect.left), int(rect.top), width, height),
                    )
                )
            except Exception:  # noqa: BLE001 - 单个窗口枚举失败不中断全部
                return True
            return True

        user32.EnumWindows(enum_proc(callback), 0)
        return result

    def _enumerate_monitors(self) -> list[MonitorSnapshot]:
        user32 = self._user32
        monitors: list[MonitorSnapshot] = []

        class MonitorInfoEx(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_ulong),
                ("rcMonitor", _Rect),
                ("rcWork", _Rect),
                ("dwFlags", ctypes.c_ulong),
                ("szDevice", ctypes.c_wchar * 32),
            ]

        monitor_proc = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
        )

        def callback(hmonitor: Any, _hdc: Any, _rect: Any, _data: Any) -> bool:
            info = MonitorInfoEx()
            info.cbSize = ctypes.sizeof(info)
            if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                return True
            index = len(monitors)
            monitors.append(
                MonitorSnapshot(
                    index=index,
                    hmonitor=int(hmonitor),
                    name=str(info.szDevice),
                    rect=(
                        int(info.rcMonitor.left),
                        int(info.rcMonitor.top),
                        int(info.rcMonitor.right) - int(info.rcMonitor.left),
                        int(info.rcMonitor.bottom) - int(info.rcMonitor.top),
                    ),
                )
            )
            return True

        user32.EnumDisplayMonitors(None, None, monitor_proc(callback), 0)
        return monitors

    # -- 捕获 -----------------------------------------------------------

    def _session(
        self,
        key: tuple[str, int],
        factory: Callable[[], Any],
        size: tuple[int, int],
    ) -> Any:
        composite = (key, size[0], size[1])
        if self._capture is not None and self._capture_key == composite:
            return self._capture
        if self._capture is not None:
            self._capture.close()
            self._capture = None
        self._capture = _WgcCapture(factory(), size)
        self._capture_key = composite
        self._width, self._height = size
        return self._capture

    def capture_display(self, monitor: MonitorSnapshot) -> np.ndarray | None:
        try:
            from winrt.windows.graphics.capture.interop import (  # noqa: PLC0415
                create_for_monitor,
            )
        except ImportError as exc:
            raise CaptureUnavailableError(
                "显示器 WGC 捕获需要 winrt-Windows.Graphics.Capture.Interop："
                "请安装 liorium-video[capture]"
            ) from exc
        size = (max(1, monitor.rect[2]), max(1, monitor.rect[3]))
        session = self._session(
            ("monitor", monitor.hmonitor),
            lambda: create_for_monitor(monitor.hmonitor),
            size,
        )
        return session.next_frame(timeout=WGC_FRAME_TIMEOUT_S)

    def capture_window(self, window: WindowSnapshot) -> np.ndarray | None:
        try:
            from winrt.windows.graphics.capture.interop import (  # noqa: PLC0415
                create_for_window,
            )
        except ImportError as exc:
            raise CaptureUnavailableError(
                "进程窗口 WGC 捕获需要 winrt-Windows.Graphics.Capture.Interop："
                "请安装 liorium-video[capture]；不会用全屏裁剪冒充进程画面"
            ) from exc
        size = (max(1, window.rect[2]), max(1, window.rect[3]))
        session = self._session(
            ("window", window.hwnd),
            lambda: create_for_window(window.hwnd),
            size,
        )
        return session.next_frame(timeout=WGC_FRAME_TIMEOUT_S)

    # -- 音频 -----------------------------------------------------------

    def open_audio(
        self,
        *,
        root_pid: int | None,
        display_index: int | None,
    ) -> AudioSession | None:
        if root_pid is None:
            # screen://N 没有单一进程：采集默认渲染端点的全局系统声音。
            del display_index
            return WASAPISystemLoopback()
        build = windows_build()
        if build < PROCESS_LOOPBACK_MIN_BUILD:
            raise UnsupportedPlatformError(
                "WASAPI process loopback 需要 Windows 10 build "
                f">= {PROCESS_LOOPBACK_MIN_BUILD}，当前 build={build}"
            )
        return WASAPIProcessLoopback(root_pid=int(root_pid))

    def describe(self) -> Mapping[str, Any]:
        payload: dict[str, Any] = {
            "backend": "windows-native",
            "root_pid": self.root_pid,
            "display_index": self.display_index,
        }
        if self._width and self._height:
            payload["width"] = self._width
            payload["height"] = self._height
        return payload

    def close(self) -> None:
        if self._capture is not None:
            try:
                self._capture.close()
            except Exception:  # noqa: BLE001
                pass
            self._capture = None
        if self._audio is not None:
            try:
                self._audio.close()
            except Exception:  # noqa: BLE001
                pass
            self._audio = None


class _Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _WgcCapture:
    """一个 WGC 捕获会话：``create_for_window`` / ``create_for_monitor`` 产出的 item。

    使用 ``SoftwareBitmap`` 读回（简单、跨设备，慢一些）；像素格式 B8G8R8A8，
    输出 RGB。
    """

    def __init__(self, item: Any, size: tuple[int, int]) -> None:
        self._item = item
        self._size = size
        self._device: Any = None
        self._pool: Any = None
        self._session: Any = None
        self._closed = False
        self._start()

    def _start(self) -> None:
        from winrt.windows.graphics.capture import (  # noqa: PLC0415
            Direct3D11CaptureFramePool,
            GraphicsCaptureSession,
        )
        from winrt.windows.graphics.directx import (  # noqa: PLC0415
            DirectXPixelFormat,
        )

        if not GraphicsCaptureSession.is_supported():
            raise UnsupportedPlatformError("当前系统不支持 Windows Graphics Capture")
        item_size = getattr(self._item, "size", None)
        if item_size is not None:
            try:
                self._size = (max(1, int(item_size.width)), max(1, int(item_size.height)))
            except Exception:  # noqa: BLE001 - 某些版本用属性名不同
                pass
        device = _create_direct3d_device()
        self._device = device
        width, height = self._size
        self._pool = Direct3D11CaptureFramePool.create_free_threaded(
            device,
            DirectXPixelFormat.B8_G8_R8_A8_UINT_NORMALIZED,
            2,
            _size_int32(width, height),
        )
        session = self._pool.create_capture_session(self._item)
        session.is_cursor_capture_enabled = False
        if hasattr(session, "is_border_required"):
            session.is_border_required = False
        session.start_capture()
        self._session = session

    def next_frame(self, *, timeout: float = WGC_FRAME_TIMEOUT_S) -> np.ndarray | None:
        if self._closed:
            return None
        from winrt.windows.graphics.imaging import SoftwareBitmap  # noqa: PLC0415

        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            frame = self._pool.try_get_next_frame()
            if frame is None:
                time.sleep(WGC_POLL_S)
                continue
            try:
                bitmap = SoftwareBitmap.create_copy_from_surface_async(frame.surface).get()
                return _software_bitmap_to_rgb(bitmap)
            finally:
                frame.close()
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for target in (self._session, self._pool):
            if target is not None:
                try:
                    target.close()
                except Exception:  # noqa: BLE001
                    pass
        self._session = None
        self._pool = None


def _size_int32(width: int, height: int) -> Any:
    from winrt.windows.graphics import SizeInt32  # noqa: PLC0415

    try:
        return SizeInt32(width, height)
    except TypeError:  # pragma: no cover - 不同 pywinrt 版本的构造形式
        size = SizeInt32()
        size.width = width
        size.height = height
        return size


def _create_direct3d_device() -> Any:
    """创建 IDirect3DDevice（ctypes 建 ID3D11Device → QI IDXGIDevice → pywinrt 包装）。"""

    try:
        from winrt.windows.graphics.directx.direct3d11.interop import (  # noqa: PLC0415
            create_direct3d11_device_from_dxgi_device,
        )
    except ImportError as exc:
        raise CaptureUnavailableError(
            "WGC 需要 winrt-Windows.Graphics.DirectX.Direct3D11："
            "请安装 liorium-video[capture]"
        ) from exc
    d3d11 = ctypes.WinDLL("d3d11.dll")
    create = d3d11.D3D11CreateDevice
    create.restype = ctypes.c_long
    create.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    device = ctypes.c_void_p()
    context = ctypes.c_void_p()
    feature = ctypes.c_int()
    hr = create(
        None,
        1,  # D3D_DRIVER_TYPE_HARDWARE
        None,
        0x20,  # D3D11_CREATE_DEVICE_BGRA_SUPPORT
        None,
        0,
        7,  # D3D11_SDK_VERSION
        ctypes.byref(device),
        ctypes.byref(feature),
        ctypes.byref(context),
    )
    if hr < 0 or not device.value:
        raise CaptureUnavailableError(f"D3D11CreateDevice 失败: 0x{hr & 0xFFFFFFFF:08x}")
    dxgi = ctypes.c_void_p()
    try:
        hr = _com_call(
            device,
            0,
            ctypes.c_long,
            ctypes.POINTER(_Guid),
            ctypes.POINTER(ctypes.c_void_p),
        )(device, ctypes.byref(_guid(_IID_IDXGIDEVICE)), ctypes.byref(dxgi))
    except Exception:
        hr = -1
    if hr < 0 or not dxgi.value:
        raise CaptureUnavailableError("ID3D11Device 无法取得 IDXGIDevice")
    try:
        return create_direct3d11_device_from_dxgi_device(int(dxgi.value))
    except Exception as exc:  # noqa: BLE001
        raise CaptureUnavailableError(f"无法从 IDXGIDevice 创建 Direct3DDevice: {exc}") from None


class _Guid(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid_text(value: _Guid) -> str:
    import struct  # noqa: PLC0415
    import uuid  # noqa: PLC0415

    data = bytes(getattr(value, "Data4", b""))
    raw = struct.pack(">IHH", int(value.Data1), int(value.Data2), int(value.Data3)) + data
    return str(uuid.UUID(bytes=raw))


def _guid(text: str) -> _Guid:
    import uuid  # noqa: PLC0415

    value = uuid.UUID(text.strip("{}"))
    return _Guid(
        Data1=value.time_low,
        Data2=value.time_mid,
        Data3=value.time_hi_version,
        Data4=(ctypes.c_ubyte * 8)(*value.bytes[8:]),
    )


def _vtable_call(pointer: Any, index: int, restype: Any, *argtypes: Any) -> Any:
    """按 COM vtable 下标取函数指针（``pointer`` 是 ``c_void_p`` 接口指针）。"""

    vtable = ctypes.cast(
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0],
        ctypes.POINTER(ctypes.c_void_p),
    )
    address = vtable[index]
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return prototype(address)


_com_call = _vtable_call


def _software_bitmap_to_rgb(bitmap: Any) -> np.ndarray:
    """SoftwareBitmap(BGRA8) → uint8 RGB；失败抛 ``CaptureUnavailableError``。"""

    try:
        width = int(bitmap.pixel_width)
        height = int(bitmap.pixel_height)
        from winrt.windows.storage.streams import Buffer  # noqa: PLC0415

        buffer = Buffer(width * height * 4)
        bitmap.copy_to_buffer(buffer)
        raw = bytes(buffer)
    except Exception as exc:  # noqa: BLE001
        raise CaptureUnavailableError(f"WGC 帧读回失败: {exc}") from None
    array = np.frombuffer(raw, dtype=np.uint8)
    if array.size < width * height * 4:
        raise CaptureUnavailableError(
            f"WGC 帧字节数不足: {array.size} < {width * height * 4}"
        )
    pixels = array[: width * height * 4].reshape(height, width, 4)
    return np.ascontiguousarray(pixels[..., 2::-1])


# ---------------------------------------------------------------------------
# WASAPI 环回（系统默认渲染端点 / 进程树）
# ---------------------------------------------------------------------------


class _WASAPILoopbackBase:
    """WASAPI 环回读取路径：16 kHz 单声道 AudioBlock。

    子类只负责建立 ``IAudioClient`` 并填写实际采样格式；读取、静音包时间轴、
    重采样与关闭都在这里共用。
    """

    SAMPLE_RATE = 16_000

    def __init__(self) -> None:
        self.reason: str | None = None
        self._client: Any = None
        self._capture: Any = None
        self._event: Any = None
        self._pending = np.zeros(0, dtype=np.float32)
        self._sample_rate = self.SAMPLE_RATE
        self._channels = 1
        self._sample_format = "float32"
        self._emitted_samples = 0
        self._closed = False

    # -- 读取 -----------------------------------------------------------

    def read(self, timeout_ms: int = 200) -> AudioBlock | None:
        if self._closed:
            return None
        block = self._drain()
        if block is not None:
            return block
        if self._event is not None and timeout_ms > 0:
            try:
                ctypes.windll.kernel32.WaitForSingleObject(self._event, int(timeout_ms))
            except Exception:  # noqa: BLE001
                return None
        return self._drain()

    def _drain(self) -> AudioBlock | None:
        capture = self._capture
        if capture is None:
            return None
        frames: list[np.ndarray] = []
        while True:
            data, _flags = _read_packet(
                capture, self._channels, sample_format=self._sample_format
            )
            if data is None:
                break
            # 静音包已由 _read_packet 按帧数展开成全零 float32（时间轴不压缩）。
            frames.append(data)
        if not frames:
            return None
        audio = np.concatenate(frames)
        mono = audio.mean(axis=1) if audio.ndim == 2 and audio.size else np.zeros(0)
        resampled = _resample(mono.astype(np.float32), self._sample_rate, self.SAMPLE_RATE)
        self._pending = np.concatenate([self._pending, resampled])
        take = self.SAMPLE_RATE * PROCESS_AUDIO_CHUNK_MS // 1000
        if self._pending.size < take:
            return None
        chunk = self._pending[:take]
        self._pending = self._pending[take:]
        start_ms = int(self._emitted_samples * 1000 / self.SAMPLE_RATE)
        self._emitted_samples += len(chunk)
        return AudioBlock(samples=chunk, start_ms=start_ms, sample_rate=self.SAMPLE_RATE)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        client, self._client = self._client, None
        self._capture = None
        event, self._event = self._event, None
        if event:
            try:
                ctypes.windll.kernel32.CloseHandle(event)
            except Exception:  # noqa: BLE001
                pass
        if client is not None:
            try:
                _com_call(client, 11, ctypes.c_long)(client)  # IAudioClient::Stop
            except Exception:  # noqa: BLE001
                pass
            try:
                _com_call(client, 2, ctypes.c_ulong)(client)  # Release
            except Exception:  # noqa: BLE001
                pass


def _co_initialize_multithreaded() -> None:
    """初始化 MTA；已由别处初始化成 STA 时继续（音频客户端两种套间都能用）。"""

    hr = ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
    if hr < 0 and int(hr) != _RPC_E_CHANGED_MODE:
        raise OSError(f"CoInitializeEx 失败: 0x{hr & 0xFFFFFFFF:08x}")


class WASAPIProcessLoopback(_WASAPILoopbackBase):
    """WASAPI 进程树环回采集（``ActivateAudioInterfaceAsync``，一次 activation）。

    目标是**根 PID**：``INCLUDE_TARGET_PROCESS_TREE`` 由 Windows 自动包含全部后代，
    不逐 PID 采集混音。需要 Windows 10 build 20348+；失败抛
    :class:`AudioUnavailableError`（调用方记录 ``audio_reason``，绝不假装静音成功）。

    进程环回虚拟设备没有 mix format（``GetMixFormat`` → ``E_NOTIMPL``），此时按
    官方 ApplicationLoopback 用固定 PCM16 / 44.1 kHz / 立体声初始化；能用系统
    mix format（通常 48 kHz 立体声 float32）时优先跟随它。两种格式都在 Python
    侧解成 float32，再降为 16 kHz 单声道。
    """

    def __init__(self, *, root_pid: int) -> None:
        if int(root_pid) <= 0:
            raise AudioUnavailableError("WASAPI 进程环回需要正数根 PID")
        self.root_pid = int(root_pid)
        super().__init__()
        self._start()

    def _start(self) -> None:
        require_windows()
        build = windows_build()
        if build < PROCESS_LOOPBACK_MIN_BUILD:
            raise UnsupportedPlatformError(
                "WASAPI process loopback 需要 Windows 10 build "
                f">= {PROCESS_LOOPBACK_MIN_BUILD}，当前 build={build}"
            )
        try:
            _co_initialize_multithreaded()
            client, capture, event, fmt = _activate_process_loopback(self.root_pid)
        except AudioUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - 激活失败必须显式
            raise AudioUnavailableError(f"WASAPI 进程环回激活失败: {exc}") from None
        _apply_activation(self, client, capture, event, fmt)


class WASAPISystemLoopback(_WASAPILoopbackBase):
    """WASAPI 默认渲染端点环回：全局监听系统正在播放的所有声音。

    与进程环回不同，这里必须使用端点真实的 mix format（通常 48 kHz 立体声
    float32），不能用固定格式初始化。读取侧统一降为 16 kHz 单声道。
    """

    def __init__(self) -> None:
        super().__init__()
        self._start()

    def _start(self) -> None:
        require_windows()
        try:
            _co_initialize_multithreaded()
            client, capture, event, fmt = _activate_system_loopback()
        except AudioUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - 激活失败必须显式
            raise AudioUnavailableError(f"WASAPI 系统环回激活失败: {exc}") from None
        _apply_activation(self, client, capture, event, fmt)


def _apply_activation(
    session: _WASAPILoopbackBase,
    client: Any,
    capture: Any,
    event: int,
    fmt: Mapping[str, Any],
) -> None:
    session._client = client  # noqa: SLF001 - 同类内部装配
    session._capture = capture  # noqa: SLF001
    session._event = event  # noqa: SLF001
    session._sample_rate = int(fmt["sample_rate"])  # noqa: SLF001
    session._channels = int(fmt["channels"])  # noqa: SLF001
    session._sample_format = str(fmt.get("sample_format") or "float32")  # noqa: SLF001


def _loopback_format_plan(
    *,
    mix_hr: int,
    format_tag: int = 0,
    bits: int = 0,
    sample_rate: int = 0,
    channels: int = 0,
) -> dict[str, Any]:
    """决定 ``Initialize`` 与读取侧使用的采样格式。

    - mix format 可用且是 32-bit float ⇒ 跟随系统混音格式；
    - ``GetMixFormat`` 返回 ``E_NOTIMPL``（进程环回虚拟设备的正常行为）或给出
      非 float 格式 ⇒ 官方 ApplicationLoopback 的固定 PCM16 / 44.1k / 立体声。

    返回值带 ``source``（``mix_format`` / ``fallback_pcm16``）便于诊断；调用方不会
    因虚拟设备没有 mix format 就谎报“音频不可用”。
    """

    usable = (
        int(mix_hr) >= 0
        and int(format_tag) == _WAVE_FORMAT_IEEE_FLOAT
        and int(bits) == 32
        and int(sample_rate) > 0
        and int(channels) > 0
    )
    if usable:
        return {
            "source": "mix_format",
            "sample_format": "float32",
            "sample_rate": int(sample_rate),
            "channels": int(channels),
            "bits": 32,
        }
    return {
        "source": "fallback_pcm16",
        "sample_format": "pcm16",
        "sample_rate": LOOPBACK_FALLBACK_SAMPLE_RATE,
        "channels": LOOPBACK_FALLBACK_CHANNELS,
        "bits": LOOPBACK_FALLBACK_BITS,
    }


def _decode_audio_packet(
    payload: bytes, channels: int, sample_format: str = "float32"
) -> np.ndarray:
    """把一包环回字节按实际采样格式解成 ``frames x channels`` float32。"""

    channels = max(1, int(channels))
    if sample_format == "pcm16":
        array = np.frombuffer(payload, dtype="<i2").astype(np.float32) / 32768.0
    elif sample_format == "pcm32":
        array = np.frombuffer(payload, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sample_format == "float32":
        array = np.frombuffer(payload, dtype="<f4").astype(np.float32, copy=False)
    else:  # pragma: no cover - 内部只产生三种格式
        raise AudioUnavailableError(f"未知 WASAPI 采样格式: {sample_format!r}")
    if array.size % channels:
        array = array[: array.size - array.size % channels]
    return array.reshape(-1, channels)


def _system_format_plan(fmt_ptr: Any) -> dict[str, Any]:
    """读取默认渲染端点的真实 mix format；不支持时显式失败。

    系统环回不能用固定格式初始化：必须原样把 ``GetMixFormat`` 的格式传给
    ``IAudioClient::Initialize``。这里只决定 Python 读取侧如何解码。
    """

    class WaveFormatEx(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_ulong),
            ("nAvgBytesPerSec", ctypes.c_ulong),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    class WaveFormatExtensible(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("Format", WaveFormatEx),
            ("wValidBitsPerSample", ctypes.c_ushort),
            ("dwChannelMask", ctypes.c_ulong),
            ("SubFormat", _Guid),
        ]

    fmt = ctypes.cast(fmt_ptr, ctypes.POINTER(WaveFormatEx)).contents
    tag = int(fmt.wFormatTag)
    bits = int(fmt.wBitsPerSample)
    subformat = ""
    if tag == _WAVE_FORMAT_EXTENSIBLE and int(fmt.cbSize) >= 22:
        extended = ctypes.cast(fmt_ptr, ctypes.POINTER(WaveFormatExtensible)).contents
        bits = int(extended.wValidBitsPerSample) or bits
        subformat = _guid_text(extended.SubFormat)

    is_float = tag == _WAVE_FORMAT_IEEE_FLOAT or subformat == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
    is_pcm = tag == _WAVE_FORMAT_PCM or subformat == _KSDATAFORMAT_SUBTYPE_PCM
    if is_float and bits == 32:
        sample_format = "float32"
    elif is_pcm and bits == 16:
        sample_format = "pcm16"
    elif is_pcm and bits == 32:
        sample_format = "pcm32"
    else:
        raise AudioUnavailableError(
            "WASAPI 系统环回不支持当前 mix format："
            f"tag=0x{tag:04x} bits={bits} subformat={subformat or '-'}"
        )
    if int(fmt.nSamplesPerSec) <= 0 or int(fmt.nChannels) <= 0:
        raise AudioUnavailableError(
            f"WASAPI 系统环回 mix format 非法: rate={fmt.nSamplesPerSec} channels={fmt.nChannels}"
        )
    return {
        "source": "system_mix_format",
        "sample_format": sample_format,
        "sample_rate": int(fmt.nSamplesPerSec),
        "channels": int(fmt.nChannels),
        "bits": bits,
        "format_tag": tag,
        "subformat": subformat,
    }


def _release_com(pointer: Any) -> None:
    if pointer is None or not getattr(pointer, "value", None):
        return
    try:
        _com_call(pointer, 2, ctypes.c_ulong)(pointer)
    except Exception:  # noqa: BLE001
        pass


def _activate_system_loopback() -> tuple[Any, Any, int, Mapping[str, Any]]:
    """默认渲染端点 + ``AUDCLNT_STREAMFLAGS_LOOPBACK`` 建立系统全局环回。"""

    class WaveFormatEx(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_ulong),
            ("nAvgBytesPerSec", ctypes.c_ulong),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    ole32 = ctypes.windll.ole32
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_Guid),
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(_Guid),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    enumerator = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(_guid(_CLSID_MM_DEVICE_ENUMERATOR)),
        None,
        _CLSCTX_ALL,
        ctypes.byref(_guid(_IID_IMM_DEVICE_ENUMERATOR)),
        ctypes.byref(enumerator),
    )
    if hr < 0 or not enumerator.value:
        raise AudioUnavailableError(
            f"CoCreateInstance(IMMDeviceEnumerator) 失败: 0x{hr & 0xFFFFFFFF:08x}"
        )

    device = ctypes.c_void_p()
    client = ctypes.c_void_p()
    fmt_ptr = ctypes.c_void_p()
    event = 0
    try:
        # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender=0, eConsole=0)
        hr = _com_call(
            enumerator,
            4,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        )(enumerator, 0, 0, ctypes.byref(device))
        if hr < 0 or not device.value:
            raise AudioUnavailableError(
                f"GetDefaultAudioEndpoint 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        # IMMDevice::Activate(IID_IAudioClient, CLSCTX_ALL, NULL, &client)
        hr = _com_call(
            device,
            3,
            ctypes.c_long,
            ctypes.POINTER(_Guid),
            ctypes.c_ulong,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(
            device,
            ctypes.byref(_guid(_IID_IAUDIO_CLIENT)),
            _CLSCTX_ALL,
            None,
            ctypes.byref(client),
        )
        if hr < 0 or not client.value:
            raise AudioUnavailableError(
                f"IMMDevice::Activate(IAudioClient) 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        # IAudioClient::GetMixFormat (vtable index 8)
        hr = _com_call(
            client, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
        )(client, ctypes.byref(fmt_ptr))
        if hr < 0 or not fmt_ptr.value:
            raise AudioUnavailableError(
                f"IAudioClient::GetMixFormat 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        plan = _system_format_plan(fmt_ptr)

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateEventW.restype = ctypes.c_void_p
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_wchar_p,
        ]
        kernel32.WaitForSingleObject.restype = ctypes.c_ulong
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        event = int(kernel32.CreateEventW(None, False, False, None) or 0)
        if not event:
            raise AudioUnavailableError("创建 WASAPI 系统环回事件失败")

        flags = _AUDCLNT_STREAMFLAGS_LOOPBACK | _AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        # SHARED + LOOPBACK + EVENTCALLBACK，200ms 缓冲；系统环回必须使用 mix format。
        hr = _com_call(
            client,
            3,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_longlong,
            ctypes.c_longlong,
            ctypes.POINTER(WaveFormatEx),
            ctypes.c_void_p,
        )(
            client,
            0,
            flags,
            2_000_000,
            0,
            ctypes.cast(fmt_ptr, ctypes.POINTER(WaveFormatEx)),
            None,
        )
        if hr < 0:
            raise AudioUnavailableError(
                f"IAudioClient::Initialize 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        hr = _com_call(client, 13, ctypes.c_long, ctypes.c_void_p)(client, event)
        if hr < 0:
            raise AudioUnavailableError(
                f"IAudioClient::SetEventHandle 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        capture = ctypes.c_void_p()
        hr = _com_call(
            client,
            14,
            ctypes.c_long,
            ctypes.POINTER(_Guid),
            ctypes.POINTER(ctypes.c_void_p),
        )(client, ctypes.byref(_guid(_IID_IAUDIO_CAPTURE_CLIENT)), ctypes.byref(capture))
        if hr < 0 or not capture.value:
            raise AudioUnavailableError(
                f"GetService(IAudioCaptureClient) 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        hr = _com_call(client, 10, ctypes.c_long)(client)  # Start
        if hr < 0:
            raise AudioUnavailableError(
                f"IAudioClient::Start 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
    except BaseException:
        if event:
            try:
                ctypes.windll.kernel32.CloseHandle(event)
            except Exception:  # noqa: BLE001
                pass
        _release_com(client)
        raise
    finally:
        if fmt_ptr.value:
            try:
                ole32.CoTaskMemFree(fmt_ptr)
            except Exception:  # noqa: BLE001
                pass
        _release_com(device)
        _release_com(enumerator)
    return client, capture, event, plan


def _activate_process_loopback(
    root_pid: int,
) -> tuple[Any, Any, int, Mapping[str, Any]]:
    """一次 ``ActivateAudioInterfaceAsync``（root PID，包含后代）建立环回客户端。"""

    class ProcessLoopbackParams(ctypes.Structure):
        _fields_ = [
            ("TargetProcessId", ctypes.c_ulong),
            ("ProcessLoopbackMode", ctypes.c_int),
        ]

    class ActivationParams(ctypes.Structure):
        _fields_ = [
            ("ActivationType", ctypes.c_int),
            ("ProcessLoopbackParams", ProcessLoopbackParams),
        ]

    class Blob(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("pBlobData", ctypes.c_void_p)]

    class PropVariant(ctypes.Structure):
        _fields_ = [
            ("vt", ctypes.c_ushort),
            ("wReserved1", ctypes.c_ushort),
            ("wReserved2", ctypes.c_ushort),
            ("wReserved3", ctypes.c_ushort),
            ("blob", Blob),
        ]

    class WaveFormatEx(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_ulong),
            ("nAvgBytesPerSec", ctypes.c_ulong),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    params = ActivationParams(
        ActivationType=1,  # AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        ProcessLoopbackParams=ProcessLoopbackParams(
            TargetProcessId=int(root_pid),
            ProcessLoopbackMode=0,  # PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
        ),
    )
    prop = PropVariant()
    prop.vt = 65  # VT_BLOB
    prop.blob.cbSize = ctypes.sizeof(params)
    prop.blob.pBlobData = ctypes.cast(ctypes.byref(params), ctypes.c_void_p)

    mmdevapi = ctypes.WinDLL("Mmdevapi.dll")
    activate = mmdevapi.ActivateAudioInterfaceAsync
    activate.restype = ctypes.c_long
    activate.argtypes = [
        ctypes.c_wchar_p,
        ctypes.POINTER(_Guid),
        ctypes.POINTER(PropVariant),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]

    handler = _ActivateCompletionHandler()
    operation = ctypes.c_void_p()
    iid = _guid(_IID_IAUDIO_CLIENT)
    hr = activate(
        _VIRTUAL_PROCESS_LOOPBACK,
        ctypes.byref(iid),
        ctypes.byref(prop),
        handler.interface,
        ctypes.byref(operation),
    )
    if hr < 0:
        raise AudioUnavailableError(
            f"ActivateAudioInterfaceAsync 失败: 0x{hr & 0xFFFFFFFF:08x}"
        )
    client = handler.wait(timeout=10.0)
    if not client:
        raise AudioUnavailableError("ActivateAudioInterfaceAsync 未回调（超时）")

    # IAudioClient::GetMixFormat (vtable index 8)
    # 进程环回虚拟设备没有 mix format：返回 E_NOTIMPL 是**正常**的，不是失败。
    fmt_ptr = ctypes.c_void_p()
    mix_hr = _com_call(client, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
        client, ctypes.byref(fmt_ptr)
    )
    mix = None
    if mix_hr >= 0 and fmt_ptr.value:
        mix = ctypes.cast(fmt_ptr, ctypes.POINTER(WaveFormatEx)).contents
    try:
        if mix_hr < 0 and int(mix_hr) != _E_NOTIMPL:
            raise AudioUnavailableError(
                f"IAudioClient::GetMixFormat 失败: 0x{mix_hr & 0xFFFFFFFF:08x}"
            )
        plan = _loopback_format_plan(
            mix_hr=int(mix_hr),
            format_tag=int(mix.wFormatTag) if mix is not None else 0,
            bits=int(mix.wBitsPerSample) if mix is not None else 0,
            sample_rate=int(mix.nSamplesPerSec) if mix is not None else 0,
            channels=int(mix.nChannels) if mix is not None else 0,
        )

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateEventW.restype = ctypes.c_void_p
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_wchar_p,
        ]
        kernel32.WaitForSingleObject.restype = ctypes.c_ulong
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        event = kernel32.CreateEventW(None, False, False, None)
        if not event:
            raise AudioUnavailableError("创建 WASAPI 事件失败")
        flags = _AUDCLNT_STREAMFLAGS_LOOPBACK | _AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        if plan["source"] == "mix_format":
            init_format = ctypes.cast(fmt_ptr, ctypes.POINTER(WaveFormatEx))
        else:
            # 官方 ApplicationLoopback 固定格式：PCM16 / 44.1k / 立体声。
            fallback = WaveFormatEx(
                wFormatTag=_WAVE_FORMAT_PCM,
                nChannels=int(plan["channels"]),
                nSamplesPerSec=int(plan["sample_rate"]),
                nAvgBytesPerSec=(
                    int(plan["sample_rate"]) * int(plan["channels"]) * plan["bits"] // 8
                ),
                nBlockAlign=int(plan["channels"]) * plan["bits"] // 8,
                wBitsPerSample=int(plan["bits"]),
                cbSize=0,
            )
            init_format = ctypes.cast(ctypes.byref(fallback), ctypes.POINTER(WaveFormatEx))
        # Initialize(mode=SHARED, flags, bufferDuration=200ms, periodicity=0, format, sessionGuid=None)
        hr = _com_call(
            client,
            3,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_longlong,
            ctypes.c_longlong,
            ctypes.POINTER(WaveFormatEx),
            ctypes.c_void_p,
        )(client, 0, flags, 2_000_000, 0, init_format, None)
        if hr < 0:
            raise AudioUnavailableError(f"IAudioClient::Initialize 失败: 0x{hr & 0xFFFFFFFF:08x}")
        hr = _com_call(client, 13, ctypes.c_long, ctypes.c_void_p)(client, event)
        if hr < 0:
            raise AudioUnavailableError(f"IAudioClient::SetEventHandle 失败: 0x{hr & 0xFFFFFFFF:08x}")
        capture = ctypes.c_void_p()
        iid_capture = _guid(_IID_IAUDIO_CAPTURE_CLIENT)
        hr = _com_call(
            client, 14, ctypes.c_long, ctypes.POINTER(_Guid), ctypes.POINTER(ctypes.c_void_p)
        )(client, ctypes.byref(iid_capture), ctypes.byref(capture))
        if hr < 0 or not capture.value:
            raise AudioUnavailableError(
                f"GetService(IAudioCaptureClient) 失败: 0x{hr & 0xFFFFFFFF:08x}"
            )
        hr = _com_call(client, 10, ctypes.c_long)(client)  # Start
        if hr < 0:
            raise AudioUnavailableError(f"IAudioClient::Start 失败: 0x{hr & 0xFFFFFFFF:08x}")
    finally:
        if fmt_ptr.value:
            try:
                ctypes.windll.ole32.CoTaskMemFree(fmt_ptr)
            except Exception:  # noqa: BLE001
                pass
    return (
        client,
        capture,
        int(event),
        {
            **plan,
            "mix_format_hr": int(mix_hr),
        },
    )


class _ActivateCompletionHandler:
    """最小 ``IActivateAudioInterfaceCompletionHandler`` COM 对象（ctypes vtable）。"""

    _QUERY_INTERFACE = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_Guid), ctypes.POINTER(ctypes.c_void_p)
    )
    _ADD_REF = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    _RELEASE = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    _ACTIVATE = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)

    def __init__(self) -> None:
        self._done = threading.Event()
        self._client = 0
        self._alive = 0
        self._vtable = (ctypes.c_void_p * 4)()
        self._callbacks = [
            self._QUERY_INTERFACE(self._query_interface),
            self._ADD_REF(self._add_ref),
            self._RELEASE(self._release),
            self._ACTIVATE(self._activate_completed),
        ]
        for index, callback in enumerate(self._callbacks):
            self._vtable[index] = ctypes.cast(callback, ctypes.c_void_p).value
        self._object = (ctypes.c_void_p * 1)(ctypes.cast(self._vtable, ctypes.c_void_p))
        self.interface = ctypes.cast(self._object, ctypes.c_void_p)

    def _query_interface(self, this: Any, riid: Any, out: Any) -> int:
        # 激活要求 handler 是 agile：必须支持 IUnknown 与 IAgileObject。
        if not riid or not out:
            return -2147467262
        wanted = _guid_text(riid.contents)
        if wanted in {
            "00000000-0000-0000-c000-000000000046",  # IID_IUnknown
            "94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90",  # IID_IAgileObject
        }:
            out[0] = ctypes.cast(this, ctypes.c_void_p)
            return 0
        out[0] = ctypes.c_void_p()
        return -2147467262

    def _add_ref(self, this: Any) -> int:
        return 1

    def _release(self, this: Any) -> int:
        return 1

    def _activate_completed(self, this: Any, operation: Any) -> int:
        try:
            operation_ptr = ctypes.cast(operation, ctypes.c_void_p)
            result = ctypes.c_long()
            client = ctypes.c_void_p()
            hr = _com_call(
                operation_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_long),
                ctypes.POINTER(ctypes.c_void_p),
            )(operation_ptr, ctypes.byref(result), ctypes.byref(client))
            if hr >= 0 and result.value >= 0:
                self._client = int(client.value or 0)
        finally:
            self._done.set()
        return 0

    def wait(self, timeout: float) -> Any:
        if not self._done.wait(timeout) or not self._client:
            return ctypes.c_void_p()
        return ctypes.c_void_p(self._client)


def _read_packet(
    capture: Any, channels: int, *, sample_format: str = "float32"
) -> tuple[np.ndarray | None, int]:
    """从 IAudioCaptureClient 取一包音频；返回 ``(frames x channels float32, flags)``。"""

    data_ptr = ctypes.c_void_p()
    frames = ctypes.c_ulong()
    flags = ctypes.c_ulong()
    hr = _com_call(
        capture,
        3,
        ctypes.c_long,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
        ctypes.c_void_p,
    )(capture, ctypes.byref(data_ptr), ctypes.byref(frames), ctypes.byref(flags), None, None)
    if hr < 0:
        raise AudioUnavailableError(f"IAudioCaptureClient::GetBuffer 失败: 0x{hr & 0xFFFFFFFF:08x}")
    frame_count = int(frames.value)
    if frame_count <= 0:
        return None, 0
    channels = max(1, int(channels))
    try:
        if int(flags.value) & _AUDCLNT_BUFFERFLAGS_SILENT:
            # AUDCLNT_BUFFERFLAGS_SILENT 的缓冲区内容未定义，但**帧数有效**：
            # 必须按帧数补齐静音，否则后续 AudioBlock.start_ms 相对墙钟会压缩。
            return (
                np.zeros((frame_count, channels), dtype=np.float32),
                int(flags.value),
            )
        bytes_per_sample = {"pcm16": 2, "pcm32": 4, "float32": 4}.get(sample_format)
        if bytes_per_sample is None:  # pragma: no cover - 内部只产生三种格式
            raise AudioUnavailableError(f"未知 WASAPI 采样格式: {sample_format!r}")
        payload = ctypes.string_at(data_ptr, frame_count * bytes_per_sample * channels)
        array = _decode_audio_packet(payload, channels, sample_format)
    finally:
        _com_call(capture, 4, ctypes.c_long, ctypes.c_ulong)(capture, frames.value)
    return array, int(flags.value)


def _resample(samples: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate <= 0 or source_rate == target_rate or samples.size == 0:
        return np.ascontiguousarray(samples, dtype=np.float32)
    ratio = target_rate / float(source_rate)
    count = int(round(samples.size * ratio))
    if count <= 0:
        return np.zeros(0, dtype=np.float32)
    source_index = np.arange(count, dtype=np.float64) / ratio
    return np.interp(source_index, np.arange(samples.size), samples).astype(np.float32)


__all__ = [
    "PROCESS_AUDIO_CHUNK_MS",
    "PROCESS_LOOPBACK_MIN_BUILD",
    "TREE_REFRESH_S",
    "WGC_MIN_BUILD",
    "LOOPBACK_FALLBACK_BITS",
    "LOOPBACK_FALLBACK_CHANNELS",
    "LOOPBACK_FALLBACK_SAMPLE_RATE",
    "ActiveWindowTracker",
    "AudioSession",
    "MonitorSnapshot",
    "ProcessTreeTracker",
    "ScreenBackend",
    "ScreenSnapshot",
    "ScreenSource",
    "WASAPIProcessLoopback",
    "WASAPISystemLoopback",
    "WindowSelection",
    "WindowSnapshot",
    "WindowsNativeBackend",
    "require_windows",
    "windows_build",
]
