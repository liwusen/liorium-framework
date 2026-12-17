"""StreamRealm：watch 生命周期、同源去重、delivery gate、ASR 迟到、离线与 VFS。"""

from __future__ import annotations

import asyncio
import io
import json
import time
import wave
from dataclasses import replace
from typing import Any

import pytest
from liorium.core.types import Image, ev_done
from liorium.speech import Transcript, TranscriptSegment
from liorium.video import processor as processor_module
from liorium.video import realm as realm_module
from liorium.video.config import resolve_config
from liorium.video.models import (
    AudioEntry,
    FrameEntry,
    ImageEntry,
    ProcessingMeta,
    SegmentMetadata,
    Timeline,
    VideoEntry,
)
from liorium.video.realm import (
    StreamDuplicateWatchError,
    StreamNotFoundError,
    StreamRealm,
    StreamUsageError,
    _AsrProgress,
    _DeliveryGate,
    _PendingNotification,
)
from liorium.video.sources import parse_source
from liorium.video.store import StoredSegment
from video_helpers import (
    FakeHost,
    FakeLease,
    FakeStream,
    ffmpeg_available,
    make_short_video,
    realtime_segment_item,
    start_realm,
    wait_until,
)

requires_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


class _Ctx:
    config: dict[str, Any] = {}

    def log(self, message: Any, level: str = "INFO") -> None:
        return None




# ---------------------------------------------------------------------------
# watch 生命周期
# ---------------------------------------------------------------------------


async def test_watch_dedupe_multi_source_and_rebuild(tmp_path, monkeypatch) -> None:
    realm, ctx = await start_realm(tmp_path, monkeypatch=monkeypatch)
    try:
        first = await realm.watch("screen://0", "screen", {"analysis_fps": 2})
        watch_id = first["watch_id"]
        assert first["state"] == "running"

        with pytest.raises(StreamDuplicateWatchError) as caught:
            await realm.watch("screen://0", "generic", {"analysis_fps": 1})
        assert caught.value.watch_id == watch_id

        second = await realm.watch("camera://0", "generic")
        assert second["watch_id"] != watch_id
        active = await realm.list()
        assert {item["watch_id"] for item in active} == {watch_id, second["watch_id"]}

        # watch 拒绝有限文件；process 拒绝实时源。
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"x")
        with pytest.raises(StreamUsageError, match="process"):
            await realm.watch(str(media))
        with pytest.raises(StreamUsageError, match="watch"):
            await realm.process("screen://0")

        # 未知字段 / 超宿主上限整次拒绝。
        with pytest.raises(StreamUsageError, match="未知字段"):
            await realm.watch("screen://1", options={"nope": 1})
        with pytest.raises(StreamUsageError, match="宿主上限"):
            await realm.watch("screen://1", options={"analysis_fps": 20})

        # 改参只能重建。
        await realm.unwatch(watch_id)
        with pytest.raises(StreamNotFoundError):
            await realm.unwatch(watch_id)
        stopped = await realm.status(watch_id)
        assert stopped["state"] == "stopped"
        rebuilt = await realm.watch("screen://0", "generic", {"analysis_fps": 1})
        assert rebuilt["watch_id"] != watch_id
        assert rebuilt["config_fingerprint"] != first["config_fingerprint"]
    finally:
        await realm.stop(ctx)


async def test_watch_max_active_and_profiles(tmp_path, monkeypatch) -> None:
    realm, ctx = await start_realm(
        tmp_path, config={"max_active_watches": 1}, monkeypatch=monkeypatch
    )
    try:
        await realm.watch("screen://0")
        with pytest.raises(StreamUsageError, match="宿主上限"):
            await realm.watch("camera://0")
        profiles = await realm.profiles()
        assert set(profiles["profiles"]) == {"screen", "generic"}
        assert profiles["limits"]["max_active_watches"] == 1
    finally:
        await realm.stop(ctx)


