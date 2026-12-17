"""``VadProcessor``：磁盘布局、setup/start/invoke 形状、缺依赖文案与幂等注册。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from liorium.avatar_interact import vad as vad_module
from liorium.avatar_interact.vad import (
    DEFAULT_THRESHOLD,
    SAMPLE_RATE,
    SILERO_CACHE_DIRNAME,
    TORCH_MISSING_MESSAGE,
    WINDOW_SIZE,
    VadProcessor,
    register_vad_processor,
)
from liorium.processor import (
    Processor,
    ProcessorContext,
    read_setup_marker,
    register_processor,
    resolve_setup_dir,
    unregister,
)
from liorium.processor.errors import ProcessorError


class FakeTensor:
    def __init__(self, value: float) -> None:
        self._value = value

    def item(self) -> float:
        return self._value


class _NoGrad:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


class FakeModel:
    def __init__(self, probability: float = 0.9) -> None:
        self.probability = probability
        self.calls: list[tuple[Any, int]] = []
        self.device = ""

    def __call__(self, tensor: Any, sample_rate: int) -> FakeTensor:
        self.calls.append((tensor, sample_rate))
        return FakeTensor(self.probability)

    def to(self, device: str) -> FakeModel:
        self.device = device
        return self

    def eval(self) -> FakeModel:
        return self


class FakeHub:
    def __init__(self, model: FakeModel) -> None:
        self.model = model
        self.dirs: list[str] = []
        self.loads: list[dict[str, Any]] = []

    def set_dir(self, path: str) -> None:
        self.dirs.append(path)

    def load(self, **kwargs: Any) -> tuple[FakeModel, None]:
        self.loads.append(kwargs)
        return self.model, None


class FakeTorch:
    __version__ = "2.9.0+fake"

    def __init__(self, probability: float = 0.9) -> None:
        self.hub = FakeHub(FakeModel(probability))
        self.arrays: list[Any] = []

    def from_numpy(self, array: Any) -> Any:
        self.arrays.append(array)
        return array

    @staticmethod
    def no_grad() -> _NoGrad:
        return _NoGrad()


def make_ctx(default_dir: Path, **config: Any) -> tuple[ProcessorContext, list[tuple[str, str]]]:
    logs: list[tuple[str, str]] = []
    ctx = ProcessorContext(
        name="VAD",
        data_dir=default_dir,
        config=config,
        log_sink=lambda level, text: logs.append((level, text)),
    )
    return ctx, logs


def fake_cache(data_dir: Path) -> Path:
    cache = data_dir / SILERO_CACHE_DIRNAME
    cache.mkdir(parents=True)
    (cache / "hubconf.py").write_text("# fake silero\n", encoding="utf-8")
    return cache


def frames(count: int = WINDOW_SIZE, value: float = 0.1) -> bytes:
    return np.full(count, value, dtype="<f4").tobytes()


def test_setup_uses_manager_setup_dir_under_liorium_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新布局：manager 传入 ``<ProcessorData>/setups/<fingerprint>``，VAD 不再碰旧根目录。"""
    monkeypatch.setenv("LIORIUM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LIORIUM_PROCESSOR_DATA", raising=False)
    data_dir = resolve_setup_dir("VAD", None, VadProcessor().setup_fingerprint({}))
    cache = fake_cache(data_dir)
    ctx, _logs = make_ctx(data_dir)

    processor = VadProcessor()
    torch = FakeTorch()
    monkeypatch.setattr(processor, "_import_torch", lambda: torch)
    processor.setup(ctx)

    assert torch.hub.dirs[-1] == str(data_dir)
    assert torch.hub.loads == []
    assert read_setup_marker(data_dir)["fingerprint"] == processor.setup_fingerprint(ctx.config)
    assert cache.is_dir()
    # 旧布局根目录不写任何东西
    assert not (tmp_path / "home" / "data" / "processors" / "VAD" / "setup.json").exists()



def test_setup_reuses_cache_and_start_loads_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "vad-data"
    ctx, _logs = make_ctx(data_dir)
    cache = fake_cache(data_dir)
    torch = FakeTorch(probability=0.75)

    processor = VadProcessor()
    monkeypatch.setattr(processor, "_import_torch", lambda: torch)
    processor.setup(ctx)
    assert torch.hub.dirs[-1] == str(data_dir)
    assert torch.hub.loads == []  # 已有缓存：不联网

    processor.start(ctx)
    assert torch.hub.loads[-1] == {
        "repo_or_dir": str(cache),
        "model": "silero_vad",
        "source": "local",
    }
    assert torch.hub.model.device == "cpu"

    result = processor.invoke(ctx, {"audio": frames()})
    assert result == {"probability": 0.75, "is_speech": True}
    tensor, sample_rate = torch.hub.model.calls[-1]
    assert sample_rate == SAMPLE_RATE
    assert tensor.shape == (WINDOW_SIZE,)


