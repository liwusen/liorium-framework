"""ASR 远端 provider 测试：multipart 形状、文本解析与错误映射。"""

from __future__ import annotations

import base64
import sys
import types

import pytest
from _speech_fixtures import http, json_response, text_response  # noqa: F401
from liorium.speech import asr
from liorium.speech.config import load_config
from liorium.speech.errors import (
    SpeechConfigError,
    SpeechNetworkError,
    SpeechRateLimitError,
    SpeechUnavailableError,
)
from liorium.speech.types import Transcript, TranscriptSegment


def _cfg():
    return load_config()


async def test_openai_multipart_and_parse(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "sk-asr-1234"
    http.queue(json_response({"text": "  你好世界  ", "language": "zh"}))

    result = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)

    assert result == Transcript(
        text="你好世界", language="zh", raw={"text": "  你好世界  ", "language": "zh"}
    )
    method, url, kwargs = http.calls[0]
    assert method == "POST"
    assert url == "https://api.openai.com/v1/audio/transcriptions"
    assert kwargs["headers"] == {"Authorization": "Bearer sk-asr-1234"}
    assert kwargs["files"] == {"file": ("a.wav", b"AUDIO", "audio/wav")}
    assert kwargs["data"] == {"model": "whisper-1", "response_format": "json"}


async def test_openai_language_field(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    cfg.asr.openai.language = "zh"
    http.queue(json_response({"text": "hi"}))
    await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
    assert http.calls[0][2]["data"]["language"] == "zh"


async def test_openai_empty_body_returns_empty_text(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    http.queue(text_response(""))
    result = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
    assert result.text == ""


async def test_openai_non_json_body_falls_back_to_text(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    http.queue(text_response("plain text"))
    result = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
    assert result.text == "plain text"
    assert result.raw == "plain text"


async def test_openai_verbose_json_converts_segments(http) -> None:  # noqa: F811
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    cfg.asr.openai.response_format = "verbose_json"
    raw = {
        "text": " 你好世界 ",
        "language": "zh",
        "segments": [
            {"id": 0, "start": 0.0, "end": 1.234, "text": " 你好"},
            {"id": 1, "start": 1.234, "end": 2.5, "text": "世界"},
        ],
    }
    http.queue(json_response(raw))

    result = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)

    assert http.calls[0][2]["data"] == {
        "model": "whisper-1",
        "response_format": "verbose_json",
    }
    assert result == Transcript(
        text="你好世界",
        language="zh",
        raw=raw,
        segments=(
            TranscriptSegment(start_ms=0, end_ms=1234, text=" 你好"),
            TranscriptSegment(start_ms=1234, end_ms=2500, text="世界"),
        ),
    )


async def test_openai_verbose_json_missing_and_empty_segments(http) -> None:  # noqa: F811
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    cfg.asr.openai.response_format = "verbose_json"

    http.queue(json_response({"text": "hi"}))
    missing = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
    http.queue(json_response({"text": "hi", "segments": []}))
    empty = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)

    assert missing.segments is None
    assert empty.segments == ()


@pytest.mark.parametrize(
    "segments",
    [
        [{"start": "0", "end": 1.0, "text": "x"}],
        [{"start": 2.0, "end": 1.0, "text": "x"}],
        [{"start": 0.0, "end": 1.0}],
    ],
)
async def test_openai_verbose_json_invalid_segments(http, segments) -> None:  # noqa: F811
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    cfg.asr.openai.response_format = "verbose_json"
    http.queue(json_response({"text": "hi", "segments": segments}))

    with pytest.raises(SpeechNetworkError, match="segments|时间戳"):
        await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)