async def test_unwatch_cancels_stream_and_releases_lease(tmp_path, monkeypatch) -> None:
    realm, ctx = await start_realm(tmp_path, monkeypatch=monkeypatch)
    try:
        info = await realm.watch("screen://0")
        watch_id = info["watch_id"]
        staging_media = realm._store.root / ".staging" / watch_id / "media"
        staging_media.mkdir(parents=True, exist_ok=True)
        (staging_media / "full_audio.wav").write_bytes(b"incomplete")
        watch = realm._watches[watch_id]
        stream = watch.stream
        lease = watch.lease
        await realm.unwatch(watch_id)
        assert stream.closed is True
        assert lease.released is True
        assert not (realm._store.root / ".staging" / watch_id).exists()
        assert not (realm._store.root / "watches" / watch_id / "media" / "audio.wav").exists()
        status = await realm.status(watch_id)
        assert status["media"]["full_audio_uri"] is None
        assert watch_id not in realm._watches
    finally:
        await realm.stop(ctx)


async def test_natural_end_releases_worker_and_slots(tmp_path, monkeypatch) -> None:
    """源自然结束：释放 lease / staging / 活动槽位，保留 status.json 与 segments。"""

    realm, ctx = await start_realm(tmp_path, monkeypatch=monkeypatch)
    released: list[FakeLease] = []

    async def fake_start(self: StreamRealm, watch: Any) -> None:
        lease = FakeLease(instance_id=f"watch:{watch.watch_id}")
        released.append(lease)
        watch.lease = lease
        watch.stream = FakeStream()
        watch.ready.set_result({"uri": watch.spec.normalized})

        async def consume() -> None:
            await asyncio.sleep(0)
            watch.status.segment_count = 1
            media = watch.staging_root / "media"
            media.mkdir(parents=True, exist_ok=True)
            (media / "full_audio.wav").write_bytes(b"full-audio")
            await self._settle_watch_end(watch)

        watch.consumer = ctx.spawn(consume())

    monkeypatch.setattr(StreamRealm, "_start_watch_processor", fake_start)
    try:
        info = await realm.watch("screen://0")
        watch_id = info["watch_id"]
        await asyncio.sleep(0.1)
        assert watch_id not in realm._watches
        assert watch_id not in realm._gates
        assert released and released[0].released is True
        assert not (realm._store.root / ".staging" / watch_id).exists()
        status = await realm.status(watch_id)
        assert status["state"] == "ended"
        assert status["segment_count"] == 1
        expected_uri = f"stream://watches/{watch_id}/media/audio.wav"
        assert status["media"]["full_audio_uri"] == expected_uri
        audio_path = realm._store.root / "watches" / watch_id / "media" / "audio.wav"
        assert audio_path.read_bytes() == b"full-audio"
        # Realm 叠加 status.json 后，Store 的 media 节点仍可在同一 owner 下读到。
        vfs = realm.mounts()["/stream"].vfs
        audio = await vfs.read(f"/watches/{watch_id}/media/audio.wav")
        assert audio.mime == "audio/wav" and audio.data == b"full-audio"
        children = {node.name for node in await vfs.list(f"/watches/{watch_id}")}
        assert {"status.json", "segments", "media"} <= children
        # 同源可以重新 watch（不占 max_active 槽位）。
        again = await realm.watch("screen://0")
        assert again["watch_id"] != watch_id
    finally:
        await realm.stop(ctx)


async def test_watch_status_via_vfs(tmp_path, monkeypatch) -> None:
    realm, ctx = await start_realm(tmp_path, monkeypatch=monkeypatch)
    try:
        info = await realm.watch("screen://0")
        vfs = realm.mounts()["/stream"].vfs
        payload = json.loads(await vfs.read_text(f"/watches/{info['watch_id']}/status.json"))
        assert payload["watch_id"] == info["watch_id"]
        assert payload["state"] == "running"
        children = {node.name for node in await vfs.list(f"/watches/{info['watch_id']}")}
        assert {"status.json", "segments"} <= children
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# delivery gate
# ---------------------------------------------------------------------------


def _notification(index: int, start: int = 0) -> _PendingNotification:
    return _PendingNotification(
        segment_id=f"seg-{index}",
        text=f"片段 {index}",
        images=(f"stream://watches/w1/segments/seg-{index}/contact_sheet.webp",),
        start_ms=start,
        end_ms=start + 1_000,
    )


