"""videoBench：真实 ``VIDEO`` worker 的端到端基准（默认跳过）。

只在本机素材可用时运行::

    LIORIUM_VIDEO_BENCH=1 \
    LIORIUM_VIDEO_BENCH_ROOT=D:/path/to/videoBench \
    pytest packages/liorium-video/tests/test_video_bench.py -q -s

素材根在仓库之外，测试绝不复制视频进仓库，也不写死任何本机路径。三类素材
（ppt / boy / limbus）按 ``image`` 与 ``mixed`` 两种输出模式，分别走真实
``process`` 与不支持 Range 的限速 HTTP ``watch``。fps 分别为 5 / 3 / 7。

limbus 的 0–8 秒包含六个完整文字状态：写入 Segment 的 OCR 时间轴并逐条断言，
默认不再为纯字幕变化复制图片；缺失 ``chi_sim`` 时显式失败，绝不静默通过。
s200 只做 ``image`` 模式的字幕不变性检查（加/不加字幕带遮挡必须切出相同片段），
不执行任何问答。

隐私与离线约束（最高优先级）：

- ``boy.mp4`` 及其抽帧 / 音频是隐私内容：禁止上传、禁止发送到任何真实
  Provider / Files API / 在线问答服务。ppt / limbus / s200 是游戏画面或网络
  视频，但本基准仍全部在本地执行；所有视频、抽帧、音频和派生片段只写 pytest
  临时目录（``tmp_path``），禁止写入素材根。
- 所有 ``asr.enabled`` 均为 ``False``；limbus 的 OCR 只使用本机 tesseract。
- HTTP 伪 Stream 只绑定 ``127.0.0.1``，不访问任何外部地址。
"""

from __future__ import annotations

import contextlib
import difflib
import functools
import io
import json
import os
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pytest
from liorium.core.types import Binary, Image
from liorium.video.models import SegmentMetadata
from test_p4_acceptance import real_manager, serve_media  # noqa: F401 - fixture / 道具
from video_helpers import (
    FakeHost,
    ensure_worker_paths,
    ffmpeg_available,
    start_realm,
    wait_until,
)

requires_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg/ffprobe not installed")

BENCH_FLAG = "LIORIUM_VIDEO_BENCH"
BENCH_ROOT_ENV = "LIORIUM_VIDEO_BENCH_ROOT"


