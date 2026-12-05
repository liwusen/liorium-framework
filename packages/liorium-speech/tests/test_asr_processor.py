"""本地 ASR Processor：setup 指纹、假模型 invoke 形状、缺依赖与注册幂等。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from liorium.processor import (
    Processor,
    ProcessorContext,
    get_processor,
    register_processor,
    unregister,
)
from liorium.speech.asr import local as local_mod
from liorium.speech.errors import SpeechConfigError, SpeechError, SpeechUnavailableError
from liorium.speech.types import Transcript


FUNASR = {"engine": "funasr", "model": "m", "device": "cpu", "language": "", "initial_prompt": ""}


def _decode(data: bytes, filename: str) -> np.ndarray:
    return np.zeros(16000, dtype=np.float32)


class FakeFunASR:
    def generate(self, input: Any, dtype: str | None = None) -> list[dict[str, str]]:
        return [{"text": "  你好世界  "}]


class FakeWhisper:
    def transcribe(self, audio: Any, **kwargs: Any) -> dict[str, Any]:
        self.last_kwargs = kwargs
        return {"text": " hello there ", "language": "en"}


def _ctx(tmp_path: Path, config: dict[str, Any]) -> ProcessorContext:
    return ProcessorContext("ASR", tmp_path / "data", config, lambda level, message: None)


def test_setup_fingerprint_changes_with_config() -> None:
    processor = local_mod.ASRProcessor()
    base = {
        "engine": "whisper",
        "model": "small",
        "device": "cpu",
        "language": "",
        "initial_prompt": "",
    }

    first = processor.setup_fingerprint(base)
    assert first == "whisper:small:cpu::"

    changed = processor.setup_fingerprint({**base, "model": "medium"})
    prompted = processor.setup_fingerprint({**base, "initial_prompt": "Liorium"})
    assert first != changed != prompted
    assert "whisper:medium:cpu::" == changed
    assert prompted.endswith(":Liorium")


def test_funasr_setup_start_and_invoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loaded: list[dict[str, str]] = []

    def fake_load(settings: dict[str, str], data_dir: Path | None = None) -> FakeFunASR:
        loaded.append(dict(settings))
        return FakeFunASR()

    monkeypatch.setattr(local_mod, "_load_funasr", fake_load)
    monkeypatch.setattr(local_mod, "decode_audio", _decode)
    config = dict(FUNASR)
    ctx = _ctx(tmp_path, config)
    processor = local_mod.ASRProcessor()

    processor.setup(ctx)
    assert ctx.read_marker()["fingerprint"] == processor.setup_fingerprint(config)
    processor.start(ctx)
    # setup 构造一次触发下载，start 再从本地加载一次
    assert loaded == [config, config]

    result = processor.invoke(ctx, {"audio": b"ripple", "filename": "x.wav", "mime": "audio/wav"})
    assert result == {
        "status": "success",
        "text": "你好世界",
        "engine": "funasr",
        "language": "",
    }


def test_whisper_invoke_returns_language(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    model = FakeWhisper()
    monkeypatch.setattr(local_mod, "_load_whisper", lambda settings, data_dir=None: model)
    monkeypatch.setattr(local_mod, "decode_audio", _decode)
    config = {
        "engine": "whisper",
        "model": "tiny",
        "device": "cpu",
        "language": "en",
        "initial_prompt": "Liorium",
    }
    ctx = _ctx(tmp_path, config)
    processor = local_mod.ASRProcessor()
    processor.start(ctx)

    result = processor.invoke(ctx, {"audio": b"x", "filename": "a.wav", "mime": "audio/wav"})

    assert result["status"] == "success"
    assert result["text"] == "hello there"
    assert result["engine"] == "whisper"
    assert result["language"] == "en"
    assert model.last_kwargs["initial_prompt"] == "Liorium"


def test_invoke_errors_are_returned_not_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(local_mod, "_load_funasr", lambda settings, data_dir=None: FakeFunASR())
    config = dict(FUNASR)
    ctx = _ctx(tmp_path, config)
    processor = local_mod.ASRProcessor()
    processor.start(ctx)

    empty = processor.invoke(ctx, {"audio": b"", "filename": "empty.wav"})
    assert empty["status"] == "error"
    assert "不能为空" in empty["error"]

    def explode(data: bytes, filename: str) -> np.ndarray:
        raise SpeechError("bad audio")

    monkeypatch.setattr(local_mod, "decode_audio", explode)
    broken = processor.invoke(ctx, {"audio": b"x", "filename": "bad.wav"})
    assert broken == {"status": "error", "error": "bad audio"}


def test_missing_dependencies_have_actionable_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "funasr", None)
    with pytest.raises(SpeechUnavailableError, match="pip install funasr"):
        local_mod._load_funasr({"engine": "funasr", "model": "m", "device": "cpu"})

    monkeypatch.setitem(sys.modules, "whisper", None)
    with pytest.raises(SpeechUnavailableError, match="pip install openai-whisper"):
        local_mod._load_whisper({"engine": "whisper", "model": "small", "device": "cpu"})


def test_settings_accept_nested_asr_config() -> None:
    config = SimpleNamespace(
        provider="whisper",
        whisper=SimpleNamespace(model="tiny", device="cuda", language="ja", initial_prompt="p"),
        funasr=SimpleNamespace(model="fun", device="cpu"),
    )

    settings = local_mod._settings(config)

    assert settings == {
        "engine": "whisper",
        "model": "tiny",
        "device": "cuda",
        "language": "ja",
        "initial_prompt": "p",
    }


def test_settings_reject_remote_engine() -> None:
    with pytest.raises(SpeechConfigError, match="funasr / whisper"):
        local_mod._settings({"engine": "openai"})


def test_register_is_idempotent_and_rejects_name_conflict() -> None:
    unregister("ASR")
    try:
        assert local_mod.register_asr_processor() == "ASR"
        assert local_mod.register_asr_processor() == "ASR"
        assert get_processor("ASR").cls is local_mod.ASRProcessor

        unregister("ASR")

        class Other(Processor):
            NAME = "ASR"

            def start(self, ctx: ProcessorContext) -> None:
                pass

            def invoke(self, ctx: ProcessorContext, data: Any) -> Any:
                return None

        register_processor(Other)
        with pytest.raises(SpeechConfigError, match="已被 Other"):
            local_mod.register_asr_processor()
    finally:
        unregister("ASR")
        local_mod.register_asr_processor()


def test_transcribe_local_calls_processor(monkeypatch: pytest.MonkeyPatch) -> None:
    import liorium.processor as processor_mod

    recorded: dict[str, Any] = {}

    async def fake_invoke(
        name: str,
        data: Any,
        *,
        requirer: str,
        config: dict[str, Any],
        wait_timeout: float | None = None,
    ) -> dict[str, Any]:
        recorded.update(
            name=name, data=data, requirer=requirer, config=config, wait_timeout=wait_timeout
        )
        return {"status": "success", "text": " hi ", "engine": "funasr", "language": "zh"}

    monkeypatch.setattr(processor_mod, "invoke_processor", fake_invoke)
    monkeypatch.setattr(local_mod, "register_asr_processor", lambda: "ASR")
    config = dict(FUNASR)

    transcript = asyncio.run(
        local_mod.transcribe_local(b"audio", filename="a.wav", mime="audio/wav", config=config)
    )

    assert isinstance(transcript, Transcript)
    assert transcript.text == "hi"
    assert transcript.language == "zh"
    assert recorded["name"] == "ASR"
    assert recorded["requirer"] == "liorium.speech"
    assert recorded["config"]["engine"] == "funasr"
    assert recorded["data"] == {"audio": b"audio", "filename": "a.wav", "mime": "audio/wav"}


def test_transcribe_local_maps_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    import liorium.processor as processor_mod

    async def fake_invoke(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"status": "error", "error": "bad audio"}

    monkeypatch.setattr(processor_mod, "invoke_processor", fake_invoke)
    monkeypatch.setattr(local_mod, "register_asr_processor", lambda: "ASR")

    with pytest.raises(SpeechError, match="bad audio"):
        asyncio.run(
            local_mod.transcribe_local(
                b"x", filename="a.wav", mime="audio/wav", config={"engine": "funasr"}
            )
        )
    with pytest.raises(SpeechError, match="不能为空"):
        asyncio.run(
            local_mod.transcribe_local(
                b"", filename="a.wav", mime="audio/wav", config={"engine": "funasr"}
            )
        )