class _Log:
    def warning(self, *args: Any, **kwargs: Any) -> None:
        return None


async def test_delivery_gate_bounds_overflow_mute_and_late_update() -> None:
    host = FakeHost()
    gate = _DeliveryGate(
        watch_id="w1", host=host, max_inflight=1, max_pending=2, log=_Log()
    )
    await gate.submit(_notification(1, 0))
    assert len(host.pushes) == 1
    text, payload = host.pushes[0]
    assert payload["id"] == "stream:w1:seg-1"
    assert payload["bucket"] == "major"
    assert payload["auto"] is True
    assert payload["images"]
    assert "stream://watches/w1/segments/seg-1" in payload["images"][0]

    await gate.submit(_notification(2, 1_000))
    await gate.submit(_notification(3, 2_000))
    assert gate.inflight == 1 and gate.waiting == 2

    # 待投递队列溢出：丢最旧的 seg-2，累计遗漏范围。
    await gate.submit(_notification(4, 3_000))
    assert gate.waiting == 2
    assert len(host.pushes) == 1

    # delivered 释放额度，下一条文本带遗漏范围。
    await gate.handle_event("stream:w1:seg-1", "delivered")
    assert gate.inflight == 1
    assert len(host.pushes) == 2
    pushed_text, pushed = host.pushes[1]
    assert pushed["id"] == "stream:w1:seg-3"
    assert "遗漏片段: 1000-2000ms" in pushed_text

    # muted 计入 omitted 并释放额度。
    await gate.handle_event("stream:w1:seg-3", "muted")
    assert gate.stats["muted"] == 1
    assert len(host.pushes) == 3
    assert host.pushes[2][1]["id"] == "stream:w1:seg-4"

    # 已投递后迟到 ASR：无图片 ENVIRONMENT 补偿。
    await gate.handle_event("stream:w1:seg-4", "delivered")
    await gate.late_update("seg-4", "迟到文本", ())
    environment = host.pushes_with_bucket("environment")
    assert environment
    assert "迟到文本" in environment[0][0]
    assert not environment[0][1].get("images")


async def test_delivery_gate_releases_context_on_turn_done() -> None:
    host = FakeHost()
    gate = _DeliveryGate(
        watch_id="w1", host=host, max_inflight=1, max_pending=2, log=_Log()
    )
    await gate.submit(_notification(1, 0))
    await gate.submit(_notification(2, 1_000))
    await gate.submit(_notification(3, 2_000))
    assert gate.inflight == 1 and gate.waiting == 2
    # 回合中 AUTO 通知被注入 context 后不会有 input.delivered；
    # 回合结束必须释放额度，否则整个 watch 会永久停发。
    await gate.handle_turn_done()
    assert gate.inflight == 1 and gate.waiting == 1
    assert host.pushes[-1][1]["id"] == "stream:w1:seg-2"


async def test_delivery_gate_without_host_drops_visibly() -> None:
    gate = _DeliveryGate(watch_id="w2", host=None, max_inflight=1, max_pending=1, log=_Log())
    await gate.submit(_notification(1))
    await gate.submit(_notification(2, 1_000))
    assert gate.stats["dropped"] == 2
    assert gate.stats["omitted"] == 2


async def test_delivery_gate_carries_media_and_late_update_preserves_refs() -> None:
    host = FakeHost()
    gate = _DeliveryGate(
        watch_id="w1", host=host, max_inflight=1, max_pending=2, log=_Log()
    )
    video_uri = "stream://watches/w1/segments/seg-1/clip.mp4"
    await gate.submit(
        _PendingNotification(
            segment_id="seg-1",
            text="视频段",
            images=("stream://watches/w1/segments/seg-1/contact_sheet.webp",),
            start_ms=0,
            end_ms=1_000,
            videos=(video_uri,),
        )
    )
    payload = host.pushes[0][1]
    assert payload["videos"] == (video_uri,)
    assert payload["audios"] == ()

    await gate.submit(
        _PendingNotification(
            segment_id="seg-2",
            text="待更新",
            images=("old-poster",),
            start_ms=1_000,
            end_ms=2_000,
            audios=("old-audio",),
        )
    )
    assert len(host.pushes) == 1
    await gate.late_update(
        "seg-2", "迟到的完整文本", ("poster",), ("clip",), ("audio",)
    )
    await gate.handle_event("stream:w1:seg-1", "delivered")

    text, last = host.pushes[-1]
    assert last["id"] == "stream:w1:seg-2"
    assert last["images"] == ("poster",)
    assert last["videos"] == ("clip",)
    assert last["audios"] == ("audio",)
    assert "迟到的完整文本" in text