def _bench_root() -> Path | None:
    if os.environ.get(BENCH_FLAG) != "1":
        return None
    raw = os.environ.get(BENCH_ROOT_ENV, "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser()
    return root.resolve() if root.is_dir() else None


BENCH_ROOT = _bench_root()

pytestmark = [
    pytest.mark.skipif(
        BENCH_ROOT is None,
        reason=(
            f"显式设置 {BENCH_FLAG}=1 且 {BENCH_ROOT_ENV} 指向 videoBench 素材根后才运行"
        ),
    ),
    requires_ffmpeg,
]

#: 三类素材的分析 fps（素材本身是 30/60/30 fps，这里测的是受控降采样）。
MATERIAL_FPS: dict[str, float] = {"ppt": 5.0, "boy": 3.0, "limbus": 7.0, "s200": 2.0}
MATERIALS: tuple[str, ...] = ("ppt", "boy", "limbus")
MODES: tuple[str, ...] = ("image", "mixed")
OPERATIONS: tuple[str, ...] = ("process", "watch")
PROFILE = {"ppt": "screen", "boy": "generic", "limbus": "screen", "s200": "screen"}

#: limbus 开头的六个完整文字状态；时间不预设，只要求每句在一条 OCR 状态内完整出现。
LIMBUS_STATE_WINDOW_MS = 9_000
LIMBUS_STATES_JSON = Path(__file__).parent / "bench_expectations" / "limbus.json"

#: s200 只截取前 30 秒做字幕不变性检查，避免把 7 分半素材整段过一遍。
S200_OFFSET_S = 9.0
S200_DURATION_S = 30.0
S200_MASK_BOTTOM = 0.22

BENCH_POLICY: dict[str, Any] = {
    "allowed_schemes": ["file", "camera", "screen", "http"],
    "start_timeout_s": 60.0,
    "cancel_timeout_s": 15.0,
    "max_frame_budget": 16,
}


# ---------------------------------------------------------------------------
# 素材 / ffmpeg / WAV 断言
# ---------------------------------------------------------------------------


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:  # pragma: no cover - requires_ffmpeg 已拦截
        raise AssertionError("ffmpeg 不在 PATH")
    return exe


def _ffprobe() -> str:
    exe = shutil.which("ffprobe")
    if not exe:  # pragma: no cover - requires_ffmpeg 已拦截
        raise AssertionError("ffprobe 不在 PATH")
    return exe


@dataclass(frozen=True, slots=True)
class BenchMaterial:
    name: str
    video: Path
    duration_ms: int
    has_audio: bool


def _video_path(root: Path, name: str) -> Path:
    """素材约定为 ``<root>/<name>/<name>.mp4``；不硬编码任何绝对路径。"""

    direct = root / name / f"{name}.mp4"
    if direct.is_file():
        return direct
    flat = root / f"{name}.mp4"
    if flat.is_file():
        return flat
    folder = root / name
    if folder.is_dir():
        matches = sorted(folder.glob("*.mp4"))
        if matches:
            return matches[0]
    raise FileNotFoundError(f"{root} 下找不到 {name} 素材（期望 {name}/{name}.mp4）")


@functools.lru_cache(maxsize=32)
def _probe_duration(path: str) -> tuple[int, bool]:
    proc = subprocess.run(
        [
            _ffprobe(),
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"ffprobe 读取失败: {path}: {proc.stderr.strip()}")
    payload = json.loads(proc.stdout or "{}")
    duration_s = float((payload.get("format") or {}).get("duration") or 0.0)
    if duration_s <= 0:
        raise AssertionError(f"ffprobe 未返回有效 duration: {path}")
    streams = payload.get("streams") or []
    return int(round(duration_s * 1000)), any(
        str(item.get("codec_type")) == "audio" for item in streams
    )


def _material(root: Path, name: str) -> BenchMaterial:
    video = _video_path(root, name)
    duration_ms, has_audio = _probe_duration(str(video))
    return BenchMaterial(name=name, video=video, duration_ms=duration_ms, has_audio=has_audio)


async def _read_bytes(vfs: Any, uri: str) -> bytes:
    assert uri.startswith("stream://"), uri
    content = await vfs.read(uri.replace("stream://", "/", 1))
    assert isinstance(content, (Image, Binary)), (uri, type(content))
    return content.data


async def _read_image(vfs: Any, uri: str) -> Image:
    content = await vfs.read(uri.replace("stream://", "/", 1))
    assert isinstance(content, Image), (uri, type(content))
    assert content.data and content.mime.startswith("image/"), (uri, content.mime)
    return content


def _wav_info(payload: bytes) -> tuple[int, int, int]:
    """返回 (duration_ms, sample_rate, channels)，只用标准库 wave。"""

    with wave.open(io.BytesIO(payload), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
        channels = handle.getnchannels()
    assert rate > 0
    return int(round(frames * 1000 / rate)), rate, channels


def _subprocess_media_duration(path: Path) -> int:
    duration_ms, _has_audio = _probe_duration(str(path))
    return duration_ms


def _assert_mp4_decodes(payload: bytes, destination: Path) -> int:
    """写临时 mp4 并真正解码一遍；返回容器时长（ms）。"""

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    proc = subprocess.run(
        [_ffmpeg(), "-v", "error", "-i", str(destination), "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"MP4 解码失败 {destination}: {proc.stderr.strip()}"
    return _subprocess_media_duration(destination)


# ---------------------------------------------------------------------------
# 配置 / Realm 启动
# ---------------------------------------------------------------------------


def _options(material: str, mode: str, *, fps: float | None = None) -> dict[str, Any]:
    """只给题目要求的 fps/mode，其余算法阈值用实现默认。

    OCR 在矩阵里统一关闭；专门的 limbus 文字状态用例再显式打开本机 OCR。
    """

    return {
        "analysis_fps": MATERIAL_FPS[material] if fps is None else fps,
        "output": {"mode": mode},
        "asr": {"enabled": False},
        "ocr": {"enabled": False},
        "flow": {"enabled": False},
        "collage": {"enabled": True},
    }


async def _start_bench_realm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, FakeHost]:
    ensure_worker_paths(monkeypatch)
    host = FakeHost()
    realm, ctx = await start_realm(
        tmp_path, config=BENCH_POLICY, host=host, monkeypatch=None
    )
    return realm, ctx, host


@contextlib.contextmanager
def _throttled_http(root: Path, video: Path):
    """限速、且不支持 Range 的静态 HTTP“实时流”。

    ``serve_media`` 的 handler 对任何请求都从文件头顺序写，不识别 Range；这里
    按文件大小给一个非零速率，保证它确实是被限速的持续流而不是一次性读盘。
    """

    size = max(1, video.stat().st_size)
    throttle_bps = max(512_000.0, size / 15.0)
    with serve_media(root, throttle_bps=throttle_bps) as base:
        # 隐私素材只允许在本机环回口暴露，绝不监听外网地址。
        assert base.startswith("http://127.0.0.1:"), base
        yield base


# ---------------------------------------------------------------------------
# 通用断言
# ---------------------------------------------------------------------------


def _segments_from_store(
    realm: Any, kind: str, owner_id: str
) -> list[Any]:
    stored = [
        realm._store.get_segment(kind, owner_id, segment_id)
        for segment_id in realm._store.list_segment_ids(kind, owner_id)
    ]
    assert stored and all(item is not None for item in stored), (kind, owner_id)
    return sorted(stored, key=lambda item: item.metadata.timeline.start_ms)  # type: ignore[union-attr]


def _ref_map(manifest: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {
        str(ref["segment_id"]): ref for ref in manifest.get("segments") or ()
    }


def _assert_contiguous(
    metadata: Sequence[SegmentMetadata], *, duration_ms: int
) -> None:
    assert metadata, "至少产出一个 segment"
    ordered = sorted(metadata, key=lambda item: item.timeline.start_ms)
    assert ordered[0].timeline.start_ms == 0, ordered[0].timeline.to_dict()
    for previous, current in zip(ordered, ordered[1:], strict=False):
        assert abs(previous.timeline.end_ms - current.timeline.start_ms) <= 20, (
            previous.timeline.to_dict(),
            current.timeline.to_dict(),
        )
    for item in ordered:
        assert 0 <= item.timeline.start_ms < item.timeline.end_ms, item.timeline.to_dict()
    assert abs(ordered[-1].timeline.end_ms - duration_ms) <= 1_500, (
        ordered[-1].timeline.to_dict(),
        duration_ms,
    )
    total = sum(item.timeline.duration_ms for item in ordered)
    assert abs(total - duration_ms) <= 1_500, (total, duration_ms)


def _center_segments(
    metadata: Sequence[SegmentMetadata], start_ms: int, end_ms: int
) -> list[SegmentMetadata]:
    """用片段中心落点判断归属，避开 settle 造成的边界抖动。"""

    selected: list[SegmentMetadata] = []
    for item in metadata:
        center = (item.timeline.start_ms + item.timeline.end_ms) / 2
        if start_ms <= center < end_ms:
            selected.append(item)
    return selected


def _overlap_ms(item: SegmentMetadata, start_ms: int, end_ms: int) -> int:
    return max(
        0,
        min(item.timeline.end_ms, end_ms) - max(item.timeline.start_ms, start_ms),
    )


def _overlapping_segments(
    metadata: Sequence[SegmentMetadata],
    start_ms: int,
    end_ms: int,
    *,
    min_overlap_ms: float,
) -> list[SegmentMetadata]:
    """按与窗口的真实交叠时长统计；不再先看中心点再回退。"""

    return [
        item
        for item in metadata
        if _overlap_ms(item, start_ms, end_ms) >= min_overlap_ms
    ]


def _coverage_segments(
    metadata: Sequence[SegmentMetadata],
    start_ms: int,
    end_ms: int,
    *,
    min_coverage: float = 0.5,
) -> list[SegmentMetadata]:
    """按窗口覆盖率选主导段；用于首尾文字窗，避开 settle 边界。"""

    width = max(1, end_ms - start_ms)
    return [
        item
        for item in metadata
        if _overlap_ms(item, start_ms, end_ms) / width >= min_coverage
    ]


def _activity_overlap_ms(fps: float, start_ms: int, end_ms: int) -> float:
    """活动窗归属阈值：至少一个分析间隔，且不超过 1s / 窗长四分之一。"""

    interval_ms = 1000.0 / max(float(fps), 0.001)
    return max(interval_ms, min(1_000.0, (end_ms - start_ms) / 4.0))


def _assert_single_frames(metadata: Sequence[SegmentMetadata]) -> None:
    for item in metadata:
        assert len(item.frames) == 1, (
            item.segment_id,
            item.timeline.to_dict(),
            [frame.file for frame in item.frames],
        )
        assert item.contact_sheet is None, item.segment_id


def _assert_multi_frames(metadata: Sequence[SegmentMetadata]) -> None:
    for item in metadata:
        assert len(item.frames) > 1, (item.segment_id, item.timeline.to_dict())
        assert item.contact_sheet is not None, item.segment_id


def _group_boy_kinds(
    metadata: Sequence[SegmentMetadata], mode: str
) -> list[tuple[str, list[SegmentMetadata]]]:
    """把 boy 的时间轴折叠成连续状态组：image=D/S，mixed=V/S。"""

    def classify(item: SegmentMetadata) -> str:
        if mode == "mixed":
            if item.media_kind == "video":
                return "V"
            if (
                item.media_kind == "image"
                and len(item.frames) == 1
                and item.contact_sheet is None
            ):
                return "S"
            return "?"
        if item.media_kind != "image":
            return "?"
        if len(item.frames) > 1 and item.contact_sheet is not None:
            return "D"
        if len(item.frames) == 1 and item.contact_sheet is None:
            return "S"
        return "?"

    groups: list[tuple[str, list[SegmentMetadata]]] = []
    for item in metadata:
        kind = classify(item)
        if groups and groups[-1][0] == kind:
            groups[-1][1].append(item)
        else:
            groups.append((kind, [item]))
    return groups


def _assert_scene_contract(
    material: str,
    mode: str,
    metadata: Sequence[SegmentMetadata],
    *,
    fps: float,
) -> None:
    """素材级场景断言：边界段允许跨越窗口，只对核心片段计数量。"""

    if material == "ppt":
        assert len(metadata) <= 6, [item.timeline.to_dict() for item in metadata]
        _assert_single_frames(metadata)
        return

    if material == "boy":
        groups = _group_boy_kinds(metadata, mode)
        sequence = [kind for kind, _items in groups]
        expected = (
            ["D", "S", "D", "S", "D", "S"]
            if mode == "image"
            else ["V", "S", "V", "S", "V", "S"]
        )
        assert sequence == expected, (
            sequence,
            [
                (kind, [item.timeline.to_dict() for item in items])
                for kind, items in groups
            ],
        )
        for kind, items in groups:
            if kind in {"D", "V"}:
                if kind == "D":
                    assert len(items) >= 2, [item.timeline.to_dict() for item in items]
                    _assert_multi_frames(items)
                else:
                    assert items, kind
                    assert all(item.video is not None for item in items), [
                        item.segment_id for item in items
                    ]
            else:
                assert len(items) == 1, [item.timeline.to_dict() for item in items]
                _assert_single_frames(items)
        return

    if material == "limbus":
        if mode == "image":
            middle = _overlapping_segments(
                metadata,
                10_000,
                55_000,
                min_overlap_ms=_activity_overlap_ms(fps, 10_000, 55_000),
            )
            multi = [
                item
                for item in middle
                if item.media_kind == "image"
                and len(item.frames) > 1
                and item.contact_sheet is not None
            ]
            assert len(multi) > 5, [m.timeline.to_dict() for m in middle]
            _assert_multi_frames(multi)
        else:
            middle = _center_segments(metadata, 10_000, 55_000)
            assert middle, "limbus mixed 在 10–55s 没有任何片段"
            for item in middle:
                assert item.media_kind == "video", (
                    item.segment_id,
                    item.timeline.to_dict(),
                    item.media_kind,
                )
            for start, end in ((0, 9_000), (58_000, 61_000)):
                selected = _coverage_segments(metadata, start, end, min_coverage=0.5)
                assert selected, (start, end)
                for item in selected:
                    assert item.media_kind == "image", (
                        start,
                        end,
                        item.segment_id,
                        item.media_kind,
                    )
                _assert_single_frames(selected)
        return


async def _assert_media(
    *,
    realm: Any,
    kind: str,
    owner_id: str,
    stored: Sequence[Any],
    refs: Mapping[str, Mapping[str, Any]] | None,
    material: BenchMaterial,
    fps: float,
    expected_media_kind: str | None,
    tmp_path: Path,
) -> list[SegmentMetadata]:
    vfs = realm.mounts()["/stream"].vfs
    metadata = [item.metadata for item in stored]
    _assert_contiguous(metadata, duration_ms=material.duration_ms)

    audio_total_ms = 0
    for item in metadata:
        timeline = item.timeline
        assert item.processing.analysis_fps == pytest.approx(fps), item.processing.to_dict()
        if expected_media_kind is not None:
            assert item.media_kind == expected_media_kind, (
                item.segment_id,
                item.media_kind,
                expected_media_kind,
            )
        assert item.media_kind in {"image", "video"}
        base_uri = (
            f"stream://watches/{owner_id}/segments/{item.segment_id}"
            if kind == "watch"
            else f"stream://results/{owner_id}/segments/{item.segment_id}"
        )

        assert item.frames, f"{item.segment_id} 没有代表帧"
        for frame in item.frames:
            assert timeline.start_ms <= frame.timestamp_ms <= timeline.end_ms + 500, frame.to_dict()
            await _read_image(vfs, f"{base_uri}/{frame.file}")
            if frame.full_resolution:
                await _read_image(vfs, f"{base_uri}/{frame.full_resolution}")

        if len(item.frames) > 1:
            assert item.contact_sheet is not None, f"{item.segment_id} 多帧却没有拼图"
            await _read_image(vfs, f"{base_uri}/{item.contact_sheet.file}")
        else:
            assert item.contact_sheet is None, f"{item.segment_id} 单帧不应再出拼图"

        assert item.audio is not None, f"{item.segment_id} 缺少独立音轨"
        assert item.audio.format == "wav" and item.audio.sample_rate == 16_000
        assert item.audio.channels == 1
        assert abs(item.audio.duration_ms - timeline.duration_ms) <= 600, (
            item.segment_id,
            item.audio.duration_ms,
            timeline.duration_ms,
        )
        audio_uri = f"{base_uri}/{item.audio.file}"
        audio_payload = await _read_bytes(vfs, audio_uri)
        audio_ms, rate, channels = _wav_info(audio_payload)
        assert rate == 16_000 and channels == 1
        assert abs(audio_ms - item.audio.duration_ms) <= 100, (audio_ms, item.audio.duration_ms)
        audio_total_ms += item.audio.duration_ms

        if item.media_kind == "video":
            assert item.video is not None, f"{item.segment_id} 标记 video 却没有 MP4"
            assert item.video.file == "clip.mp4" and item.video.has_audio
            assert item.video.width > 0 and item.video.height > 0
            assert abs(item.video.duration_ms - timeline.duration_ms) <= 500, (
                item.segment_id,
                item.video.duration_ms,
                timeline.duration_ms,
            )
            video_payload = await _read_bytes(vfs, f"{base_uri}/{item.video.file}")
            decoded_ms = _assert_mp4_decodes(
                video_payload, tmp_path / f"{item.segment_id}.mp4"
            )
            assert abs(decoded_ms - item.video.duration_ms) <= 500, (
                decoded_ms,
                item.video.duration_ms,
            )
        else:
            assert item.video is None, f"{item.segment_id} 是 image 却带 MP4"

        if refs is not None:
            ref = refs[item.segment_id]
            assert ref["media_kind"] == item.media_kind, ref
            assert ref["start_ms"] == timeline.start_ms and ref["end_ms"] == timeline.end_ms
            assert ref["audio_uri"] == audio_uri, ref
            expected_video = (
                f"{base_uri}/{item.video.file}" if item.video is not None else None
            )
            assert ref["video_uri"] == expected_video, ref

    # 完整音轨：process 走 manifest，watch 走 status/VFS，都与素材总时长对齐。
    full_uri = (
        f"stream://watches/{owner_id}/media/audio.wav"
        if kind == "watch"
        else f"stream://results/{owner_id}/media/audio.wav"
    )
    full_payload = await _read_bytes(vfs, full_uri)
    full_ms, rate, channels = _wav_info(full_payload)
    assert rate == 16_000 and channels == 1
    assert abs(full_ms - material.duration_ms) <= 1_500, (full_ms, material.duration_ms)
    assert abs(audio_total_ms - full_ms) <= 1_500, (audio_total_ms, full_ms)
    return metadata


# ---------------------------------------------------------------------------
# ppt / boy / limbus：image + mixed × process + 伪 Stream watch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("material", MATERIALS)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_video_bench_media_matrix(
    material: str,
    mode: str,
    operation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_manager: Any,
) -> None:
    assert BENCH_ROOT is not None
    bench = _material(BENCH_ROOT, material)
    fps = MATERIAL_FPS[material]
    options = _options(material, mode)
    realm, ctx, host = await _start_bench_realm(tmp_path, monkeypatch)
    try:
        if operation == "process":
            result = await realm.process(str(bench.video), PROFILE[material], options)
            manifest = result["manifest"]
            process_id = result["process_id"]
            refs = _ref_map(manifest)
            stored = _segments_from_store(realm, "result", process_id)
            assert result["segment_count"] == len(manifest["segments"]) == len(stored)
            expected_full = f"stream://results/{process_id}/media/audio.wav"
            assert manifest["full_audio_uri"] == expected_full, manifest
            metadata = await _assert_media(
                realm=realm,
                kind="result",
                owner_id=process_id,
                stored=stored,
                refs=refs,
                material=bench,
                fps=fps,
                expected_media_kind="image" if mode == "image" else None,
                tmp_path=tmp_path,
            )
            assert set(refs) == {item.segment_id for item in metadata}
            _assert_scene_contract(
                material, mode, metadata, fps=fps
            )
        else:
            timeout = max(180.0, bench.duration_ms / 1000.0 * 4 + 60)
            with _throttled_http(BENCH_ROOT, bench.video) as base:
                relative = bench.video.relative_to(BENCH_ROOT).as_posix()
                info = await realm.watch(f"{base}/{relative}", PROFILE[material], options)
                watch_id = str(info["watch_id"])
                await wait_until(lambda: watch_id not in realm._watches, timeout=timeout)
                await wait_until(
                    lambda: realm._store.get_operation_audio("watch", watch_id) is not None,
                    timeout=60,
                )
                status = await realm.status(watch_id)
                assert status["state"] == "ended", status
                assert status["media"]["full_audio_uri"] == (
                    f"stream://watches/{watch_id}/media/audio.wav"
                ), status
                stored = _segments_from_store(realm, "watch", watch_id)
                assert status["segment_count"] == len(stored), status
                metadata = await _assert_media(
                    realm=realm,
                    kind="watch",
                    owner_id=watch_id,
                    stored=stored,
                    refs=None,
                    material=bench,
                    fps=fps,
                    expected_media_kind="image" if mode == "image" else None,
                    tmp_path=tmp_path,
                )
                _assert_scene_contract(
                    material, mode, metadata, fps=fps
                )
                assert not (realm._store.root / ".staging" / watch_id).exists()
                await wait_until(
                    lambda: real_manager.handle("VIDEO", f"watch:{watch_id}").state
                    == "STOPPED",
                    timeout=60,
                )
        # 通知/媒体引用不能把视频字节内联进宿主。
        for _text, payload in host.pushes:
            assert "base64" not in json.dumps(payload, ensure_ascii=False).lower()
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# limbus：0–8 秒（按 7 fps 留 1 秒采样余量）六个完整文字状态
# ---------------------------------------------------------------------------


def _load_limbus_states() -> list[str]:
    payload = json.loads(LIMBUS_STATES_JSON.read_text(encoding="utf-8"))
    states = payload.get("states") if isinstance(payload, dict) else payload
    assert isinstance(states, list) and len(states) == 6, states
    assert all(isinstance(item, str) and item.strip() for item in states)
    return [str(item) for item in states]


def _ocr_ready() -> tuple[bool, str]:
    try:
        import pytesseract  # noqa: PLC0415 - 可选依赖，按需导入
    except ImportError:
        return False, "pytesseract 未安装（liorium-video[ocr]）"
    try:
        languages = set(pytesseract.get_languages(config=""))
    except Exception as exc:  # noqa: BLE001 - 二进制缺失类型不固定
        return False, f"tesseract 不可用: {type(exc).__name__}: {exc}"
    if "chi_sim" not in languages:
        return False, f"缺少 chi_sim 语言包（已有: {', '.join(sorted(languages)) or '无'}）"
    return True, ""


def _normalize_ocr(text: str) -> str:
    table = str.maketrans(
        {"…": ".", "⋯": ".", "．": ".", "。": ".", "？": "?", "！": "!", "，": ",", "：": ":"}
    )
    text = " ".join(str(text or "").translate(table).split())
    return re.sub(r"\.{2,}", "...", text).replace(" ", "")


def _ocr_frame(payload: bytes) -> str:
    from PIL import Image as PILImage  # noqa: PLC0415 - 只在真正 OCR 时导入
    import pytesseract  # noqa: PLC0415

    image = PILImage.open(io.BytesIO(payload)).convert("RGB")
    width, height = image.size
    # 只裁底部对话带，避免角色名 / UI 标签稀释整句匹配；放大两倍提高小字识别。
    crop = image.crop((0, int(height * 0.65), width, height))
    crop = crop.resize((crop.width * 2, crop.height * 2))
    return str(
        pytesseract.image_to_string(crop, lang="chi_sim+eng", config="--psm 6")
    )


@dataclass(frozen=True, slots=True)
class LimbusFrame:
    """一个已发布 Segment 的实际代表帧（full_resolution 优先）。"""

    segment_id: str
    timeline: Any
    timestamp_ms: int
    uri: str
    target: str
    payload: bytes
    full_resolution: bool


async def _collect_limbus_frames(
    realm: Any,
    process_id: str,
    metadata: Sequence[SegmentMetadata],
) -> list[LimbusFrame]:
    """从实际 published Segment 读取代表帧，而不是另抽源视频帧。"""

    vfs = realm.mounts()["/stream"].vfs
    frames: list[LimbusFrame] = []
    for item in metadata:
        if item.timeline.start_ms >= LIMBUS_STATE_WINDOW_MS:
            continue
        base = f"stream://results/{process_id}/segments/{item.segment_id}"
        for frame in item.frames:
            if frame.timestamp_ms > LIMBUS_STATE_WINDOW_MS + 250:
                continue
            target = frame.full_resolution or frame.file
            frames.append(
                LimbusFrame(
                    segment_id=item.segment_id,
                    timeline=item.timeline,
                    timestamp_ms=frame.timestamp_ms,
                    uri=f"{base}/{target}",
                    target=target,
                    payload=await _read_bytes(vfs, f"{base}/{target}"),
                    full_resolution=bool(frame.full_resolution),
                )
            )
    assert frames, "limbus opening 没有任何 published 代表帧"
    return frames


def _write_limbus_actual_review(
    tmp_path: Path,
    states: Sequence[str],
    reason: str,
    frames: Sequence[LimbusFrame],
) -> Path:
    """无 OCR 时复制系统实际代表帧，并生成六状态人工核对报告。"""

    review = tmp_path / "limbus_manual_review"
    review.mkdir(parents=True, exist_ok=True)
    lines = [
        "# limbus 人工复核报告（系统实际代表帧）",
        "",
        f"未检测到可用的 chi_sim OCR：{reason}",
        "本地 process 已完成；以下文件来自 published Segment 的实际代表帧"
        "（优先 full_resolution 原图），不是另行抽取的源视频帧。",
        "",
        "请逐帧确认下列每一句都**完整出现在同一张代表帧**中；",
        "不接受半句，也不接受跨帧拼句。时间不预设。",
        "",
        "## 期望的六个完整状态",
        "",
    ]
    lines.extend(f"{index}. [ ] `{state}`" for index, state in enumerate(states, 1))
    lines.extend(["", "## 实际代表帧", ""])
    for index, frame in enumerate(frames):
        suffix = Path(frame.target).suffix or ".png"
        name = f"{index:02d}_{frame.segment_id}_t{frame.timestamp_ms:05d}{suffix}"
        destination = review / name
        destination.write_bytes(frame.payload)
        lines.extend(
            [
                f"### {name}",
                f"- Segment: `{frame.segment_id}`",
                f"- Segment 时间窗: {frame.timeline.start_ms}–{frame.timeline.end_ms}ms",
                f"- 代表帧 timestamp: {frame.timestamp_ms}ms",
                f"- 类型: {'full_resolution 原图' if frame.full_resolution else '代表帧 WebP'}",
                f"- 原始 URI: `{frame.uri}`",
                "",
                f"![{name}]({name})",
                "",
            ]
        )
    report = review / "REPORT.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


async def _process_limbus_opening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bench: BenchMaterial,
    *,
    profile: str = "screen",
    explicit_ocr: bool = True,
) -> tuple[Any, Any, str]:
    opening = tmp_path / "limbus_opening.mp4"
    subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-y",
            "-ss",
            "0",
            "-t",
            f"{LIMBUS_STATE_WINDOW_MS / 1000 + 0.5:g}",
            "-i",
            str(bench.video),
            "-vf",
            "null",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(opening),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert opening.is_file() and opening.stat().st_size > 0
    realm, ctx, _host = await _start_bench_realm(tmp_path, monkeypatch)
    options = _options("limbus", "image")
    options["analysis_fps"] = 7.0
    if explicit_ocr:
        options["ocr"] = {
            "enabled": True,
            "languages": ["chi_sim", "eng"],
            "layout": "auto",
            "text_states": "timeline",
            "keep_state_frames": False,
            "max_per_segment": 64,
        }
    else:
        # 不显式关闭，走 profile 默认值：验证生产 profile 本身会启用 OCR。
        options.pop("ocr", None)
    result = await realm.process(str(opening), profile, options)
    return realm, ctx, str(result["process_id"])


async def test_limbus_six_complete_text_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_manager: Any,
) -> None:
    assert BENCH_ROOT is not None
    bench = _material(BENCH_ROOT, "limbus")
    states = _load_limbus_states()
    ready, reason = _ocr_ready()
    if not ready:
        pytest.fail(
            f"本地 OCR 不可用（{reason}）；Limbus 文字时间轴验收必须启用 chi_sim，"
            "不允许以六张重复图片或人工跳过代替。"
        )
    realm, ctx, process_id = await _process_limbus_opening(
        tmp_path, monkeypatch, bench
    )
    try:
        stored = _segments_from_store(realm, "result", process_id)
        metadata = [item.metadata for item in stored]
        assert metadata, "limbus opening 没有生成 segment"
        first = metadata[0]
        assert first.media_kind == "image", first.to_dict()
        assert first.timeline.start_ms == 0
        assert first.timeline.end_ms >= LIMBUS_STATE_WINDOW_MS, first.timeline.to_dict()
        # 默认不为字幕变化复制图片：0-8 秒只保留一个图片段和一张代表帧。
        assert len(first.frames) == 1, [entry.to_dict() for entry in first.frames]
        assert first.ocr, "OCR 已启用但 metadata.ocr 为空"
        normalized_states = [
            (state.start_ms, state.end_ms, _normalize_ocr(state.text))
            for state in first.ocr
            if state.text.strip()
        ]
        missing: list[str] = []
        for state in states:
            needle = _normalize_ocr(state)
            # 单条 OCR 状态内完整匹配：允许少量 OCR 错字，但拒绝半句/跨状态拼句。
            if not any(
                needle in text
                or (
                    len(text) >= len(needle) * 0.8
                    and difflib.SequenceMatcher(None, needle, text).ratio() >= 0.88
                )
                for _start, _end, text in normalized_states
            ):
                missing.append(state)
        assert not missing, (
            "以下文字状态没有在任何单条 OCR 状态中完整出现"
            "（不允许半句/跨状态拼句）：\n"
            + "\n".join(f"- {state}" for state in missing)
            + "\n\nOCR 时间轴：\n"
            + "\n".join(
                f"- {start}-{end}ms: {text[:160]}"
                for start, end, text in normalized_states
            )
        )
        summary_path = realm._store.root / "results" / process_id / "summary.md"
        assert summary_path.is_file(), summary_path
        summary = summary_path.read_text(encoding="utf-8")
        normalized_lines = [
            _normalize_ocr(raw.split("] ", 1)[-1] if "] " in raw else raw)
            for raw in summary.splitlines()
            if raw.strip()
        ]
        # summary.md 必须直接包含匹配到的完整 OCR 文本，而不是只写 JSON。
        for expected in states:
            needle = _normalize_ocr(expected)
            matched = [
                state.text
                for state in first.ocr
                if needle in _normalize_ocr(state.text)
                or (
                    len(_normalize_ocr(state.text)) >= len(needle) * 0.8
                    and difflib.SequenceMatcher(
                        None, needle, _normalize_ocr(state.text)
                    ).ratio()
                    >= 0.88
                )
            ]
            assert matched, expected
            assert any(
                needle in line
                or (
                    len(line) >= len(needle) * 0.8
                    and difflib.SequenceMatcher(None, needle, line).ratio()
                    >= 0.85
                )
                for line in normalized_lines
                if line
            ), f"summary.md 缺少完整 OCR 文本: {expected}"
        events = (realm._store.root / "results" / process_id / "segments" / first.segment_id / "ocr-events.md")
        assert events.is_file(), events
        assert "OCR 变化记录" in events.read_text(encoding="utf-8")
    finally:
        await realm.stop(ctx)


async def test_limbus_generic_profile_enables_ocr_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_manager: Any,
) -> None:
    """生产默认走 generic；不显式传 ocr 时也必须产出文字时间轴。"""

    assert BENCH_ROOT is not None
    bench = _material(BENCH_ROOT, "limbus")
    states = _load_limbus_states()
    ready, reason = _ocr_ready()
    if not ready:
        pytest.fail(f"本地 OCR 不可用（{reason}）")
    realm, ctx, process_id = await _process_limbus_opening(
        tmp_path,
        monkeypatch,
        bench,
        profile="generic",
        explicit_ocr=False,
    )
    try:
        stored = _segments_from_store(realm, "result", process_id)
        first = stored[0].metadata
        assert first.media_kind == "image", first.to_dict()
        assert first.processing.ocr_enabled is True, first.processing.to_dict()
        assert first.ocr, "generic profile 默认开启了 OCR，但 metadata.ocr 仍为空"
        normalized = [
            _normalize_ocr(state.text) for state in first.ocr if state.text.strip()
        ]
        missing: list[str] = []
        for expected in states:
            needle = _normalize_ocr(expected)
            if not any(
                needle in text
                or (
                    len(text) >= len(needle) * 0.8
                    and difflib.SequenceMatcher(None, needle, text).ratio() >= 0.88
                )
                for text in normalized
            ):
                missing.append(expected)
        assert not missing, (
            "generic profile 默认 OCR 未产出完整文字状态：\n"
            + "\n".join(f"- {item}" for item in missing)
            + "\n\nOCR 时间轴：\n"
            + "\n".join(text[:160] for text in normalized)
        )
    finally:
        await realm.stop(ctx)


# ---------------------------------------------------------------------------
# s200：image 模式下字幕不得额外切段（不执行问答）
# ---------------------------------------------------------------------------


def _make_s200_clip(
    source: Path,
    destination: Path,
    *,
    mask_bottom: bool,
) -> Path:
    filters = "null"
    if mask_bottom:
        filters = (
            f"drawbox=x=0:y=ih*{1 - S200_MASK_BOTTOM:g}:"
            f"w=iw:h=ih*{S200_MASK_BOTTOM:g}:color=black:t=fill"
        )
    subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-y",
            "-ss",
            f"{S200_OFFSET_S:g}",
            "-t",
            f"{S200_DURATION_S:g}",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            filters,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(destination),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert destination.is_file() and destination.stat().st_size > 0
    return destination


def _bottom_band_std(path: Path, *, at_s: float) -> float:
    proc = subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-ss",
            f"{at_s:g}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=160:120",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout, proc.stderr.decode(errors="replace")
    frame = np.frombuffer(proc.stdout[: 160 * 120 * 3], dtype=np.uint8).reshape(120, 160, 3)
    bottom = frame[int(120 * (1 - S200_MASK_BOTTOM)) :]
    return float(bottom.std())


async def test_s200_full_original_at_fps5_is_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_manager: Any,
) -> None:
    """完整原片本地 process，analysis_fps 必须是 5；不执行任何问答。"""

    assert BENCH_ROOT is not None
    bench = _material(BENCH_ROOT, "s200")
    options = _options("s200", "image", fps=5.0)
    realm, ctx, _host = await _start_bench_realm(tmp_path, monkeypatch)
    try:
        result = await realm.process(str(bench.video), "screen", options)
        process_id = str(result["process_id"])
        manifest = result["manifest"]
        refs = _ref_map(manifest)
        stored = _segments_from_store(realm, "result", process_id)
        assert result["segment_count"] == len(manifest["segments"]) == len(stored)
        assert manifest["full_audio_uri"] == (
            f"stream://results/{process_id}/media/audio.wav"
        ), manifest
        metadata = await _assert_media(
            realm=realm,
            kind="result",
            owner_id=process_id,
            stored=stored,
            refs=refs,
            material=bench,
            fps=5.0,
            expected_media_kind="image",
            tmp_path=tmp_path,
        )
        assert set(refs) == {item.segment_id for item in metadata}
    finally:
        await realm.stop(ctx)