async def test_openai_missing_key(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "openai"
    with pytest.raises(SpeechConfigError, match="api_key"):
        await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
    assert http.calls == []


async def test_openai_429_exhausted(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "openai"
    cfg.asr.openai.api_key = "key"
    http.queue(*[text_response("limited", 429) for _ in range(4)])
    with pytest.raises(SpeechRateLimitError):
        await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
    assert http.sleeps == [0.5, 1.0, 2.0]


async def test_mimo_payload_and_parse(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "mimo"
    cfg.asr.mimo.api_key = "mimo-key"
    http.queue(json_response({"choices": [{"message": {"content": " 你好 "}}]}))

    result = await asr.transcribe(b"MP3", filename="a.mp3", mime="audio/mpeg", config=cfg)

    assert result.text == "你好"
    assert result.language is None
    assert result.segments is None
    method, url, kwargs = http.calls[0]
    assert url == "https://api.xiaomimimo.com/v1/chat/completions"
    assert kwargs["headers"]["api-key"] == "mimo-key"
    body = kwargs["json"]
    assert body["model"] == "mimo-v2.5-asr"
    assert body["asr_options"] == {"language": "auto"}
    input_audio = body["messages"][0]["content"][0]["input_audio"]
    assert input_audio["format"] == "mp3"
    expected = "data:audio/mpeg;base64," + base64.b64encode(b"MP3").decode("ascii")
    assert input_audio["data"] == expected


async def test_mimo_wav_mime(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "mimo"
    cfg.asr.mimo.api_key = "key"
    cfg.asr.mimo.language = "zh"
    http.queue(json_response({"choices": [{"message": {"content": ""}}]}))
    result = await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)
    assert result.text == ""
    assert result.language == "zh"
    input_audio = http.calls[0][2]["json"]["messages"][0]["content"][0]["input_audio"]
    assert input_audio["format"] == "wav"
    assert input_audio["data"].startswith("data:audio/wav;base64,")


async def test_mimo_bad_response(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "mimo"
    cfg.asr.mimo.api_key = "key"
    http.queue(json_response({"choices": []}))
    with pytest.raises(SpeechNetworkError, match="content"):
        await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)


async def test_deepseek_asr_multipart_and_parse(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "deepseek"
    cfg.asr.deepseek.api_key = "ds-asr-key"
    raw = {"request_id": "r-1", "text": " 上海今天天气怎么样？ ", "duration_ms": 3200}
    http.queue(json_response(raw))

    result = await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)

    assert result == Transcript(text="上海今天天气怎么样？", raw=raw)
    assert result.segments is None
    method, url, kwargs = http.calls[0]
    assert method == "POST"
    assert url == "https://api.deepseek.com/v1/tools/asr"
    assert kwargs["headers"] == {"Authorization": "Bearer ds-asr-key"}
    assert kwargs["files"] == {"file": ("a.wav", b"WAV", "audio/wav")}
    assert kwargs["data"] is None


async def test_deepseek_asr_missing_key(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "deepseek"
    with pytest.raises(SpeechConfigError, match="api_key"):
        await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)
    assert http.calls == []


async def test_deepseek_asr_rejects_oversized_audio(http, monkeypatch) -> None:
    from liorium.speech.asr import remote

    monkeypatch.setattr(remote, "DEEPSEEK_ASR_MAX_BYTES", 4)
    cfg = _cfg()
    cfg.asr.provider = "deepseek"
    cfg.asr.deepseek.api_key = "ds-asr-key"
    with pytest.raises(SpeechConfigError, match="8 MiB"):
        await asr.transcribe(b"12345", filename="a.wav", mime="audio/wav", config=cfg)
    assert http.calls == []


async def test_deepseek_asr_non_json(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "deepseek"
    cfg.asr.deepseek.api_key = "ds-asr-key"
    http.queue(text_response("oops"))
    with pytest.raises(SpeechNetworkError, match="非 JSON"):
        await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)


async def test_cloud_asr_multipart_and_parse(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "faustbot_cloud"
    cfg.asr.faustbot_cloud.base_url = "https://cloud.test/"
    cfg.asr.faustbot_cloud.service_key = "svc-key"
    http.queue(json_response({"text": " 云端文本 ", "language": "ja"}))

    result = await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)

    assert result.text == "云端文本"
    assert result.language == "ja"
    assert result.segments is None
    method, url, kwargs = http.calls[0]
    assert url == "https://cloud.test/v1/asr"
    assert kwargs["headers"] == {"Authorization": "Bearer svc-key"}
    assert kwargs["files"] == {"file": ("a.wav", b"WAV", "audio/wav")}


async def test_cloud_asr_requires_config(http) -> None:
    cfg = _cfg()
    cfg.asr.provider = "faustbot_cloud"
    with pytest.raises(SpeechConfigError, match="base_url"):
        await asr.transcribe(b"WAV", filename="a.wav", mime="audio/wav", config=cfg)


async def test_empty_audio_is_config_error(http) -> None:
    cfg = _cfg()
    with pytest.raises(SpeechConfigError, match="音频不能为空"):
        await asr.transcribe(b"", filename="a.wav", mime="audio/wav", config=cfg)
    assert http.calls == []


async def test_local_dispatch_passes_flat_config(monkeypatch) -> None:
    calls: dict[str, object] = {}

    async def transcribe_local(audio, *, filename, mime, config):
        calls.update(audio=audio, filename=filename, mime=mime, config=config)
        return Transcript(text="本地结果")

    fake_local = types.ModuleType("liorium.speech.asr.local")
    fake_local.transcribe_local = transcribe_local  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liorium.speech.asr.local", fake_local)
    monkeypatch.setattr(asr, "local", fake_local, raising=False)

    cfg = _cfg()
    cfg.asr.funasr.device = "cpu"
    result = await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)

    assert result.text == "本地结果"
    assert calls["audio"] == b"AUDIO"
    assert calls["filename"] == "a.wav"
    assert calls["mime"] == "audio/wav"
    assert calls["config"] == {
        "engine": "funasr",
        "model": "FunAudioLLM/Fun-ASR-Nano-2512",
        "device": "cpu",
        "language": "",
        "initial_prompt": "",
    }


async def test_local_whisper_flat_config(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def transcribe_local(audio, *, filename, mime, config):
        seen.update(config)
        return Transcript(text="")

    fake_local = types.ModuleType("liorium.speech.asr.local")
    fake_local.transcribe_local = transcribe_local  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liorium.speech.asr.local", fake_local)
    monkeypatch.setattr(asr, "local", fake_local, raising=False)

    cfg = _cfg()
    cfg.asr.provider = "whisper"
    cfg.asr.whisper.language = "zh"
    cfg.asr.whisper.initial_prompt = "提示"
    await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)

    assert seen == {
        "engine": "whisper",
        "model": "small",
        "device": "auto",
        "language": "zh",
        "initial_prompt": "提示",
    }


async def test_provider_override_remote_does_not_mutate_config(http) -> None:  # noqa: F811
    cfg = _cfg()
    cfg.asr.provider = "funasr"
    cfg.asr.openai.api_key = "key"
    http.queue(json_response({"text": "ok"}))

    result = await asr.transcribe(
        b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg, provider=" OpenAI "
    )

    assert result.text == "ok"
    assert cfg.asr.provider == "funasr"
    assert http.calls[0][1] == "https://api.openai.com/v1/audio/transcriptions"


async def test_provider_override_selects_local_engine(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def transcribe_local(audio, *, filename, mime, config):
        seen.update(config)
        return Transcript(text="local")

    fake_local = types.ModuleType("liorium.speech.asr.local")
    fake_local.transcribe_local = transcribe_local  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liorium.speech.asr.local", fake_local)
    monkeypatch.setattr(asr, "local", fake_local, raising=False)

    cfg = _cfg()
    cfg.asr.provider = "funasr"
    cfg.asr.whisper.language = "ja"
    result = await asr.transcribe(
        b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg, provider="whisper"
    )

    assert result.text == "local"
    assert seen["engine"] == "whisper"
    assert seen["language"] == "ja"
    assert cfg.asr.provider == "funasr"


@pytest.mark.parametrize("provider", ["nope", "", "   "])
async def test_provider_override_rejects_unknown_or_empty(http, provider) -> None:  # noqa: F811
    cfg = _cfg()
    cfg.asr.openai.api_key = "key"

    with pytest.raises(SpeechConfigError, match="ASR provider"):
        await asr.transcribe(
            b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg, provider=provider
        )
    assert http.calls == []


async def test_register_asr_processor_forwards(monkeypatch) -> None:
    registered: list[str] = []

    def register_asr_processor():
        registered.append("ok")
        return "processor"

    fake_local = types.ModuleType("liorium.speech.asr.local")
    fake_local.register_asr_processor = register_asr_processor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liorium.speech.asr.local", fake_local)
    monkeypatch.setattr(asr, "local", fake_local, raising=False)

    assert asr.register_asr_processor() == "processor"
    assert registered == ["ok"]


async def test_missing_local_module_is_unavailable(monkeypatch) -> None:
    import liorium.speech.asr as asr_package

    # sys.modules 里的 None 会让 `from . import local` 明确抛 ImportError。
    monkeypatch.setitem(sys.modules, "liorium.speech.asr.local", None)
    monkeypatch.delattr(asr_package, "local", raising=False)
    cfg = _cfg()
    with pytest.raises(SpeechUnavailableError, match="本地 ASR"):
        await asr.transcribe(b"AUDIO", filename="a.wav", mime="audio/wav", config=cfg)