def _segment_metadata(
    segment_id: str,
    *,
    media_kind: str = "image",
    video: VideoEntry | None = None,
    audio: AudioEntry | None = None,
    start_ms: int = 0,
    end_ms: int = 1_000,
) -> SegmentMetadata:
    return SegmentMetadata(
        segment_id=segment_id,
        operation_id="p1",
        owner_kind="result",
        source="file:///clip.mp4",
        profile="generic",
        timeline=Timeline(start_ms=start_ms, end_ms=end_ms),
        config={},
        processing=ProcessingMeta(
            mode="process",
            analysis_fps=1.0,
            actual_analysis_fps=1.0,
            chunks=1,
            analysis_frames=1,
        ),
        frames=(FrameEntry(timestamp_ms=start_ms, file="frames/000000.webp", width=8, height=8),),
        contact_sheet=ImageEntry(file="contact_sheet.webp", width=8, height=8),
        summary="summary.md",
        media_kind=media_kind,  # type: ignore[arg-type]
        video=video,
        audio=audio,
        created_at="2026-01-01T00:00:00",
        expires_at="2026-01-01T00:01:00",
        expires_at_ms=1_000_000,
    )


async def test_realtime_notification_carries_media_refs(tmp_path, monkeypatch) -> None:
    realm, ctx = await start_realm(tmp_path, monkeypatch=monkeypatch)
    try:
        info = await realm.watch("screen://0")
        watch = realm._watches[info["watch_id"]]
        base = f"stream://watches/{info['watch_id']}/segments"
        video_meta = _segment_metadata(
            "seg-video",
            media_kind="video",
            video=VideoEntry(file="clip.mp4"),
            audio=AudioEntry(file="audio.wav"),
        )
        video_notification = realm._realtime_notification(
            watch,
            StoredSegment(
                kind="watch",
                owner_id=info["watch_id"],
                segment_id="seg-video",
                directory=tmp_path,
                metadata=video_meta,
            ),
        )
        assert video_notification.videos == (f"{base}/seg-video/clip.mp4",)
        assert video_notification.audios == ()
        assert video_notification.images[0] == f"{base}/seg-video/contact_sheet.webp"
        assert f"视频: {base}/seg-video/clip.mp4" in video_notification.text

        image_meta = _segment_metadata(
            "seg-image",
            media_kind="image",
            video=None,
            audio=AudioEntry(file="audio.wav"),
        )
        image_notification = realm._realtime_notification(
            watch,
            StoredSegment(
                kind="watch",
                owner_id=info["watch_id"],
                segment_id="seg-image",
                directory=tmp_path,
                metadata=image_meta,
            ),
        )
        assert image_notification.videos == ()
        assert image_notification.audios == (f"{base}/seg-image/audio.wav",)
        assert f"音频: {base}/seg-image/audio.wav" in image_notification.text

        bare_notification = realm._realtime_notification(
            watch,
            StoredSegment(
                kind="watch",
                owner_id=info["watch_id"],
                segment_id="seg-bare",
                directory=tmp_path,
                metadata=replace(image_meta, segment_id="seg-bare", audio=None),
            ),
        )
        assert bare_notification.videos == ()
        assert bare_notification.audios == ()
    finally:
        await realm.stop(ctx)


