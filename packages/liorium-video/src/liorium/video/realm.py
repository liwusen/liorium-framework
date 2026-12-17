"""``StreamRealm`` —— 实时 watch / 离线 process 的视频能力包。

职责（计划 §4/§5/§8/§9）：

- execute 模块 ``stream`` 的宿主侧实现（``api.py`` 是白名单外壳）；
- 每个 watch 一个独立 ``VIDEO`` Processor 实例（``watch:<watch_id>``），同源去重、
  多源并行、``unwatch`` 强取消；
- 磁盘 SegmentStore（``<inbox>/stream/``）+ 只读 ``stream://`` VFS 投影；
- 实时通知 gate：``MAJOR + AUTO + images + 稳定 key``，有界未投递 / 待投递队列，
  溢出丢弃最旧通知并累计 omitted ranges；
- ASR 调度：实时有界等待（默认 3s）→ partial 发布；迟到结果原子更新 metadata 并
  发无图片 ``ENVIRONMENT`` 补偿；``unwatch`` 后不再调度 / 忽略迟到结果；
- TTL / 配额清理任务（只删 published，不删活动 staging）。

依赖方向：本包 → ``core`` / ``vfs`` / ``realm_base`` / ``core_tool`` / ``processor`` /
``speech``；不反向依赖 ``agent``。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import json
import os
import time
import uuid
import wave
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from liorium.core.errors import RealmError
from liorium.core.types import Text
from liorium.realm_base import BaseRealm
from liorium.speech import Transcript, TranscriptSegment, transcribe
from liorium.speech import load_config as load_speech_config
from liorium.vfs import VfsMount, VfsNode, VirtualFileSystem

from . import config as video_config
from .api import StreamAPI
from .config import (
    HostPolicy,
    ResolvedConfig,
    VideoConfigError,
    resolve_config,
)
from .config import (
    profiles as builtin_profiles,
)
from .models import (
    AsrSegment,
    AsrSlot,
    ProcessManifest,
    ProcessResult,
    SegmentMetadata,
    SegmentRef,
    WatchStatus,
)
from .pipeline import _readable_ocr_states
from .processor import start_config
from .sources import SourceSpec, parse_source
from .store import (
    CleanupReport,
    SegmentNotFoundError,
    SegmentStore,
    StoredOperationAudio,
    StoredSegment,
    StoreError,
)

STREAM_REALM_ID = "stream"
DOCS_PREFIX = "/docs/stream"
DOC_URI = "agent://docs/stream/STREAM.md"
MOUNT_PREFIX = "/stream"
CAPABILITY = "core.execute"
#: metadata / manifest 原子写临时文件后缀。
_TMP_SUFFIX = ".tmp"
#: 清理任务周期（秒）；只做 TTL / 配额，不是 watch 轮询。
CLEANUP_INTERVAL_S = 60.0
#: 每个 watch 的 VFS 事件记录上限。
MAX_SOURCE_EVENTS = 32
#: ASR 并发上限（本地 ASR 仍走 ASR Processor 的串行队列）。
#: 迟到 ASR 补偿的输入 id 前缀。
COMPENSATION_PREFIX = "stream:asr"


class StreamRealmError(RuntimeError):
    """StreamRealm 通用错误。"""


class StreamUsageError(StreamRealmError):
    """Agent 调用参数非法（源、profile、options、watch_id）。"""


class StreamDuplicateWatchError(StreamUsageError):
    """同一 Agent、同一标准化源已有活动 watch。"""

    def __init__(self, message: str, watch_id: str) -> None:
        super().__init__(message)
        self.watch_id = watch_id


class StreamNotFoundError(StreamRealmError):
    """watch / process 结果不存在（或属于别的 Agent）。"""


@dataclass(slots=True)
class _PendingNotification:
    segment_id: str
    text: str
    images: tuple[str, ...]
    start_ms: int
    end_ms: int
    videos: tuple[str, ...] = ()
    audios: tuple[str, ...] = ()


class _DeliveryGate:
    """每个 watch 一个实时通知 gate（有界、事件驱动、无定时器 / 无批处理）。"""

    def __init__(
        self,
        *,
        watch_id: str,
        host: Any,
        max_inflight: int,
        max_pending: int,
        log: Any,
    ) -> None:
        self.watch_id = str(watch_id)
        self.host = host
        self.max_inflight = max(1, int(max_inflight))
        self.max_pending = max(1, int(max_pending))
        self.log = log
        self._pending: deque[_PendingNotification] = deque()
        self._inflight: dict[str, _PendingNotification] = {}
        self._delivered: set[str] = set()
        self._omitted: list[tuple[int, int]] = []
        self._lock = asyncio.Lock()
        self._stopped = False
        self._counter = itertools.count(1)
        self._pushed = 0
        self._muted = 0
        self._dropped = 0

    # -- 统计 / 状态 ----------------------------------------------------

    @property
    def inflight(self) -> int:
        return len(self._inflight)

    @property
    def waiting(self) -> int:
        return len(self._pending)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "inflight": len(self._inflight),
            "pending": len(self._pending),
            "pushed": self._pushed,
            "muted": self._muted,
            "dropped": self._dropped,
            "omitted": len(self._omitted),
        }

    def input_id(self, segment_id: str) -> str:
        return f"stream:{self.watch_id}:{segment_id}"

    # -- 投递 -----------------------------------------------------------

    async def submit(self, notification: _PendingNotification) -> None:
        async with self._lock:
            if self._stopped:
                return
            if len(self._pending) >= self.max_pending:
                dropped = self._pending.popleft()
                self._record_omitted(dropped)
                self._dropped += 1
            self._pending.append(notification)
            self._pump()

    def _pump(self) -> None:
        while self._pending and len(self._inflight) < self.max_inflight:
            notification = self._pending.popleft()
            if not self._push(notification):
                self._record_omitted(notification)
                self._dropped += 1

    def _push(self, notification: _PendingNotification) -> bool:
        if self.host is None or not hasattr(self.host, "push_internal"):
            return False
        text = notification.text
        if self._omitted:
            text = f"{text}\n遗漏片段: {self._format_ranges(self._omitted)}"
            self._omitted.clear()
        try:
            self.host.push_internal(
                text,
                id=self.input_id(notification.segment_id),
                bucket="major",
                flags=0,
                auto=True,
                origin=f"stream:{self.watch_id}",
                images=tuple(notification.images),
                videos=tuple(notification.videos),
                audios=tuple(notification.audios),
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不能拖垮 watch
            self.log.warning("stream 通知 push 失败（%s）: %s", notification.segment_id, exc)
            return False
        self._inflight[self.input_id(notification.segment_id)] = notification
        self._pushed += 1
        return True

    async def handle_event(self, input_id: str, state: str) -> None:
        if state not in {"delivered", "expired", "dropped", "muted"}:
            return
        async with self._lock:
            notification = self._inflight.pop(input_id, None)
            if notification is None:
                return
            if state == "delivered":
                self._delivered.add(input_id)
            else:
                self._record_omitted(notification)
                if state == "muted":
                    self._muted += 1
            self._pump()

    async def handle_turn_done(self) -> None:
        """结束回合时释放被 context 卡住的额度。

        ``AUTO + MAJOR`` 在回合进行中会转成 ContextItem；``input.delivered``
        只在下一个模型安全点出现。如果这个回合结束、下一条流片段恰好没开新回合，
        gate 会永远停在 ``max_inflight``，后续片段只能被丢弃。回合结束即释放；
        新片段会在空闲时重新入 MAJOR，开下一回合。
        """

        async with self._lock:
            if self._stopped or not self._inflight:
                return
            self._inflight.clear()
            self._pump()

    async def late_update(
        self,
        segment_id: str,
        text: str,
        images: Sequence[str],
        videos: Sequence[str] = (),
        audios: Sequence[str] = (),
    ) -> None:
        """迟到 ASR：未投递时原位替换；已投递时发无图片 ENVIRONMENT 补偿。"""

        async with self._lock:
            if self._stopped:
                return
            input_id = self.input_id(segment_id)
            notification = self._inflight.get(input_id)
            if notification is not None and input_id not in self._delivered:
                notification.text = text
                notification.images = tuple(images)
                notification.videos = tuple(videos)
                notification.audios = tuple(audios)
                self._push(notification)
                return
            for pending in self._pending:
                if pending.segment_id == segment_id:
                    pending.text = text
                    pending.images = tuple(images)
                    pending.videos = tuple(videos)
                    pending.audios = tuple(audios)
                    return
            if notification is not None or input_id in self._delivered:
                await self._compensate(segment_id, text)

    async def _compensate(self, segment_id: str, text: str) -> None:
        if self.host is None or not hasattr(self.host, "push_internal"):
            return
        try:
            self.host.push_internal(
                f"视频 ASR 补充（{segment_id}）:\n{text}",
                id=f"{COMPENSATION_PREFIX}:{self.watch_id}:{segment_id}:{next(self._counter)}",
                bucket="environment",
                flags=0,
                auto=False,
                origin=f"stream:{self.watch_id}",
            )
        except Exception as exc:  # noqa: BLE001 - 补偿失败只记日志
            self.log.warning("stream ASR 补偿 push 失败（%s）: %s", segment_id, exc)

    def _record_omitted(self, notification: _PendingNotification) -> None:
        if notification.end_ms > notification.start_ms:
            self._omitted.append((notification.start_ms, notification.end_ms))

    @staticmethod
    def _format_ranges(ranges: Sequence[tuple[int, int]]) -> str:
        merged: list[list[int]] = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return ", ".join(f"{start}-{end}ms" for start, end in merged)

    async def stop(self) -> None:
        async with self._lock:
            self._stopped = True
            self._pending.clear()
            self._inflight.clear()
            self._omitted.clear()


@dataclass(slots=True)
class _Watch:
    watch_id: str
    spec: SourceSpec
    config: ResolvedConfig
    status: WatchStatus
    staging_root: Path
    lease: Any = None
    stream: Any = None
    consumer: asyncio.Task[Any] | None = None
    gate: _DeliveryGate | None = None
    ready: asyncio.Future[Any] | None = None
    source_info: dict[str, Any] = field(default_factory=dict)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_SOURCE_EVENTS))
    full_audio_uri: str | None = None
    asr_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    asr_semaphore: asyncio.Semaphore | None = None
    closed: bool = False
    error: str | None = None


def _offline_slot_count(item: Mapping[str, Any]) -> int:
    """process 返回项中实际有 WAV 的 ASR 槽位数，用于总进度。"""

    try:
        metadata = SegmentMetadata.from_dict(dict(item.get("metadata") or {}))
        indices = {
            int(entry.get("index"))
            for entry in item.get("audio") or ()
            if isinstance(entry, Mapping) and entry.get("index") is not None
        }
    except (TypeError, ValueError, KeyError):
        return 0
    return sum(1 for slot in metadata.asr if slot.index in indices)


class _AsrProgress:
    """按完成数/时间节流输出 ASR 进度；不轮询、不修改结果。"""

    def __init__(
        self,
        log: Any,
        *,
        label: str,
        total: int,
        concurrency: int,
        clock: Any = time.monotonic,
    ) -> None:
        self._log = log
        self._label = label
        self._total = max(0, int(total))
        self._concurrency = max(1, int(concurrency))
        self._clock = clock
        self._done = 0
        self._failed = 0
        self._started = float(clock())
        self._last = self._started
        self._next_percent = 10.0
        self._closed = False

    def start(self) -> None:
        if self._total:
            self._log.info(
                "%s ASR 开始: 0/%d，并发 %d",
                self._label,
                self._total,
                self._concurrency,
            )

    def advance(self, status: str) -> None:
        if self._closed:
            return
        self._done += 1
        if status == "failed":
            self._failed += 1
        now = float(self._clock())
        percent = self._done * 100.0 / max(1, self._total)
        due = self._done >= self._total or percent >= self._next_percent
        if due or now - self._last >= 5.0:
            self._log.info(
                "%s ASR 进度: %d/%d (%.1f%%)，完成 %d，失败 %d",
                self._label,
                self._done,
                self._total,
                percent,
                self._done - self._failed,
                self._failed,
            )
            while self._next_percent <= percent:
                self._next_percent += 10.0
            self._last = now

    def finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._total:
            self._log.info(
                "%s ASR 完成: %d/%d，完成 %d，失败 %d",
                self._label,
                self._done,
                self._total,
                self._done - self._failed,
                self._failed,
            )


class StreamRealm(BaseRealm):
    """视频流能力包（execute 模块 ``stream`` + 只读 ``stream://``）。"""

    id = STREAM_REALM_ID
    requires = ["core"]
    state_scope = "agent"
    instance_scope = "agent"
    Config = HostPolicy

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        self._policy: HostPolicy | None = None
        self._root: Path | None = None
        self._store: SegmentStore | None = None
        self._watches: dict[str, _Watch] = {}
        self._gates: dict[str, _DeliveryGate] = {}
        self._active_processes: set[str] = set()
        self._api = StreamAPI(self)
        self._execute_registry: Any = None
        self._event_task: asyncio.Task[Any] | None = None
        self._cleanup_task: asyncio.Task[Any] | None = None
        self._asr_semaphore: asyncio.Semaphore | None = None
        self._default_asr_provider: str | None = None
        self._mounts: dict[str, VfsMount] = {}
        self._store_watches: VfsNode | None = None
        self._store_results: VfsNode | None = None
        self._docs_vfs: VirtualFileSystem | None = None
        self._counter = itertools.count(1)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        ctx = self.ctx
        if ctx is None:  # pragma: no cover - BaseRealm.start() 保证
            raise RealmError("StreamRealm 还没 start()")
        try:
            policy = HostPolicy.model_validate(dict(self.config or {}))
        except Exception as exc:  # noqa: BLE001 - pydantic 异常类型不固定
            raise RealmError(f"StreamRealm.config 非法: {exc}") from None
        self._policy = policy
        try:
            self._default_asr_provider = load_speech_config().asr.provider
        except Exception:  # noqa: BLE001 - 配置缺失时仍按调用方 Provider
            self._default_asr_provider = None
        if not self._default_asr_provider and len(policy.allowed_asr_providers) == 1:
            self._default_asr_provider = policy.allowed_asr_providers[0]
        self._asr_semaphore = asyncio.Semaphore(self._asr_concurrency())
        self._root = self._resolve_root()
        self._store = SegmentStore(self._root)
        # 启动时清掉上次异常退出留下的 staging，并按 TTL / 配额先清一轮 published。
        self._store.cleanup_staging(active_operations=())
        self._store.cleanup(
            retention_seconds=policy.max_retention_seconds,
            max_segments=policy.max_segments_per_operation,
            quota_bytes=policy.disk_quota_bytes,
        )
        store_vfs = self._store.build_vfs()
        self._store_watches = store_vfs.root.children["watches"]
        self._store_results = store_vfs.root.children["results"]
        self._mounts = self._build_mounts()
        self._install_execute_module()
        self._install_event_source()
        self._cleanup_task = ctx.spawn(self._cleanup_loop(), name="stream-cleanup")
        self.log.info("StreamRealm 启动：root=%s policy=%s", self._root, policy.model_dump())

    async def on_stop(self) -> None:
        for watch_id in list(self._watches):
            with contextlib.suppress(Exception):
                await self.unwatch(watch_id, reason="realm_stop")
        if self._event_task is not None:
            self._event_task.cancel()
            self._event_task = None
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            self._cleanup_task = None
        self._uninstall_execute_module()
        self._watches.clear()
        self._gates.clear()
        self._mounts = {}
        self._store_watches = None
        self._store_results = None

    def _resolve_root(self) -> Path:
        ctx = self.ctx
        assert ctx is not None
        if ctx.inbox_dir is not None:
            return Path(ctx.inbox_dir) / "stream"
        # 独立使用（测试）：与 realm 状态文件同级。
        return Path(ctx.state.path).parent.parent / "stream"

    # ------------------------------------------------------------------
    # 四件套
    # ------------------------------------------------------------------

    def prompt_fragment(self) -> str:
        """稳定操作规则；高频进度只在 status.json / metadata。"""

        return (
            "视频：持续源（摄像头 / 屏幕 / 网络流）用 `execute` 的 `stream.watch(uri, profile, options)`；"
            "本地有限文件用 `stream.process(path, profile, options)`（不触发实时通知）。"
            "`screen://N` 的音频是默认输出设备的全局系统混音；需要按进程树隔离时用"
            "`screen://process/<pid>`。"
            "同一 Agent、同一来源只允许一个活动 watch；改参数必须先 `stream.unwatch(watch_id)` 再重建。"
            "游戏/动画要等动作或打字机结束再取图时，在 watch options 设 "
            "`segment.settle_ms`（screen 默认 800）并保持 `cut_on_activity_start=false`；"
            "`segment.typewriter=true` 会把 OCR 文字变化计入 settle，设 false 则忽略纯文字变化。"
            "watch 返回后不等待首段；结果在 `stream://watches/<watch_id>/` 下用 `read` 查看"
            "（拼图、summary、原帧、metadata）。实时通知是提示，不是完整结果；"
            "不要重复 watch 同一来源，也不要轮询等待。"
            f"完整接口与配置见 `{DOC_URI}`。"
        )

    def mounts(self) -> dict[str, VfsMount]:
        result = dict(self._mounts)
        docs = self._docs_mount()
        if docs is not None:
            result[DOCS_PREFIX] = docs
        return result

    # ------------------------------------------------------------------
    # execute 模块
    # ------------------------------------------------------------------

    def _install_execute_module(self) -> None:
        ctx = self.ctx
        if ctx is None:
            return
        try:
            registry = ctx.capability(CAPABILITY)
        except RealmError as exc:
            self.log.warning(
                "没有 %s 能力（未装配 core realm）：execute 模块 stream 不可用: %s",
                CAPABILITY,
                exc,
            )
            return
        registry.register(owner=STREAM_REALM_ID, name="stream", methods=self._api.methods())
        self._execute_registry = registry

    def _uninstall_execute_module(self) -> None:
        registry, self._execute_registry = self._execute_registry, None
        if registry is not None:
            with contextlib.suppress(Exception):
                registry.unregister(STREAM_REALM_ID, "stream")

    def _install_event_source(self) -> None:
        ctx = self.ctx
        host = getattr(ctx, "host", None) if ctx is not None else None
        subscribe = getattr(host, "subscribe_events", None)
        if subscribe is None:
            return
        self._event_task = ctx.spawn(self._event_loop(subscribe), name="stream-events")

    async def _event_loop(self, subscribe: Callable[[], Any]) -> None:
        try:
            async for event in subscribe():
                event_type = getattr(event, "type", "")
                if event_type == "done":
                    # 回合结束时，AUTO+MAJOR 若已被注入 context，input.delivered
                    # 要等下一回合才会出现；gate 不能把额度一直扣到那时。
                    for gate in list(self._gates.values()):
                        await gate.handle_turn_done()
                    continue
                if event_type != "input":
                    continue
                payload = getattr(event, "payload", {}) or {}
                input_id = str(payload.get("id") or "")
                state = str(payload.get("state") or "")
                watch_id = _watch_id_from_input(input_id)
                if not watch_id:
                    continue
                gate = self._gates.get(watch_id)
                if gate is None:
                    continue
                await gate.handle_event(input_id, state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 只读监听失败不能影响 Agent
            self.log.error("stream 事件监听中断: %s: %s", type(exc).__name__, exc)

    # ------------------------------------------------------------------
    # 公共 API（api.py 白名单调用）
    # ------------------------------------------------------------------

    async def watch(
        self,
        uri: str,
        profile: str = "generic",
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        policy = self._require_policy()
        spec = self._parse(uri)
        if spec.kind == "file":
            raise StreamUsageError(
                "watch 只接受持续源；有限本地文件请用 stream.process（离线处理不触发实时通知）"
            )
        if spec.scheme not in policy.allowed_schemes:
            raise StreamUsageError(
                f"源 scheme {spec.scheme!r} 不在宿主允许列表 {policy.allowed_schemes}"
            )
        resolved = self._resolve(profile, options, policy)
        for existing in self._watches.values():
            if existing.spec.normalized == spec.normalized:
                raise StreamDuplicateWatchError(
                    f"同一来源已有活动 watch: {existing.watch_id}（{existing.spec.normalized}）；"
                    "改参数请先 unwatch 再重建",
                    watch_id=existing.watch_id,
                )
        if len(self._watches) >= policy.max_active_watches:
            raise StreamUsageError(
                f"活动 watch 已达宿主上限 {policy.max_active_watches}；先 unwatch 一个"
            )
        watch_id = self._new_id("w")
        staging = self._store_root() / ".staging"
        staging.mkdir(parents=True, exist_ok=True)
        staging_root = self._store_root() / ".staging" / watch_id
        status = WatchStatus(
            watch_id=watch_id,
            state="starting",
            source=spec.normalized,
            profile=resolved.profile,
            config_fingerprint=resolved.fingerprint,
            created_at=_now_iso(),
            updated_at=_now_iso(),
        )
        watch = _Watch(
            watch_id=watch_id,
            spec=spec,
            config=resolved,
            status=status,
            staging_root=staging_root,
            ready=asyncio.get_running_loop().create_future(),
            asr_semaphore=asyncio.Semaphore(self._asr_concurrency(resolved)),
        )
        watch.gate = _DeliveryGate(
            watch_id=watch_id,
            host=getattr(self.ctx, "host", None),
            max_inflight=resolved.options.notifications.pending_deliveries,
            max_pending=resolved.options.notifications.pending_segments,
            log=self.log,
        )
        self._watches[watch_id] = watch
        self._gates[watch_id] = watch.gate
        self._write_status(watch)
        try:
            await self._start_watch_processor(watch)
            ready = watch.ready
            assert ready is not None
            await asyncio.wait_for(asyncio.shield(ready), timeout=policy.start_timeout_s)
        except BaseException as exc:
            await self._teardown_watch(watch, state="failed", error=f"{type(exc).__name__}: {exc}")
            if isinstance(exc, asyncio.TimeoutError):
                raise StreamRealmError(
                    f"watch 启动超时（{policy.start_timeout_s:g}s）：Source 未就绪"
                ) from None
            if isinstance(exc, StreamRealmError | StreamUsageError):
                raise
            raise StreamRealmError(f"watch 启动失败: {exc}") from exc
        if watch.closed:
            # 源在 ready 与返回之间就自然结束 / 失败：不要再把状态覆盖回 running。
            return self._watch_payload(watch)
        watch.status.state = "running"
        watch.status.updated_at = _now_iso()
        self._write_status(watch)
        return self._watch_payload(watch)

    async def process(
        self,
        uri: str,
        profile: str = "generic",
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        policy = self._require_policy()
        spec = self._parse(uri)
        if spec.kind != "file":
            raise StreamUsageError(
                "process 只接受本地有限可 seek 文件；实时源请用 stream.watch"
            )
        if spec.scheme not in policy.allowed_schemes:
            raise StreamUsageError(
                f"源 scheme {spec.scheme!r} 不在宿主允许列表 {policy.allowed_schemes}"
            )
        resolved = self._resolve(profile, options, policy)
        process_id = self._new_id("p")
        staging_root = self._store_root() / ".staging" / process_id
        self._active_processes.add(process_id)
        try:
            payload = {
                "mode": "process",
                "operation_id": process_id,
                "source": spec.to_dict(),
                "source_kind": spec.kind,
                "config": resolved.snapshot(),
                "output_root": str(staging_root),
            }
            result = await self._run_offline(process_id, resolved, payload)
            segments = list(result.get("segments") or [])
            concurrency = self._asr_concurrency(resolved)
            semaphore = asyncio.Semaphore(concurrency)
            progress = _AsrProgress(
                self.log,
                label=f"process {process_id}",
                total=sum(_offline_slot_count(item) for item in segments),
                concurrency=concurrency,
            )
            progress.start()
            try:
                published = list(
                    await asyncio.gather(
                        *(
                            self._publish_offline_segment(
                                process_id,
                                resolved,
                                item,
                                semaphore=semaphore,
                                progress=progress,
                            )
                            for item in segments
                        )
                    )
                )
            finally:
                progress.finish()
            audio = self._publish_operation_audio(
                process_id, kind="result", owner_id=process_id
            )
            manifest = self._build_manifest(
                process_id,
                spec,
                resolved,
                published,
                full_audio_uri=(
                    f"stream://{audio.relative_path}" if audio is not None else None
                ),
            )
            self._write_manifest(process_id, manifest)
            self._write_process_summary(process_id, spec, resolved, published)
            process_result = ProcessResult(
                process_id=process_id,
                manifest_uri=f"stream://results/{process_id}/manifest.json",
                manifest=manifest,
                segment_count=len(published),
            )
            return {
                "process_id": process_id,
                "manifest_uri": process_result.manifest_uri,
                "segment_count": len(published),
                "manifest": manifest.to_dict(),
                "result": process_result.to_dict(),
            }
        finally:
            self._active_processes.discard(process_id)
            if self._store is not None:
                with contextlib.suppress(Exception):
                    self._store.discard_staging(process_id)

    async def unwatch(self, watch_id: str, *, reason: str = "agent") -> dict[str, Any]:
        text = str(watch_id or "").strip()
        watch = self._watches.get(text)
        if watch is None:
            raise StreamNotFoundError(f"没有活动 watch: {watch_id!r}")
        await self._teardown_watch(watch, state="stopped", error=None)
        return {
            "watch_id": watch.watch_id,
            "state": "stopped",
            "reason": reason,
            "segments_preserved": watch.status.segment_count,
        }

    async def status(self, watch_id: str) -> dict[str, Any]:
        text = str(watch_id or "").strip()
        watch = self._watches.get(text)
        if watch is not None:
            return self._watch_payload(watch)
        payload = self._read_status_file(text)
        if payload is None:
            raise StreamNotFoundError(f"没有 watch: {watch_id!r}")
        return payload

    async def list(self) -> list[dict[str, Any]]:
        return [self._watch_payload(watch) for watch in self._watches.values()]

    async def profiles(self) -> dict[str, Any]:
        policy = self._require_policy()
        return {
            "profiles": builtin_profiles(),
            "limits": policy.model_dump(mode="json"),
            "notes": {
                "merge": "内置 Profile 与显式 options 深合并：字典逐层合并，数组与标量整体替换",
                "immutable": "watch 创建后配置不可变；改参数先 unwatch 再重建",
                "reject": "未知字段、越界、超过宿主硬上限整次拒绝，不静默截断",
            },
        }

    # ------------------------------------------------------------------
    # watch 内部
    # ------------------------------------------------------------------

    async def _start_watch_processor(self, watch: _Watch) -> None:
        from liorium.processor import (
            get_processor_manager,
        )

        manager = get_processor_manager()
        bound = getattr(manager, "bound_loop", None)
        if bound is None or bound() is None:
            manager.bind_loop()
        instance_id = f"watch:{watch.watch_id}"
        lease = manager.require(
            "VIDEO",
            requirer=f"stream:{watch.watch_id}",
            config=start_config(watch.config),
            instance_id=instance_id,
        )
        try:
            await lease.acquire()
            await lease.wait_until_ready(timeout=watch.config.policy.start_timeout_s)
        except BaseException:
            await self._release_lease(lease)
            raise
        watch.lease = lease
        payload = {
            "mode": "watch",
            "operation_id": watch.watch_id,
            "source": watch.spec.to_dict(),
            "source_kind": watch.spec.kind,
            "config": watch.config.snapshot(),
            "output_root": str(watch.staging_root),
        }
        watch.stream = lease.invoke_stream(
            payload, cancel_timeout=watch.config.policy.cancel_timeout_s
        )
        watch.consumer = self.ctx.spawn(
            self._consume_watch(watch),
            name=f"stream-watch-{watch.watch_id}",
        )

    async def _consume_watch(self, watch: _Watch) -> None:
        ready = watch.ready
        assert ready is not None
        try:
            if watch.stream is None:  # pragma: no cover - 启动顺序保证
                raise StreamRealmError("watch 没有 stream")
            async for item in watch.stream:
                if watch.closed:
                    return
                if not isinstance(item, Mapping):
                    raise StreamRealmError(f"VIDEO stream item 非法: {type(item).__name__}")
                kind = str(item.get("kind") or "")
                if kind == "ready":
                    watch.source_info = dict(item.get("source") or {})
                    watch.status.state = "running"
                    if not ready.done():
                        ready.set_result(watch.source_info)
                    continue
                if kind == "event":
                    watch.events.append(
                        {
                            "name": str(item.get("name") or ""),
                            "data": dict(item.get("data") or {}),
                            "at": _now_iso(),
                        }
                    )
                    continue
                if kind == "segment":
                    await self._finish_realtime_segment(watch, item)
                    continue
                self.log.warning("未知 VIDEO stream item kind=%r", kind)
            if not watch.closed:
                await self._settle_watch_end(watch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 失败必须反映到 status
            message = f"{type(exc).__name__}: {exc}"
            watch.error = message
            watch.status.error = message
            if not ready.done():
                ready.set_exception(StreamRealmError(f"watch 启动失败: {message}"))
                ready.exception()  # 标记已获取，避免 "exception never retrieved"
            self.log.error("watch %s 失败: %s", watch.watch_id, message)
            await self._teardown_watch(watch, state="failed", error=message)

    async def _settle_watch_end(self, watch: _Watch) -> None:
        """源自然结束：释放 worker / ASR / staging / 活动槽位，保留 status 与 segments。"""

        if watch.closed:
            return
        await self._teardown_watch(watch, state="ended", error=None)

    async def _finish_realtime_segment(self, watch: _Watch, item: Mapping[str, Any]) -> None:
        if watch.closed:
            return
        metadata = SegmentMetadata.from_dict(dict(item.get("metadata") or {}))
        if metadata.segment_id != str(item.get("segment_id") or metadata.segment_id):
            raise StreamRealmError("segment item 的 segment_id 不一致")
        directory = self._safe_staging_dir(watch.staging_root, str(item.get("directory") or ""))
        audio = self._audio_entries(directory.parent, item.get("audio"))
        segments = self._asr_slots(metadata)
        if watch.config.options.asr.enabled and segments:
            segments = tuple(
                slot
                if slot.index in audio
                else _replace_slot(slot, status="failed", error="ASR 音频缺失")
                for slot in segments
            )
        grace_s = max(0, watch.config.options.asr.grace_ms) / 1000.0
        tasks: dict[int, asyncio.Task[Any]] = {}
        if watch.config.options.asr.enabled and segments:
            for slot in segments:
                if slot.index in audio:
                    tasks[slot.index] = self._schedule_asr(watch, metadata, slot, audio[slot.index])
        progress = _AsrProgress(
            self.log,
            label=f"watch {watch.watch_id}/{metadata.segment_id}",
            total=len(tasks),
            concurrency=self._asr_concurrency(watch.config),
        )
        progress.start()
        for task in tasks.values():
            task.add_done_callback(_asr_task_progress(progress))
        completed: dict[int, AsrSlot] = {}
        pending: dict[int, asyncio.Task[Any]] = {}
        if tasks:
            watch.status.asr_status = "running"
            if grace_s > 0:
                done, _still = await asyncio.wait(set(tasks.values()), timeout=grace_s)
            else:
                done = {task for task in tasks.values() if task.done()}
            for index, task in tasks.items():
                if task in done or task.done():
                    completed[index] = self._asr_result_slot(segments, index, task)
                else:
                    pending[index] = task
        slots = tuple(completed.get(slot.index, slot) for slot in segments)
        for index in pending:
            slots = tuple(
                _replace_slot(slot, status="partial") if slot.index == index else slot
                for slot in slots
            )
        metadata = _replace_metadata(metadata, asr=slots)
        stored = self._publish_watch_segment(watch, metadata, directory)
        watch.status.segment_count += 1
        watch.status.last_segment_id = metadata.segment_id
        watch.status.asr_status = _asr_state(slots, pending=bool(pending))
        watch.status.updated_at = _now_iso()
        if metadata.degraded:
            watch.status.degraded_reasons = tuple(sorted(set(
                (*watch.status.degraded_reasons, *metadata.degraded)
            )))
        if metadata.missing:
            watch.status.missing = tuple(sorted(set((*watch.status.missing, *metadata.missing))))
        self._write_status(watch)
        notification = self._realtime_notification(watch, stored)
        if watch.gate is not None:
            await watch.gate.submit(notification)
        if pending and watch.gate is not None and not watch.closed:
            self._spawn_late_asr(watch, metadata.segment_id, pending, progress)
        else:
            progress.finish()

    def _spawn_late_asr(
        self,
        watch: _Watch,
        segment_id: str,
        pending: dict[int, asyncio.Task[Any]],
        progress: _AsrProgress | None = None,
    ) -> None:
        async def waiter() -> None:
            try:
                await asyncio.gather(*pending.values(), return_exceptions=True)
            finally:
                if progress is not None:
                    progress.finish()
            if watch.closed:
                return
            try:
                stored = (
                    self._store.get_segment("watch", watch.watch_id, segment_id)
                    if self._store
                    else None
                )
            except StoreError:
                stored = None
            if stored is None:
                return
            updated = []
            changed = False
            for slot in stored.metadata.asr:
                task = pending.get(slot.index)
                if task is None:
                    updated.append(slot)
                    continue
                new_slot = self._asr_result_slot(list(stored.metadata.asr), slot.index, task)
                updated.append(new_slot)
                changed = changed or new_slot.status != slot.status
            if not changed:
                return
            try:
                stored = self._store.update_metadata(
                    "watch",
                    watch.watch_id,
                    segment_id,
                    metadata=_replace_metadata(stored.metadata, asr=tuple(updated)),
                )
            except (StoreError, SegmentNotFoundError):
                return
            watch.status.updated_at = _now_iso()
            watch.status.asr_status = _asr_state(updated, pending=False)
            self._write_status(watch)
            if watch.gate is not None:
                notification = self._realtime_notification(watch, stored)
                await watch.gate.late_update(
                    segment_id,
                    notification.text,
                    notification.images,
                    notification.videos,
                    notification.audios,
                )

        task = self.ctx.spawn(waiter(), name=f"stream-asr-{segment_id}") if self.ctx else None
        if task is not None:
            watch.asr_tasks.add(task)
            task.add_done_callback(watch.asr_tasks.discard)

    def _schedule_asr(
        self,
        watch: _Watch,
        metadata: SegmentMetadata,
        slot: AsrSlot,
        audio: Mapping[str, Any],
    ) -> asyncio.Task[Any]:
        async def run() -> AsrSlot:
            semaphore = watch.asr_semaphore or self._asr_semaphore
            assert semaphore is not None
            async with semaphore:
                return await self._transcribe(watch, metadata, slot, audio)

        task = self.ctx.spawn(  # type: ignore[union-attr]
            run(), name=f"stream-asr-{metadata.segment_id}-{slot.index}"
        )
        watch.asr_tasks.add(task)
        task.add_done_callback(watch.asr_tasks.discard)
        return task

    async def _transcribe(
        self,
        watch: _Watch,
        metadata: SegmentMetadata,
        slot: AsrSlot,
        audio: Mapping[str, Any],
    ) -> AsrSlot:
        try:
            payload = self._read_audio(watch.config, audio, watch.staging_root)
            transcript = await transcribe(
                payload,
                filename=str(audio.get("file") or "audio.wav").split("/")[-1],
                mime="audio/wav",
                provider=watch.config.options.asr.provider,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - ASR 失败降级，不终止 watch
            self.log.warning(
                "ASR 失败 watch=%s segment=%s slot=%d: %s: %s",
                watch.watch_id,
                metadata.segment_id,
                slot.index,
                type(exc).__name__,
                exc,
            )
            return _replace_slot(slot, status="failed", error=f"{type(exc).__name__}: {exc}")
        return _transcript_slot(slot, transcript)

    def _asr_result_slot(
        self,
        slots: Sequence[AsrSlot],
        index: int,
        task: asyncio.Task[Any],
    ) -> AsrSlot:
        slot = next((item for item in slots if item.index == index), None)
        if slot is None:
            raise StreamRealmError(f"ASR 结果找不到槽位 index={index}")
        if task.cancelled():
            return _replace_slot(slot, status="failed", error="cancelled")
        exc = task.exception()
        if exc is not None:
            return _replace_slot(slot, status="failed", error=f"{type(exc).__name__}: {exc}")
        return task.result()

    def _asr_slots(self, metadata: SegmentMetadata) -> tuple[AsrSlot, ...]:
        return tuple(metadata.asr)

    def _read_audio(
        self,
        config: ResolvedConfig,
        audio: Mapping[str, Any],
        operation_root: Path,
    ) -> bytes:
        relative = str(audio.get("file") or "")
        sample_rate = int(audio.get("sample_rate") or 0)
        if not relative:
            raise StreamRealmError("ASR 音频缺少 file")
        if sample_rate and sample_rate != 16_000:
            raise StreamRealmError(
                f"ASR 音频采样率 {sample_rate} 不是 16 kHz（不静默重采样）"
            )
        root = Path(operation_root).resolve()
        target = (root / relative).resolve(strict=False)
        if not target.is_relative_to(root.resolve()):
            raise StreamRealmError(f"ASR 音频路径越界: {relative}")
        if not target.is_file():
            raise StreamRealmError(f"ASR 音频不存在: {relative}")
        return target.read_bytes()

    def _publish_watch_segment(
        self,
        watch: _Watch,
        metadata: SegmentMetadata,
        directory: Path,
    ) -> StoredSegment:
        if self._store is None:
            raise StreamRealmError("StreamRealm 未启动")
        expected = self._store.staging_segment_dir(watch.watch_id, metadata.segment_id)
        if directory.resolve() != expected.resolve():
            raise StreamRealmError(
                f"segment staging 目录越界: {directory} != {expected}"
            )
        return self._store.publish(
            watch.watch_id,
            metadata.segment_id,
            kind="watch",
            owner_id=watch.watch_id,
            metadata=metadata,
        )

    def _realtime_notification(self, watch: _Watch, stored: StoredSegment) -> _PendingNotification:
        metadata = stored.metadata
        base = f"stream://watches/{watch.watch_id}/segments/{metadata.segment_id}"
        images: list[str] = []
        if metadata.contact_sheet:
            images.append(f"{base}/{metadata.contact_sheet.file}")
        for entry in metadata.frames[:3]:
            images.append(f"{base}/{entry.file}")
        videos: tuple[str, ...] = ()
        audios: tuple[str, ...] = ()
        if metadata.media_kind == "video":
            if metadata.video is not None and metadata.video.file:
                videos = (f"{base}/{metadata.video.file}",)
        elif metadata.audio is not None and metadata.audio.file:
            audios = (f"{base}/{metadata.audio.file}",)
        timeline = metadata.timeline
        asr_text = _asr_text(metadata)
        lines = [
            f"[视频片段] {watch.spec.normalized} · {metadata.segment_id}",
            f"时间: {timeline.start_ms}-{timeline.end_ms}ms（{timeline.duration_ms / 1000:.1f}s）",
        ]
        if metadata.summary:
            lines.append(f"摘要: {base}/summary.md")
        if metadata.contact_sheet:
            lines.append(f"拼图: {base}/{metadata.contact_sheet.file}")
        if metadata.frames:
            lines.append(f"原帧: {len(metadata.frames)} 张，见 {base}/frames/")
        lines.append(f"metadata: {base}/metadata.json")
        for uri in videos:
            lines.append(f"视频: {uri}")
        for uri in audios:
            lines.append(f"音频: {uri}")
        if asr_text:
            lines.append(f"ASR: {asr_text}")
        if metadata.missing:
            lines.append(f"缺失: {', '.join(metadata.missing)}")
        if metadata.degraded:
            lines.append(f"降级: {', '.join(metadata.degraded)}")
        return _PendingNotification(
            segment_id=metadata.segment_id,
            text="\n".join(lines),
            images=tuple(images),
            start_ms=timeline.start_ms,
            end_ms=timeline.end_ms,
            videos=videos,
            audios=audios,
        )

    async def _teardown_watch(
        self,
        watch: _Watch,
        *,
        state: str,
        error: str | None,
    ) -> None:
        if watch.closed:
            return
        watch.closed = True
        self._watches.pop(watch.watch_id, None)
        watch.status.state = state
        watch.status.updated_at = _now_iso()
        if error is not None:
            watch.status.error = error
        # 先落一份终态 status：后续释放 lease / ASR 可能 await，期间 status()
        # 只能从文件读，不能看到旧的 running。
        self._write_status(watch)
        if watch.gate is not None:
            await watch.gate.stop()
        self._gates.pop(watch.watch_id, None)
        consumer, watch.consumer = watch.consumer, None
        if consumer is not None and consumer is not asyncio.current_task():
            consumer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await consumer
        for task in list(watch.asr_tasks):
            task.cancel()
        watch.asr_tasks.clear()
        stream, watch.stream = watch.stream, None
        if stream is not None:
            with contextlib.suppress(Exception):
                await stream.aclose()
        lease, watch.lease = watch.lease, None
        if lease is not None:
            await self._release_lease(lease)
        if state == "ended":
            audio = self._publish_operation_audio(
                watch.watch_id, kind="watch", owner_id=watch.watch_id
            )
            if audio is not None:
                watch.full_audio_uri = f"stream://{audio.relative_path}"
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.discard_staging(watch.watch_id)
        self._write_status(watch)

    async def _release_lease(self, lease: Any) -> None:
        acquired = getattr(lease, "_acquired", None)
        released = getattr(lease, "_released", False)
        if acquired is None or (acquired and not released):
            with contextlib.suppress(Exception):
                lease.release()
        # 停止该实例的 worker（不影响其他 watch / shared ASR）。
        try:
            from liorium.processor import get_processor_manager

            manager = get_processor_manager()
            await manager.stop(lease.name, instance_id=lease.instance_id)
        except Exception as exc:  # noqa: BLE001 - 回收失败只记日志
            self.log.warning("停止 Processor %s[%s] 失败: %s", lease.name, lease.instance_id, exc)

    # ------------------------------------------------------------------
    # 离线 process 内部
    # ------------------------------------------------------------------

    async def _run_offline(
        self,
        process_id: str,
        config: ResolvedConfig,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        from liorium.processor import get_processor_manager

        manager = get_processor_manager()
        bound = getattr(manager, "bound_loop", None)
        if bound is None or bound() is None:
            manager.bind_loop()
        instance_id = f"process:{process_id}"
        lease = manager.require(
            "VIDEO",
            requirer=f"stream:{process_id}",
            config=start_config(config),
            instance_id=instance_id,
        )
        try:
            await lease.acquire()
            await lease.wait_until_ready(timeout=config.policy.start_timeout_s)
            result = await lease.invoke(dict(payload))
        finally:
            await self._release_lease(lease)
        if not isinstance(result, Mapping):
            raise StreamRealmError(f"VIDEO process 返回非法结果: {type(result).__name__}")
        return dict(result)

    async def _publish_offline_segment(
        self,
        process_id: str,
        config: ResolvedConfig,
        item: Mapping[str, Any],
        *,
        semaphore: asyncio.Semaphore | None = None,
        progress: _AsrProgress | None = None,
    ) -> StoredSegment:
        if self._store is None:
            raise StreamRealmError("StreamRealm 未启动")
        metadata = SegmentMetadata.from_dict(dict(item.get("metadata") or {}))
        directory = self._safe_staging_dir(
            self._store_root() / ".staging" / process_id,
            str(item.get("directory") or ""),
        )
        audio = self._audio_entries(directory.parent, item.get("audio"))
        slots = [
            slot
            if slot.index in audio
            else _replace_slot(slot, status="failed", error="ASR 音频缺失")
            for slot in metadata.asr
        ]
        tasks: list[tuple[int, asyncio.Task[Any]]] = []
        concurrency = self._asr_concurrency(config)
        local_progress = progress is None
        semaphore = semaphore or asyncio.Semaphore(concurrency)
        if progress is None:
            progress = _AsrProgress(
                self.log,
                label=f"process {process_id}/{metadata.segment_id}",
                total=sum(1 for slot in slots if slot.index in audio),
                concurrency=concurrency,
            )
            progress.start()
        for slot in slots:
            entry = audio.get(slot.index)
            if entry is None:
                continue
            task = self.ctx.spawn(  # type: ignore[union-attr]
                self._offline_transcribe(
                    config, slot, entry, process_id, semaphore=semaphore
                ),
                name=f"stream-asr-{process_id}-{metadata.segment_id}-{slot.index}",
            )
            tasks.append((slot.index, task))
        for _index, task in tasks:
            task.add_done_callback(_asr_task_progress(progress))
        if tasks:
            await asyncio.gather(*(task for _index, task in tasks), return_exceptions=True)
        if local_progress:
            progress.finish()
        done: dict[int, AsrSlot] = {}
        for index, task in tasks:
            done[index] = self._asr_result_slot(slots, index, task)
        metadata = _replace_metadata(
            metadata, asr=tuple(done.get(slot.index, slot) for slot in slots)
        )
        expected = self._store.staging_segment_dir(process_id, metadata.segment_id)
        if directory.resolve() != expected.resolve():
            raise StreamRealmError(
                f"离线 segment staging 目录越界: {directory} != {expected}"
            )
        return self._store.publish(
            process_id,
            metadata.segment_id,
            kind="result",
            owner_id=process_id,
            metadata=metadata,
        )

    async def _offline_transcribe(
        self,
        config: ResolvedConfig,
        slot: AsrSlot,
        audio: Mapping[str, Any],
        process_id: str,
        *,
        semaphore: asyncio.Semaphore | None = None,
    ) -> AsrSlot:
        semaphore = semaphore or self._asr_semaphore
        assert semaphore is not None
        async with semaphore:
            try:
                payload = self._read_audio(
                    config, audio, self._store_root() / ".staging" / process_id
                )
                filename = str(audio.get("file") or "audio.wav").split("/")[-1]
                transcript = await self._transcribe_with_split(
                    config,
                    payload,
                    filename=filename,
                    provider=config.options.asr.provider,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 显式失败，不中断其他段
                self.log.warning(
                    "ASR 失败 process=%s slot=%d file=%s: %s: %s",
                    process_id,
                    slot.index,
                    audio.get("file"),
                    type(exc).__name__,
                    exc,
                )
                return _replace_slot(slot, status="failed", error=f"{type(exc).__name__}: {exc}")
            return _transcript_slot(slot, transcript)

    async def _transcribe_with_split(
        self,
        config: ResolvedConfig,
        payload: bytes,
        *,
        filename: str,
        provider: str | None,
        depth: int = 0,
    ) -> Transcript:
        """超时/过长时在中间二分 WAV；最多两级，失败向上抛。"""

        try:
            return await transcribe(
                payload,
                filename=filename,
                mime="audio/wav",
                provider=provider,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 仅对超时做有界拆分
            if depth >= 2 or not _is_timeout_error(exc):
                raise
            split = _split_wav_bytes(payload)
            if split is None:
                raise
            left, right, left_ms = split
            first = await self._transcribe_with_split(
                config, left, filename=f"{filename}.part1.wav",
                provider=provider, depth=depth + 1,
            )
            second = await self._transcribe_with_split(
                config, right, filename=f"{filename}.part2.wav",
                provider=provider, depth=depth + 1,
            )
            return _merge_transcripts(first, second, left_ms)

    def _asr_concurrency(self, config: ResolvedConfig | None = None) -> int:
        if config is None:
            return 40 if (self._default_asr_provider or "").lower() == "deepseek" else 4
        return config.options.asr.concurrency_for(self._default_asr_provider)

    def _build_manifest(
        self,
        process_id: str,
        spec: SourceSpec,
        config: ResolvedConfig,
        segments: Sequence[StoredSegment],
        *,
        full_audio_uri: str | None = None,
    ) -> ProcessManifest:
        refs: list[SegmentRef] = []
        created = _now_iso()
        expires_ms = 0
        for stored in segments:
            metadata = stored.metadata
            base = f"stream://results/{process_id}/segments/{metadata.segment_id}"
            frames = tuple(f"{base}/{entry.file}" for entry in metadata.frames)
            full_resolution = tuple(
                f"{base}/{entry.full_resolution}"
                for entry in metadata.frames
                if entry.full_resolution
            )
            refs.append(
                SegmentRef(
                    segment_id=metadata.segment_id,
                    start_ms=metadata.timeline.start_ms,
                    end_ms=metadata.timeline.end_ms,
                    metadata_uri=f"{base}/metadata.json",
                    contact_sheet_uri=(
                        f"{base}/{metadata.contact_sheet.file}" if metadata.contact_sheet else None
                    ),
                    summary_uri=f"{base}/summary.md" if metadata.summary else None,
                    frames=frames,
                    full_resolution=full_resolution,
                    media_kind=metadata.media_kind,
                    video_uri=(
                        f"{base}/{metadata.video.file}"
                        if metadata.video is not None and metadata.video.file
                        else None
                    ),
                    audio_uri=(
                        f"{base}/{metadata.audio.file}"
                        if metadata.audio is not None and metadata.audio.file
                        else None
                    ),
                )
            )
            created = metadata.created_at or created
            expires_ms = max(expires_ms, metadata.expires_at_ms)
        return ProcessManifest(
            process_id=process_id,
            source=spec.normalized,
            profile=config.profile,
            segments=tuple(refs),
            summary_uri=f"stream://results/{process_id}/summary.md",
            created_at=created,
            expires_at=_iso_from_ms(expires_ms) if expires_ms else "",
            full_audio_uri=full_audio_uri,
        )

    # ------------------------------------------------------------------
    # 清理 / VFS
    # ------------------------------------------------------------------

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(CLEANUP_INTERVAL_S)
                await self.cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 清理不能死
                self.log.error("stream 清理失败: %s", exc)

    async def cleanup_once(self) -> CleanupReport:
        """按 TTL / 段数 / 配额清理 published；活动 staging 不删。"""

        store = self._store
        policy = self._policy
        if store is None or policy is None:
            return CleanupReport()
        active = set(self._watches) | set(self._active_processes)
        store.cleanup_staging(active_operations=tuple(active))
        return store.cleanup(
            retention_seconds=policy.max_retention_seconds,
            max_segments=policy.max_segments_per_operation,
            quota_bytes=policy.disk_quota_bytes,
        )

    def _build_mounts(self) -> dict[str, VfsMount]:
        vfs = VirtualFileSystem(root_name="stream", owner_id="video")
        vfs.root.description = "视频 watch / process 结果（只读）"
        vfs.root.children["profiles"] = self._profiles_node()
        vfs.root.children["watches"] = self._watches_node()
        vfs.root.children["results"] = self._results_node()
        return {
            MOUNT_PREFIX: VfsMount(
                prefix=MOUNT_PREFIX,
                vfs=vfs,
                readonly=True,
                description="视频结果（profile / watch 状态 / segment 拼图与原帧 / 离线 manifest）",
            )
        }

    def _profiles_node(self) -> VfsNode:
        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            profile = name[:-5] if name.endswith(".json") else ""
            if profile not in video_config.PROFILE_NAMES:
                return None
            return VfsNode(
                name=name,
                content=Text(json.dumps(
                    builtin_profiles()[profile], ensure_ascii=False, indent=2
                )),
                readonly=True,
                should_be_included_in_search=False,
            )

        def _children(_node: VfsNode) -> list[VfsNode]:
            return [
                _child(_node, f"{name}.json")
                for name in video_config.PROFILE_NAMES
                if _child(_node, f"{name}.json") is not None
            ]

        return VfsNode(
            name="profiles",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=_children,
        )

    def _watches_node(self) -> VfsNode:
        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            return self._watch_owner_node(name)

        def _children(_node: VfsNode) -> list[VfsNode]:
            store = self._store
            if store is None:
                return []
            return [
                node
                for owner in store.list_owners("watch")
                if (node := self._watch_owner_node(owner)) is not None
            ]

        return VfsNode(
            name="watches",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=_children,
        )

    def _watch_owner_node(self, watch_id: str) -> VfsNode | None:
        base = self._store_watches
        store = self._store
        if base is None or store is None:
            return None
        if not (store.root / "watches" / watch_id).is_dir():
            return None
        owner = base.child_provider(base, watch_id) if base.child_provider else None
        if owner is None:
            return None
        owner.children["status.json"] = VfsNode(
            name="status.json",
            provider=lambda _node, wid=watch_id: self._status_content(wid),
            readonly=True,
            should_be_included_in_search=False,
        )
        return owner

    def _status_content(self, watch_id: str) -> Text | None:
        watch = self._watches.get(watch_id)
        if watch is not None:
            return Text(json.dumps(self._watch_payload(watch), ensure_ascii=False, indent=2))
        payload = self._read_status_file(watch_id)
        if payload is None:
            return None
        return Text(json.dumps(payload, ensure_ascii=False, indent=2))

    def _results_node(self) -> VfsNode:
        def _child(_node: VfsNode, name: str) -> VfsNode | None:
            return self._result_owner_node(name)

        def _children(_node: VfsNode) -> list[VfsNode]:
            store = self._store
            if store is None:
                return []
            return [
                node
                for owner in store.list_owners("result")
                if (node := self._result_owner_node(owner)) is not None
            ]

        return VfsNode(
            name="results",
            is_directory=True,
            readonly=True,
            should_be_included_in_search=False,
            child_provider=_child,
            children_provider=_children,
        )

    def _result_owner_node(self, process_id: str) -> VfsNode | None:
        base = self._store_results
        store = self._store
        if base is None or store is None:
            return None
        if not (store.root / "results" / process_id).is_dir():
            return None
        owner = base.child_provider(base, process_id) if base.child_provider else None
        if owner is None:
            return None
        owner.children["manifest.json"] = VfsNode(
            name="manifest.json",
            provider=lambda _node, pid=process_id: self._manifest_content(pid),
            readonly=True,
            should_be_included_in_search=False,
        )
        owner.children["summary.md"] = VfsNode(
            name="summary.md",
            provider=lambda _node, pid=process_id: self._summary_content(pid),
            readonly=True,
            should_be_included_in_search=False,
        )
        return owner

    def _manifest_content(self, process_id: str) -> Text | None:
        if self._store is None:
            return None
        path = self._store.root / "results" / process_id / "manifest.json"
        try:
            return Text(path.read_text(encoding="utf-8"))
        except OSError:
            return None

    def _summary_content(self, process_id: str) -> Text | None:
        if self._store is None:
            return None
        path = self._store.root / "results" / process_id / "summary.md"
        try:
            return Text(path.read_text(encoding="utf-8"))
        except OSError:
            return None

    def _docs_mount(self) -> VfsMount | None:
        if self._docs_vfs is None:
            try:
                text = (
                    resources.files("liorium.video")
                    .joinpath("docs", "STREAM.md")
                    .read_text(encoding="utf-8")
                )
            except (FileNotFoundError, ModuleNotFoundError):
                return None
            vfs = VirtualFileSystem(root_name="stream-docs", owner_id="video:docs")
            vfs.root.children["STREAM.md"] = VfsNode(
                name="STREAM.md",
                content=Text(text),
                readonly=True,
                description="视频流 / 有限视频处理的完整接口与 VFS 指南",
            )
            self._docs_vfs = vfs
        return VfsMount(
            prefix=DOCS_PREFIX,
            vfs=self._docs_vfs,
            readonly=True,
            description="视频能力完整文档（STREAM.md）",
        )

    # ------------------------------------------------------------------
    # 小工具
    # ------------------------------------------------------------------

    def _require_policy(self) -> HostPolicy:
        if self._policy is None:
            raise StreamRealmError("StreamRealm 未启动")
        return self._policy

    def _store_root(self) -> Path:
        if self._store is None:
            if self._root is None:
                raise StreamRealmError("StreamRealm 未启动")
            return self._root
        return self._store.root

    def _publish_operation_audio(
        self,
        operation_id: str,
        *,
        kind: str,
        owner_id: str,
    ) -> StoredOperationAudio | None:
        """发布已关闭的 operation 完整音频；缺失或失败时返回 None，不伪造 URI。"""

        store = self._store
        if store is None:
            return None
        source = store.root / ".staging" / operation_id / "media" / "full_audio.wav"
        if not source.is_file():
            return None
        try:
            return store.publish_operation_audio(
                operation_id, kind=kind, owner_id=owner_id
            )
        except StoreError as exc:
            self.log.warning(
                "发布 operation 完整音频失败 %s/%s: %s", kind, owner_id, exc
            )
            return None

    def _parse(self, uri: str) -> SourceSpec:
        if not isinstance(uri, str) or not uri.strip():
            raise StreamUsageError("source 不能为空")
        try:
            return parse_source(uri)
        except StreamUsageError:
            raise
        except Exception as exc:  # noqa: BLE001 - 源解析错误统一成使用错误
            raise StreamUsageError(str(exc)) from None

    def _resolve(
        self,
        profile: str,
        options: Mapping[str, Any] | None,
        policy: HostPolicy,
    ) -> ResolvedConfig:
        if not isinstance(profile, str) or not profile:
            raise StreamUsageError("profile 必须是内置名称：screen / generic")
        if options is not None and not isinstance(options, Mapping):
            raise StreamUsageError("options 必须是对象")
        try:
            return resolve_config(profile, options, policy=policy)
        except VideoConfigError as exc:
            raise StreamUsageError(str(exc)) from None

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:10]}"

    def _safe_staging_dir(self, operation_root: Path, directory: str) -> Path:
        if not directory:
            raise StreamRealmError("segment 缺少 staging directory")
        candidate = Path(directory).resolve(strict=False)
        if not candidate.is_relative_to(operation_root.resolve()):
            raise StreamRealmError(f"segment 目录越界: {directory}")
        return candidate

    def _audio_entries(self, operation_root: Path, raw: Any) -> dict[int, dict[str, Any]]:
        entries: dict[int, dict[str, Any]] = {}
        if not isinstance(raw, Sequence):
            return entries
        root = operation_root.resolve()
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            relative = str(item.get("file") or "")
            if not relative:
                continue
            candidate = (root / relative).resolve(strict=False)
            if not candidate.is_relative_to(root):
                raise StreamRealmError(f"ASR 音频路径越界: {relative}")
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            entries[index] = dict(item)
        return entries

    def _watch_payload(self, watch: _Watch) -> dict[str, Any]:
        return self._status_payload(watch)

    def _status_payload(self, watch: _Watch) -> dict[str, Any]:
        gate = watch.gate
        status = watch.status
        if gate is not None:
            status.queue_depth = gate.inflight + gate.waiting
        payload = status.to_dict()
        payload["vfs"] = f"stream://watches/{watch.watch_id}/"
        payload["source_info"] = dict(watch.source_info)
        payload["events"] = list(watch.events)
        payload["delivery"] = gate.stats if gate is not None else {}
        payload["media"] = {"full_audio_uri": watch.full_audio_uri}
        return payload

    def _write_status(self, watch: _Watch) -> None:
        path = self._status_path(watch.watch_id)
        try:
            _atomic_json(path, self._status_payload(watch))
        except OSError as exc:  # noqa: BLE001 - 状态写失败不该打断采集
            self.log.warning("写 watch 状态失败 %s: %s", path, exc)

    def _status_path(self, watch_id: str) -> Path:
        return self._store_root() / "watches" / watch_id / "status.json"

    def _read_status_file(self, watch_id: str) -> dict[str, Any] | None:
        if not watch_id or any(ch in watch_id for ch in ("/", "\\", "..")):
            return None
        path = self._status_path(watch_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _write_manifest(self, process_id: str, manifest: ProcessManifest) -> None:
        if self._store is None:
            raise StreamRealmError("StreamRealm 未启动")
        path = self._store.root / "results" / process_id / "manifest.json"
        _atomic_json(path, manifest.to_dict())

    def _write_process_summary(
        self,
        process_id: str,
        spec: SourceSpec,
        config: ResolvedConfig,
        segments: Sequence[StoredSegment],
    ) -> None:
        if self._store is None:
            raise StreamRealmError("StreamRealm 未启动")
        chapters: list[list[StoredSegment]] = []
        current: list[StoredSegment] = []
        chapter_start = 0
        for stored in segments:
            timeline = stored.metadata.timeline
            if current and timeline.end_ms - chapter_start >= 60_000:
                chapters.append(current)
                current = []
            if not current:
                chapter_start = timeline.start_ms
            current.append(stored)
        if current:
            chapters.append(current)

        lines = [
            "# 视频处理摘要",
            "",
            f"- 源: {spec.normalized}",
            f"- profile: {config.profile}",
            f"- 片段: {len(segments)}",
            f"- 章节: {len(chapters)}（按 60 秒聚合）",
            "",
        ]
        for index, chapter in enumerate(chapters, start=1):
            start = chapter[0].metadata.timeline.start_ms
            end = chapter[-1].metadata.timeline.end_ms
            lines.append(
                f"## {_format_ms(start)}-{_format_ms(end)} · 第{index}章"
            )
            frames: list[str] = []
            seen: set[tuple[str, int]] = set()
            for stored in chapter:
                metadata = stored.metadata
                base = f"segments/{metadata.segment_id}"
                for entry in metadata.frames:
                    key = (metadata.segment_id, entry.timestamp_ms)
                    if key in seen:
                        continue
                    seen.add(key)
                    frames.append(
                        f"[{_format_ms(entry.timestamp_ms)}]({base}/{entry.file})"
                    )
                    if len(frames) >= 8:
                        break
                if len(frames) >= 8:
                    break
            lines.append(f"- 帧: {', '.join(frames) if frames else '无'}")
            texts: list[str] = []
            for stored in chapter:
                for slot in stored.metadata.asr:
                    if slot.status == "done" and slot.text:
                        text = slot.text.strip()
                        if text and text not in texts:
                            texts.append(text)
            lines.append(f"- ASR: {' / '.join(texts) if texts else '无'}")
            ocr_states = [
                state
                for stored in chapter
                for state in stored.metadata.ocr
            ]
            readable = _readable_ocr_states(ocr_states)
            if readable:
                lines.append("- OCR:")
                for state in readable:
                    lines.append(
                        f"  - [{_format_ms(state.start_ms)}-{_format_ms(state.end_ms)}] "
                        f"{state.text}"
                    )
            elif not any(
                stored.metadata.processing.ocr_enabled for stored in chapter
            ):
                lines.append("- OCR: 未启用")
            elif any(
                "ocr_failed" in stored.metadata.degraded
                or "ocr" in stored.metadata.processing.disabled_stages
                for stored in chapter
            ):
                lines.append("- OCR: 不可用或识别失败")
            else:
                lines.append("- OCR: 无文本")
            lines.append("")
        path = self._store.root / "results" / process_id / "summary.md"
        _atomic_text(path, "\n".join(lines).rstrip() + "\n")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _format_ms(value: int) -> str:
    total = max(0, int(value)) // 1000
    return f"{total // 60}:{total % 60:02d}"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _iso_from_ms(epoch_ms: int) -> str:
    if epoch_ms <= 0:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch_ms / 1000))


def _watch_id_from_input(input_id: str) -> str | None:
    if not input_id.startswith("stream:"):
        return None
    parts = input_id.split(":", 2)
    if len(parts) < 3 or not parts[1]:
        return None
    return parts[1]


def _replace_slot(slot: AsrSlot, **changes: Any) -> AsrSlot:
    data = slot.to_dict()
    for key, value in changes.items():
        if key == "segments":
            data["segments"] = [item.to_dict() if hasattr(item, "to_dict") else dict(item) for item in value]
        else:
            data[key] = value
    data["version"] = int(slot.version) + 1
    return AsrSlot.from_dict(data)


def _replace_metadata(metadata: SegmentMetadata, **changes: Any) -> SegmentMetadata:
    data = metadata.to_dict()
    for key, value in changes.items():
        if key == "asr":
            data["asr"] = [slot.to_dict() for slot in value]
        else:
            data[key] = value
    return SegmentMetadata.from_dict(data)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    text = str(exc).lower()
    return "timeout" in text or "timed out" in text or "超时" in text


def _split_wav_bytes(payload: bytes) -> tuple[bytes, bytes, int] | None:
    """把 16-bit PCM WAV 从中间切开；返回两段字节和第一段毫秒数。"""

    try:
        with wave.open(io.BytesIO(payload), "rb") as reader:
            channels = reader.getnchannels()
            width = reader.getsampwidth()
            rate = reader.getframerate()
            frames = reader.readframes(reader.getnframes())
    except Exception:  # noqa: BLE001 - 非法 WAV 交给上层失败
        return None
    frame_size = max(1, channels * width)
    total = len(frames) // frame_size
    if total < 2:
        return None
    split = total // 2
    left_frames = frames[: split * frame_size]
    right_frames = frames[split * frame_size :]
    if not left_frames or not right_frames:
        return None

    def encode(data: bytes) -> bytes:
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(channels)
            writer.setsampwidth(width)
            writer.setframerate(rate)
            writer.writeframes(data)
        return buffer.getvalue()

    return encode(left_frames), encode(right_frames), int(round(split * 1000 / rate))


def _merge_transcripts(first: Any, second: Any, offset_ms: int) -> Transcript:
    first_text = str(getattr(first, "text", "") or "").strip()
    second_text = str(getattr(second, "text", "") or "").strip()
    text = " ".join(item for item in (first_text, second_text) if item)
    first_segments = getattr(first, "segments", None)
    second_segments = getattr(second, "segments", None)
    segments: tuple[TranscriptSegment, ...] | None = None
    if first_segments is not None or second_segments is not None:
        merged: list[TranscriptSegment] = []
        for segment in first_segments or ():
            merged.append(
                TranscriptSegment(
                    int(getattr(segment, "start_ms", 0)),
                    int(getattr(segment, "end_ms", 0)),
                    str(getattr(segment, "text", "")),
                )
            )
        for segment in second_segments or ():
            merged.append(
                TranscriptSegment(
                    int(getattr(segment, "start_ms", 0)) + offset_ms,
                    int(getattr(segment, "end_ms", 0)) + offset_ms,
                    str(getattr(segment, "text", "")),
                )
            )
        segments = tuple(merged)
    return Transcript(
        text=text,
        language=getattr(first, "language", None) or getattr(second, "language", None),
        segments=segments,
    )


def _transcript_slot(slot: AsrSlot, transcript: Any) -> AsrSlot:
    text = str(getattr(transcript, "text", "") or "")
    raw_segments = getattr(transcript, "segments", None)
    merged: list[AsrSegment] = []
    if raw_segments is None:
        if text:
            merged.append(AsrSegment(start_ms=slot.start_ms, end_ms=slot.end_ms, text=text))
    else:
        for segment in raw_segments:
            start = int(getattr(segment, "start_ms", 0)) + slot.start_ms
            end = int(getattr(segment, "end_ms", 0)) + slot.start_ms
            start = min(max(slot.start_ms, start), slot.end_ms)
            end = min(max(start, end), slot.end_ms)
            merged.append(AsrSegment(start_ms=start, end_ms=end, text=str(getattr(segment, "text", ""))))
    return _replace_slot(
        slot,
        status="done",
        provider=slot.provider,
        language=getattr(transcript, "language", None),
        text=text,
        segments=tuple(merged),
        error=None,
    )


def _asr_task_progress(progress: _AsrProgress) -> Any:
    def callback(task: asyncio.Task[Any]) -> None:
        try:
            slot = task.result()
            status = str(getattr(slot, "status", "done"))
        except BaseException:  # noqa: BLE001 - 取消/异常都按失败计入进度
            status = "failed"
        progress.advance(status)

    return callback


def _asr_state(slots: Sequence[AsrSlot], *, pending: bool) -> str:
    if pending:
        return "partial"
    if not slots:
        return "idle"
    statuses = {slot.status for slot in slots}
    if "partial" in statuses:
        return "partial"
    if "failed" in statuses:
        return "failed"
    return "done"


def _asr_text(metadata: SegmentMetadata) -> str:
    pieces: list[str] = []
    for slot in metadata.asr:
        if slot.text:
            pieces.append(
                f"[{slot.start_ms}-{slot.end_ms}ms] {slot.text}"
                if slot.status == "done"
                else f"[{slot.start_ms}-{slot.end_ms}ms {slot.status}] {slot.text}"
            )
        elif slot.status == "failed":
            pieces.append(f"[{slot.start_ms}-{slot.end_ms}ms ASR失败] {slot.error or ''}".strip())
        elif slot.status == "partial":
            pieces.append(f"[{slot.start_ms}-{slot.end_ms}ms ASR待补]")
    return " / ".join(piece for piece in pieces if piece)


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    import tempfile  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=_TMP_SUFFIX, dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def _atomic_text(path: Path, text: str) -> None:
    import tempfile  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=_TMP_SUFFIX, dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


__all__ = [
    "CAPABILITY",
    "CLEANUP_INTERVAL_S",
    "DOCS_PREFIX",
    "DOC_URI",
    "MOUNT_PREFIX",
    "STREAM_REALM_ID",
    "StreamDuplicateWatchError",
    "StreamNotFoundError",
    "StreamRealm",
    "StreamRealmError",
    "StreamUsageError",
]
