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
from liorium.speech.types import Transcript, TranscriptSegment

FUNASR = {"engine": "funasr", "model": "m", "device": "cpu", "language": "", "initial_prompt": ""}
WHISPER = {
    "engine": "whisper",
    "model": "tiny",
    "device": "cpu",
    "language": "en",
    "initial_prompt": "Liorium",
}


def _decode(data: bytes, filename: str) -> np.ndarray:
    return np.zeros(16000, dtype=np.float32)


class FakeFunASR:
    def generate(self, input: Any, dtype: str | None = None) -> list[dict[str, str]]:
        return [{"text": "  你好世界  "}]


class FakeFunASRResult:
    def __init__(self, result: Any) -> None:
        self.result = result

    def generate(self, input: Any, dtype: str | None = None) -> Any:
        return self.result


class FakeWhisperResult:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.last_kwargs: dict[str, Any] = {}

    def transcribe(self, audio: Any, **kwargs: Any) -> Any:
        self.last_kwargs = kwargs
        return self.result


class FakeWhisper:
    def transcribe(self, audio: Any, **kwargs: Any) -> dict[str, Any]:
        self.last_kwargs = kwargs
        return {"text": " hello there ", "language": "en"}


def _invoke_funasr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: Any
) -> dict[str, Any]:
    model = FakeFunASRResult(result)
    monkeypatch.setattr(local_mod, "_load_funasr", lambda settings, data_dir=None: model)
    monkeypatch.setattr(local_mod, "decode_audio", _decode)
    ctx = _ctx(tmp_path, dict(FUNASR))
    processor = local_mod.ASRProcessor()
    processor.start(ctx)
    return processor.invoke(ctx, {"audio": b"x", "filename": "a.wav", "mime": "audio/wav"})


def _invoke_whisper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: Any
) -> dict[str, Any]:
    model = FakeWhisperResult(result)
    monkeypatch.setattr(local_mod, "_load_whisper", lambda settings, data_dir=None: model)
    monkeypatch.setattr(local_mod, "decode_audio", _decode)
    ctx = _ctx(tmp_path, dict(WHISPER))
    processor = local_mod.ASRProcessor()
    processor.start(ctx)
    return processor.invoke(ctx, {"audio": b"x", "filename": "a.wav", "mime": "audio/wav"})


def _ctx(tmp_path: Path, config: dict[str, Any]) -> ProcessorContext:
    return ProcessorContext("ASR", tmp_path / "data", config, lambda level, message: None)


def test_setup_fingerprint_only_covers_install_fields() -> None:
    processor = local_mod.ASRProcessor()
    base = {
        "engine": "whisper",
        "model": "small",
        "device": "cpu",
        "language": "",
        "initial_prompt": "",
    }

    first = processor.setup_fingerprint(base)
    assert first == "whisper:small:cpu"

    # 纯运行参数变化不换 setup 缓存
    runtime_changed = {**base, "language": "en", "initial_prompt": "Liorium"}
    assert processor.setup_fingerprint(runtime_changed) == first

    # 影响安装/下载的字段变化必须换缓存
    assert processor.setup_fingerprint({**base, "model": "medium"}) == "whisper:medium:cpu"
    assert processor.setup_fingerprint({**base, "device": "cuda"}) != first
    assert processor.setup_fingerprint({**base, "engine": "funasr"}) != first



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
        "segments": None,
        "raw": [{"text": "  你好世界  "}],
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


def test_funasr_native_sentence_info_converts_ms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native = [
        {
            "text": "你好。世界。",
            "sentence_info": [
                {"start": 0, "end": 1200, "text": "你好。", "sentence": "你好。"},
                {"start": 1200.0, "end": 2400.0, "sentence": "世界。"},
            ],
        }
    ]

    result = _invoke_funasr(monkeypatch, tmp_path, native)

    assert result["status"] == "success"
    assert result["text"] == "你好。世界。"
    assert result["segments"] == (
        TranscriptSegment(start_ms=0, end_ms=1200, text="你好。"),
        TranscriptSegment(start_ms=1200, end_ms=2400, text="世界。"),
    )
    assert result["raw"] is native