def test_manifest_carries_media_kind_and_media_uris(tmp_path) -> None:
    realm = StreamRealm()
    config = resolve_config("generic", {})
    spec = parse_source("screen://0")
    with_media = _segment_metadata(
        "seg-media",
        media_kind="video",
        video=VideoEntry(file="clip.mp4"),
        audio=AudioEntry(file="audio.wav"),
    )
    without_media = _segment_metadata("seg-bare", media_kind="image")
    manifest = realm._build_manifest(
        "p1",
        spec,
        config,
        [
            StoredSegment(
                kind="result",
                owner_id="p1",
                segment_id="seg-media",
                directory=tmp_path,
                metadata=with_media,
            ),
            StoredSegment(
                kind="result",
                owner_id="p1",
                segment_id="seg-bare",
                directory=tmp_path,
                metadata=without_media,
            ),
        ],
        full_audio_uri="stream://results/p1/media/audio.wav",
    )

    media, bare = manifest.segments
    assert media.media_kind == "video"
    assert media.video_uri == "stream://results/p1/segments/seg-media/clip.mp4"
    assert media.audio_uri == "stream://results/p1/segments/seg-media/audio.wav"
    assert bare.media_kind == "image"
    assert bare.video_uri is None
    assert bare.audio_uri is None
    assert manifest.full_audio_uri == "stream://results/p1/media/audio.wav"


# ---------------------------------------------------------------------------
# ASR
# ---------------------------------------------------------------------------


async def _slow_transcribe(delay: float = 0.3):
    async def run(audio, *, filename, mime, config=None, provider=None):
        await asyncio.sleep(delay)
        return Transcript(
            text="你好世界",
            language="zh",
            segments=(TranscriptSegment(0, 120, "你好"), TranscriptSegment(120, 280, "世界")),
        )

    return run


async def test_realtime_asr_partial_then_late_compensation(tmp_path, monkeypatch) -> None:
    host = FakeHost()
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    monkeypatch.setattr(realm_module, "transcribe", await _slow_transcribe(0.3))
    try:
        info = await realm.watch(
            "screen://0",
            "screen",
            {"asr": {"enabled": True, "grace_ms": 50}, "analysis_fps": 2, "frames": {"budget": 3}},
        )
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        await realm._finish_realtime_segment(watch, item)

        stored = realm._store.get_segment("watch", info["watch_id"], item["segment_id"])
        assert stored is not None
        assert stored.metadata.asr
        assert all(slot.status == "partial" for slot in stored.metadata.asr)
        published_version = stored.metadata.version

        major = host.pushes_with_bucket("major")
        assert len(major) == 1
        assert major[0][1]["id"] == f"stream:{info['watch_id']}:{item['segment_id']}"
        assert major[0][1]["images"]
        assert major[0][1]["videos"] == ()
        assert major[0][1]["audios"]
        assert major[0][1]["audios"][0].endswith("/audio.wav")
        # 模拟 Agent 已消费：迟到 ASR 必须走无图片 ENVIRONMENT 补偿。
        await watch.gate.handle_event(
            f"stream:{info['watch_id']}:{item['segment_id']}", "delivered"
        )

        deadline = time.monotonic() + 5.0
        updated = stored
        while time.monotonic() < deadline:
            updated = realm._store.get_segment(
                "watch", info["watch_id"], item["segment_id"]
            ) or updated
            if any(slot.status == "done" for slot in updated.metadata.asr):
                break
            await asyncio.sleep(0.05)
        assert any(slot.status == "done" for slot in updated.metadata.asr)
        assert updated.metadata.version > published_version
        assert any(slot.text == "你好世界" for slot in updated.metadata.asr)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not host.pushes_with_bucket("environment"):
            await asyncio.sleep(0.05)
        environment = host.pushes_with_bucket("environment")
        assert environment
        assert "ASR" in environment[0][0]
        assert not environment[0][1].get("images")
    finally:
        await realm.stop(ctx)