async def test_s200_image_subtitles_do_not_add_segments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_manager: Any,
) -> None:
    assert BENCH_ROOT is not None
    bench = _material(BENCH_ROOT, "s200")
    source = bench.video
    original = _make_s200_clip(source, tmp_path / "s200_original.mp4", mask_bottom=False)
    masked = _make_s200_clip(source, tmp_path / "s200_masked.mp4", mask_bottom=True)

    # 先证明这段素材确实有字幕带内容，且遮挡只作用于底部（否则不变性测试没意义）。
    original_band = _bottom_band_std(original, at_s=2.0)
    masked_band = _bottom_band_std(masked, at_s=2.0)
    assert original_band > 8.0, f"s200 该窗口底部字幕带没有文字（std={original_band}）"
    assert masked_band < original_band * 0.5, (original_band, masked_band)

    realm, ctx, _host = await _start_bench_realm(tmp_path, monkeypatch)
    options = _options("s200", "image", fps=5.0)
    try:
        windows: list[list[tuple[int, int]]] = []
        for clip in (original, masked):
            result = await realm.process(str(clip), "screen", options)
            process_id = str(result["process_id"])
            stored = _segments_from_store(realm, "result", process_id)
            clip_material = BenchMaterial(
                name=f"s200-{clip.stem}",
                video=clip,
                duration_ms=_subprocess_media_duration(clip),
                has_audio=True,
            )
            metadata = await _assert_media(
                realm=realm,
                kind="result",
                owner_id=process_id,
                stored=stored,
                refs=_ref_map(result["manifest"]),
                material=clip_material,
                fps=5.0,
                expected_media_kind="image",
                tmp_path=tmp_path,
            )
            windows.append(
                [(item.timeline.start_ms, item.timeline.end_ms) for item in metadata]
            )
        assert len(windows[0]) >= 2
        assert len(windows[0]) == len(windows[1]), windows
        for original_window, masked_window in zip(windows[0], windows[1], strict=True):
            assert abs(original_window[0] - masked_window[0]) <= 50, windows
            assert abs(original_window[1] - masked_window[1]) <= 50, windows
    finally:
        await realm.stop(ctx)