def test_setup_downloads_when_cache_missing_then_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "vad-data"
    ctx, _logs = make_ctx(data_dir)
    torch = FakeTorch()

    processor = VadProcessor()
    monkeypatch.setattr(processor, "_import_torch", lambda: torch)

    with pytest.raises(RuntimeError, match="下载后仍找不到缓存"):
        processor.setup(ctx)
    assert torch.hub.loads[0]["repo_or_dir"] == "snakers4/silero-vad"
    assert torch.hub.loads[0]["model"] == "silero_vad"


def test_start_without_cache_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "vad-data"
    ctx, _logs = make_ctx(data_dir)
    processor = VadProcessor()
    monkeypatch.setattr(processor, "_import_torch", lambda: FakeTorch())
    with pytest.raises(RuntimeError, match="缓存缺失"):
        processor.start(ctx)


def test_invoke_threshold_and_bad_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "vad-data"
    fake_cache(data_dir)

    processor = VadProcessor()
    torch = FakeTorch(probability=0.4)
    monkeypatch.setattr(processor, "_import_torch", lambda: torch)
    monkeypatch.setattr(torch.hub, "load", lambda **kw: (torch.hub.model, None))

    default_ctx, _ = make_ctx(data_dir)
    processor.start(default_ctx)
    assert processor.invoke(default_ctx, {"audio": frames()}) == {
        "probability": 0.4,
        "is_speech": False,
    }

    sensitive_ctx, _ = make_ctx(data_dir, threshold=0.3)
    assert processor.invoke(sensitive_ctx, frames())["is_speech"] is True

    with pytest.raises(ValueError, match="unexpected VAD frame shape"):
        processor.invoke(default_ctx, {"audio": frames(count=100)})
    with pytest.raises(ValueError, match="4 的倍数"):
        processor.invoke(default_ctx, {"audio": b"\x00\x01"})


def test_invoke_before_start_errors(tmp_path: Path) -> None:
    ctx, _logs = make_ctx(tmp_path)
    with pytest.raises(RuntimeError, match="未加载"):
        VadProcessor().invoke(ctx, {"audio": frames()})


def test_missing_torch_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "torch", None)
    ctx, _logs = make_ctx(tmp_path)
    processor = VadProcessor()
    for call in (processor.setup, processor.start):
        with pytest.raises(RuntimeError) as excinfo:
            call(ctx)
        assert str(excinfo.value) == TORCH_MISSING_MESSAGE
        assert "pip install 'liorium[vad]'" in str(excinfo.value)


def test_register_vad_processor_is_idempotent_and_detects_conflict() -> None:
    assert register_vad_processor() == "VAD"
    assert register_vad_processor() == "VAD"

    class Impostor(Processor):
        NAME = "VAD"

        def start(self, ctx: ProcessorContext) -> None:
            pass

        def invoke(self, ctx: ProcessorContext, data: Any) -> Any:
            return None

    unregister("VAD")
    try:
        register_processor(Impostor, owner="test")
        with pytest.raises(ProcessorError, match="名字冲突"):
            register_vad_processor()
    finally:
        unregister("VAD")
        register_processor(VadProcessor, owner="avatar-interact")


def test_setup_marker_fingerprint_uses_setup_version(tmp_path: Path) -> None:
    """VAD 的 setup 只取决于 silero-vad 版本：运行参数（阈值等）不改变指纹。"""
    ctx, _logs = make_ctx(tmp_path)
    processor = VadProcessor()
    assert processor.setup_fingerprint(ctx.config) == VadProcessor.SETUP_VERSION
    assert processor.setup_fingerprint({"threshold": 0.3}) == VadProcessor.SETUP_VERSION
    assert processor.setup_fingerprint({"data_dir": "/elsewhere"}) == VadProcessor.SETUP_VERSION
    marker = tmp_path / "setup.json"
    marker.write_text(json.dumps({"fingerprint": VadProcessor.SETUP_VERSION}), encoding="utf-8")
    assert read_setup_marker(tmp_path)["fingerprint"] == VadProcessor.SETUP_VERSION
    assert DEFAULT_THRESHOLD == 0.5
    assert isinstance(vad_module, types.ModuleType)