async def test_late_asr_update_preserves_media_refs(tmp_path, monkeypatch) -> None:
    host = FakeHost()
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    monkeypatch.setattr(realm_module, "transcribe", await _slow_transcribe(0.2))
    try:
        info = await realm.watch(
            "screen://0",
            "screen",
            {"asr": {"enabled": True, "grace_ms": 0}, "analysis_fps": 2},
        )
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        await realm._finish_realtime_segment(watch, item)
        first_text, first = host.pushes_with_bucket("major")[0]
        assert first["images"] and first["audios"]

        await wait_until(
            lambda: len(host.pushes_with_bucket("major")) >= 2
            and "你好世界" in host.pushes_with_bucket("major")[-1][0],
            timeout=5,
        )
        text, latest = host.pushes_with_bucket("major")[-1]
        assert "你好世界" in text and text != first_text
        assert latest["id"] == first["id"]
        assert latest["images"] == first["images"]
        assert latest["videos"] == first["videos"]
        assert latest["audios"] == first["audios"]
    finally:
        await realm.stop(ctx)


async def test_asr_after_unwatch_is_discarded(tmp_path, monkeypatch) -> None:
    host = FakeHost()
    release = asyncio.Event()

    async def hanging_transcribe(audio, *, filename, mime, config=None, provider=None):
        await release.wait()
        return Transcript(text="迟到", segments=())

    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    monkeypatch.setattr(realm_module, "transcribe", hanging_transcribe)
    try:
        info = await realm.watch(
            "screen://0",
            "screen",
            {"asr": {"enabled": True, "grace_ms": 0}, "analysis_fps": 2},
        )
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        await realm._finish_realtime_segment(watch, item)
        await realm.unwatch(info["watch_id"])
        release.set()
        await asyncio.sleep(0.1)

        stored = realm._store.get_segment("watch", info["watch_id"], item["segment_id"])
        assert stored is not None
        assert all(slot.status == "partial" for slot in stored.metadata.asr)
        assert host.pushes_with_bucket("environment") == []
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# 离线 process + VFS
# ---------------------------------------------------------------------------


@requires_ffmpeg
async def test_offline_process_zero_push_manifest_and_vfs(tmp_path, monkeypatch) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.5)
    host = FakeHost()

    async def fake_transcribe(audio, *, filename, mime, config=None, provider=None):
        return Transcript(
            text="离线文本",
            language="zh",
            segments=(TranscriptSegment(0, 100, "离线"), TranscriptSegment(100, 300, "文本")),
        )

    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    monkeypatch.setattr(realm_module, "transcribe", fake_transcribe)

    async def fake_run_offline(process_id, config, payload):
        return await asyncio.to_thread(
            processor_module.VideoProcessor().invoke, _Ctx(), dict(payload)
        )

    monkeypatch.setattr(realm, "_run_offline", fake_run_offline)
    try:
        result = await realm.process(
            str(media),
            "generic",
            {"asr": {"enabled": True}, "analysis_fps": 2, "ocr": {"enabled": False}},
        )
        assert host.pushes == []
        assert result["manifest_uri"].startswith("stream://results/")
        process_id = result["process_id"]
        assert not (realm._store.root / ".staging" / process_id).exists()

        vfs = realm.mounts()["/stream"].vfs
        manifest = json.loads(await vfs.read_text(f"/results/{process_id}/manifest.json"))
        assert manifest["segments"]
        expected_audio_uri = f"stream://results/{process_id}/media/audio.wav"
        assert manifest["full_audio_uri"] == expected_audio_uri
        root_children = {node.name for node in await vfs.list(f"/results/{process_id}")}
        assert {"manifest.json", "summary.md", "segments", "media"} <= root_children
        full_audio = await vfs.read(f"/results/{process_id}/media/audio.wav")
        assert full_audio.mime == "audio/wav" and full_audio.data
        for ref in manifest["segments"]:
            base = ref["metadata_uri"].removesuffix("/metadata.json")
            ref_metadata = json.loads(await vfs.read_text(ref["metadata_uri"].replace("stream://", "/")))
            assert ref["media_kind"] == ref_metadata["media_kind"]
            video = ref_metadata.get("video")
            assert ref["video_uri"] == (
                f"{base}/{video['file']}" if video else None
            )
            audio = ref_metadata.get("audio")
            assert ref["audio_uri"] == (
                f"{base}/{audio['file']}" if audio else None
            )
        summary_uri = manifest["summary_uri"]
        root_summary = await vfs.read_text(summary_uri.replace("stream://", "/"))
        assert "视频处理摘要" in root_summary
        assert "按 60 秒聚合" in root_summary
        assert "第1章" in root_summary
        assert "离线文本" in root_summary
        segment = manifest["segments"][0]
        metadata = json.loads(await vfs.read_text(segment["metadata_uri"].replace("stream://", "/")))
        assert metadata["asr"]
        assert any(slot["status"] == "done" and slot["text"] == "离线文本" for slot in metadata["asr"])

        contact = await vfs.read(segment["contact_sheet_uri"].replace("stream://", "/"))
        assert isinstance(contact, Image)
        summary = await vfs.read_text(segment["summary_uri"].replace("stream://", "/"))
        assert summary.strip()

        # TTL 后同一 URI 安全降级（VFS 节点消失，不是异常 / 旧 bytes）。
        expires = metadata["expires_at_ms"]
        realm._store.cleanup(now_ms=expires + 1)
        assert await vfs.stat(segment["contact_sheet_uri"].replace("stream://", "/")) is None
        assert await vfs.stat(segment["metadata_uri"].replace("stream://", "/")) is None
    finally:
        await realm.stop(ctx)