def test_whisper_native_segments_convert_seconds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native = {
        "text": " hello there ",
        "language": "en",
        "segments": [
            {"id": 0, "start": 0.1234, "end": 1.25, "text": " hello"},
            {"id": 1, "start": 1.25, "end": 2.5, "text": " there"},
        ],
    }

    result = _invoke_whisper(monkeypatch, tmp_path, native)

    assert result["status"] == "success"
    assert result["text"] == "hello there"
    assert result["language"] == "en"
    assert result["segments"] == (
        TranscriptSegment(start_ms=123, end_ms=1250, text=" hello"),
        TranscriptSegment(start_ms=1250, end_ms=2500, text=" there"),
    )
    assert result["raw"] is native


def test_missing_and_empty_native_segments_are_distinct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = _invoke_funasr(monkeypatch, tmp_path, [{"text": "x"}])
    empty = _invoke_funasr(monkeypatch, tmp_path, [{"text": "x", "sentence_info": []}])
    whisper_missing = _invoke_whisper(monkeypatch, tmp_path, {"text": "x"})
    whisper_empty = _invoke_whisper(monkeypatch, tmp_path, {"text": "x", "segments": []})

    assert missing["segments"] is None
    assert empty["segments"] == ()
    assert whisper_missing["segments"] is None
    assert whisper_empty["segments"] == ()


@pytest.mark.parametrize(
    "native",
    [
        [{"text": "x", "sentence_info": [{"start": 5, "end": 1, "text": "x"}]}],
        [{"text": "x", "sentence_info": [{"start": -1, "end": 1, "text": "x"}]}],
        [{"text": "x", "sentence_info": [{"start": "0", "end": 1, "text": "x"}]}],
        [{"text": "x", "sentence_info": [{"start": 0, "end": 1, "text": None}]}],
        {"text": "x", "segments": [{"start": 0.0, "end": 1.0}]},
    ],
)
def test_malformed_native_segments_return_processor_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native: Any
) -> None:
    invoke = _invoke_whisper if isinstance(native, dict) else _invoke_funasr

    result = invoke(monkeypatch, tmp_path, native)

    assert result["status"] == "error"
    assert "ASR 推理失败" in result["error"]


@pytest.mark.parametrize(
    ("start_ms", "end_ms", "text"),
    [
        (-1, 10, "x"),
        (10, 5, "x"),
        (0.5, 1.0, "x"),
        (0, 1, None),
    ],
)
def test_transcript_segment_rejects_invalid_values(
    start_ms: Any, end_ms: Any, text: Any
) -> None:
    with pytest.raises(ValueError):
        TranscriptSegment(start_ms=start_ms, end_ms=end_ms, text=text)


def test_transcript_keeps_raw_positional_slot() -> None:
    transcript = Transcript("text", "zh", {"text": "text"})

    assert transcript.raw == {"text": "text"}
    assert transcript.segments is None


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
        return {
            "status": "success",
            "text": " hi ",
            "engine": "funasr",
            "language": "zh",
            "segments": [TranscriptSegment(0, 500, "hi")],
            "raw": [{"text": " hi "}],
        }

    monkeypatch.setattr(processor_mod, "invoke_processor", fake_invoke)
    monkeypatch.setattr(local_mod, "register_asr_processor", lambda: "ASR")
    config = dict(FUNASR)

    transcript = asyncio.run(
        local_mod.transcribe_local(b"audio", filename="a.wav", mime="audio/wav", config=config)
    )

    assert isinstance(transcript, Transcript)
    assert transcript.text == "hi"
    assert transcript.language == "zh"
    assert transcript.segments == (TranscriptSegment(0, 500, "hi"),)
    assert transcript.raw == [{"text": " hi "}]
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