async def test_asr_failure_degrades_without_stopping_watch(tmp_path, monkeypatch) -> None:
    host = FakeHost()

    async def failing_transcribe(audio, *, filename, mime, config=None, provider=None):
        raise RuntimeError("provider 不可用")

    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    monkeypatch.setattr(realm_module, "transcribe", failing_transcribe)
    try:
        info = await realm.watch(
            "screen://0",
            "screen",
            {"asr": {"enabled": True, "grace_ms": 500}, "analysis_fps": 2},
        )
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        await realm._finish_realtime_segment(watch, item)
        stored = realm._store.get_segment("watch", info["watch_id"], item["segment_id"])
        assert stored is not None
        assert stored.metadata.asr
        assert all(slot.status == "failed" for slot in stored.metadata.asr)
        assert all("provider 不可用" in (slot.error or "") for slot in stored.metadata.asr)
        assert watch.status.state == "running"
        major = host.pushes_with_bucket("major")
        assert major and "ASR" in major[0][0]
    finally:
        await realm.stop(ctx)


class _EventHost(FakeHost):
    def __init__(self) -> None:
        super().__init__()
        self._queue: asyncio.Queue[Any] | None = None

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

    def send_turn_done(self, turn_id: str = "t1") -> None:
        assert self._queue is not None
        self._queue.put_nowait(ev_done(turn_id))


async def test_realm_event_loop_releases_gate(tmp_path, monkeypatch) -> None:
    host = _EventHost()
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    try:
        await asyncio.sleep(0)  # 让订阅任务开始登记
        info = await realm.watch("screen://0", "screen", {"analysis_fps": 2})
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        # ASR 关闭时直接发布并 push 一条 major 通知。
        await realm._finish_realtime_segment(watch, item)
        gate = watch.gate
        assert gate is not None and gate.inflight == 1
        input_id = f"stream:{info['watch_id']}:{item['segment_id']}"
        host.send_input(input_id, "delivered")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and gate.inflight != 0:
            await asyncio.sleep(0.02)
        assert gate.inflight == 0
        assert gate.stats["muted"] == 0
    finally:
        await realm.stop(ctx)


async def test_realm_event_loop_releases_gate_on_turn_done(tmp_path, monkeypatch) -> None:
    host = _EventHost()
    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    try:
        await asyncio.sleep(0)
        info = await realm.watch("screen://0", "screen", {"analysis_fps": 2})
        watch = realm._watches[info["watch_id"]]
        item = realtime_segment_item(monkeypatch, watch)
        await realm._finish_realtime_segment(watch, item)
        gate = watch.gate
        assert gate is not None and gate.inflight == 1
        host.send_turn_done("t1")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and gate.inflight != 0:
            await asyncio.sleep(0.02)
        assert gate.inflight == 0
    finally:
        await realm.stop(ctx)


@requires_ffmpeg
async def test_offline_asr_failure_is_explicit(tmp_path, monkeypatch) -> None:
    media = make_short_video(tmp_path / "clip.mp4", duration_s=1.0)
    host = FakeHost()

    async def failing_transcribe(audio, *, filename, mime, config=None, provider=None):
        raise RuntimeError("离线 provider 失败")

    realm, ctx = await start_realm(tmp_path, host=host, monkeypatch=monkeypatch)
    monkeypatch.setattr(realm_module, "transcribe", failing_transcribe)

    async def fake_run_offline(process_id, config, payload):
        return await asyncio.to_thread(
            processor_module.VideoProcessor().invoke, _Ctx(), dict(payload)
        )

    monkeypatch.setattr(realm, "_run_offline", fake_run_offline)
    try:
        result = await realm.process(str(media), "generic", {"asr": {"enabled": True}})
        assert host.pushes == []
        manifest = result["manifest"]
        metadata_uri = manifest["segments"][0]["metadata_uri"]
        vfs = realm.mounts()["/stream"].vfs
        metadata = json.loads(await vfs.read_text(metadata_uri.replace("stream://", "/")))
        assert metadata["asr"]
        assert all(slot["status"] == "failed" for slot in metadata["asr"])
        assert all("离线 provider 失败" in (slot["error"] or "") for slot in metadata["asr"])
    finally:
        await realm.stop(ctx)


async def test_cleanup_keeps_active_process_staging(tmp_path, monkeypatch) -> None:
    realm, ctx = await start_realm(tmp_path, monkeypatch=monkeypatch)
    try:
        staging = realm._store.root / ".staging" / "p-active"
        staging.mkdir(parents=True)
        (staging / "seg-1").mkdir()
        stale = realm._store.root / ".staging" / "p-stale"
        stale.mkdir(parents=True)
        realm._active_processes.add("p-active")
        await realm.cleanup_once()
        assert staging.is_dir()
        assert not stale.exists()
    finally:
        await realm.stop(ctx)


async def test_transcribe_timeout_splits_wav(monkeypatch) -> None:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(b"\x00\x00" * 16_000 * 4)
    payload = buffer.getvalue()
    calls: list[int] = []

    async def fake_transcribe(audio, *, filename, mime, provider, config=None):
        calls.append(len(audio))
        if len(calls) == 1:
            raise TimeoutError("asr timeout")
        part = "第一段" if len(calls) == 2 else "第二段"
        return Transcript(
            text=part,
            language="zh",
            segments=(TranscriptSegment(0, 500, part),),
        )

    monkeypatch.setattr(realm_module, "transcribe", fake_transcribe)
    realm = StreamRealm.__new__(StreamRealm)
    config = resolve_config("generic", {"asr": {"enabled": True}})
    transcript = await realm._transcribe_with_split(
        config, payload, filename="timeout.wav", provider="deepseek"
    )
    assert transcript.text == "第一段 第二段"
    assert len(calls) == 3
    assert transcript.segments is not None and len(transcript.segments) == 2


def test_asr_progress_logs_incremental_and_final_counts() -> None:
    class Logger:
        def __init__(self) -> None:
            self.lines: list[str] = []

        def info(self, message: str, *args: Any) -> None:
            self.lines.append(message % args)

    logger = Logger()
    ticks = iter(range(100))
    progress = _AsrProgress(
        logger,
        label="process p-test/seg-1",
        total=4,
        concurrency=40,
        clock=lambda: next(ticks) * 0.1,
    )
    progress.start()
    progress.advance("done")
    progress.advance("done")
    progress.advance("failed")
    progress.advance("done")
    progress.finish()

    assert "并发 40" in logger.lines[0]
    assert any("2/4" in line for line in logger.lines)
    assert any("失败 1" in line for line in logger.lines)
    assert any("ASR 完成: 4/4" in line for line in logger.lines)


def test_realm_deepseek_concurrency_is_40() -> None:
    realm = StreamRealm()
    realm._default_asr_provider = "deepseek"
    config = resolve_config("generic", {"asr": {"enabled": True}})
    assert realm._asr_concurrency(config) == 40

    explicit = resolve_config(
        "generic", {"asr": {"enabled": True, "concurrency": 12}}
    )
    assert realm._asr_concurrency(explicit) == 12
