"""TTS provider 测试：mock 全部 HTTP，验证请求形状、重试与错误映射。"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

from liorium.speech.config import load_config
from liorium.speech.errors import (
    SpeechConfigError,
    SpeechNetworkError,
    SpeechRateLimitError,
    SpeechUnavailableError,
)
from liorium.speech.providers import get_tts, synthesize
from liorium.speech.providers.cloud import CloudTtsProvider
from liorium.speech.providers.deepseek import DeepSeekTtsProvider
from liorium.speech.providers.edge import EdgeProvider
from liorium.speech.providers.mimo import VOICE_CLONE_MODEL, MiMoProvider
from liorium.speech.providers.openai import OpenAIProvider

from _speech_fixtures import (
    audio_response,
    http,  # noqa: F401 - pytest 需要夹具对象出现在模块命名空间
    install_fake_edge,
    json_response,
    text_response,
)


def _cfg():
    return load_config()


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


async def test_openai_request_and_parse(http) -> None:
    cfg = _cfg()
    cfg.tts.openai.api_key = "sk-test-1234"
    http.queue(audio_response(b"MP3DATA", "audio/mpeg"))

    result = await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("  你好  ")

    assert result == (b"MP3DATA", "audio/mpeg")
    assert len(http.calls) == 1
    method, url, kwargs = http.calls[0]
    assert method == "POST"
    assert url == "https://api.openai.com/v1/audio/speech"
    assert kwargs["headers"] == {"Authorization": "Bearer sk-test-1234"}
    assert kwargs["json"] == {
        "model": "gpt-4o-mini-tts",
        "input": "你好",
        "voice": "alloy",
        "response_format": "mp3",
    }
    assert http.sleeps == []


async def test_openai_uses_response_mime(http) -> None:
    cfg = _cfg()
    cfg.tts.openai.api_key = "key"
    cfg.tts.openai.format = "wav"
    http.queue(audio_response(b"RIFF", "audio/wav"))
    audio, mime = await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("hi")
    assert (audio, mime) == (b"RIFF", "audio/wav")


async def test_openai_429_retries_then_succeeds(http) -> None:
    cfg = _cfg()
    cfg.tts.openai.api_key = "key"
    http.queue(
        text_response("rate limited", 429),
        text_response("rate limited", 429),
        text_response("rate limited", 429),
        audio_response(b"OK"),
    )

    audio, mime = await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("hi")

    assert audio == b"OK"
    assert mime == "audio/mpeg"
    assert len(http.calls) == 4
    assert http.sleeps == [0.5, 1.0, 2.0]


async def test_openai_429_exhausted(http) -> None:
    cfg = _cfg()
    cfg.tts.openai.api_key = "key"
    http.queue(*[text_response("rate limited", 429) for _ in range(4)])

    with pytest.raises(SpeechRateLimitError):
        await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("hi")

    assert len(http.calls) == 4
    assert http.sleeps == [0.5, 1.0, 2.0]


async def test_openai_non_2xx_is_network_error(http) -> None:
    cfg = _cfg()
    cfg.tts.openai.api_key = "key"
    http.queue(text_response("bad things happened " * 40, 400))

    with pytest.raises(SpeechNetworkError) as info:
        await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("hi")

    message = str(info.value)
    assert "400" in message
    assert len(message) < 400


async def test_openai_missing_key(http) -> None:
    cfg = _cfg()
    with pytest.raises(SpeechConfigError, match="api_key"):
        await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("hi")
    assert http.calls == []


async def test_empty_text_is_config_error(http) -> None:
    cfg = _cfg()
    cfg.tts.openai.api_key = "key"
    with pytest.raises(SpeechConfigError, match="文本不能为空"):
        await OpenAIProvider(cfg.tts.openai, speech=cfg).synthesize("   ")
    assert http.calls == []


# ---------------------------------------------------------------------------
# MiMo
# ---------------------------------------------------------------------------


async def test_mimo_tts_request_and_parse(http) -> None:
    cfg = _cfg()
    cfg.tts.mimo.api_key = "mimo-key"
    cfg.tts.mimo.voice = "voice-x"
    payload = base64.b64encode(b"WAVDATA").decode("ascii")
    http.queue(json_response({"choices": [{"message": {"audio": {"data": payload}}}]}))

    audio, mime = await MiMoProvider(cfg.tts.mimo, speech=cfg).synthesize("你好呀")

    assert (audio, mime) == (b"WAVDATA", "audio/wav")
    method, url, kwargs = http.calls[0]
    assert url == "https://api.xiaomimimo.com/v1/chat/completions"
    assert kwargs["headers"]["api-key"] == "mimo-key"
    body = kwargs["json"]
    assert body["model"] == "mimo-v2.5-tts"
    assert body["messages"] == [{"role": "assistant", "content": "你好呀"}]
    assert body["audio"] == {"format": "wav", "voice": "voice-x"}


async def test_mimo_voice_clone_uses_data_uri(http, tmp_path: Path) -> None:
    refer = tmp_path / "ref.wav"
    refer.write_bytes(b"RIFFREF")
    cfg = _cfg()
    cfg.tts.mimo.api_key = "mimo-key"
    cfg.tts.mimo.refer_wav = str(refer)
    payload = base64.b64encode(b"AUDIO").decode("ascii")
    http.queue(json_response({"choices": [{"message": {"audio": {"data": payload}}}]}))

    await MiMoProvider(cfg.tts.mimo, speech=cfg).synthesize("hi")

    body = http.calls[0][2]["json"]
    assert body["model"] == VOICE_CLONE_MODEL
    expected = "data:audio/wav;base64," + base64.b64encode(b"RIFFREF").decode("ascii")
    assert body["audio"]["voice"] == expected


async def test_mimo_missing_reference_is_config_error(http, tmp_path: Path) -> None:
    cfg = _cfg()
    cfg.tts.mimo.api_key = "mimo-key"
    cfg.tts.mimo.refer_wav = str(tmp_path / "missing.wav")
    with pytest.raises(SpeechConfigError, match="参考音不存在"):
        await MiMoProvider(cfg.tts.mimo, speech=cfg).synthesize("hi")
    assert http.calls == []


async def test_mimo_bad_response_shape(http) -> None:
    cfg = _cfg()
    cfg.tts.mimo.api_key = "mimo-key"
    http.queue(json_response({"choices": []}))
    with pytest.raises(SpeechNetworkError, match="audio.data"):
        await MiMoProvider(cfg.tts.mimo, speech=cfg).synthesize("hi")


# ---------------------------------------------------------------------------
# DeepSeek
# ---------------------------------------------------------------------------


async def test_deepseek_tts_request_and_parse(http) -> None:
    cfg = _cfg()
    cfg.tts.deepseek.api_key = "ds-key"
    http.queue(audio_response(b"RIFFDATA", "audio/wav"))

    audio, mime = await DeepSeekTtsProvider(cfg.tts.deepseek, speech=cfg).synthesize("  你好  ")

    assert (audio, mime) == (b"RIFFDATA", "audio/wav")
    method, url, kwargs = http.calls[0]
    assert method == "POST"
    assert url == "https://api.deepseek.com/v1/tools/tts"
    assert kwargs["headers"] == {"Authorization": "Bearer ds-key"}
    assert kwargs["json"] == {
        "text": "你好",
        "voice_id": "stella",
        "format": "wav",
        "filter_markdown": True,
    }
    assert http.sleeps == []


async def test_deepseek_tts_options_and_pcm_mime(http) -> None:
    cfg = _cfg()
    cfg.tts.deepseek.api_key = "ds-key"
    cfg.tts.deepseek.voice_id = "tide"
    cfg.tts.deepseek.format = "pcm"
    cfg.tts.deepseek.filter_markdown = False
    http.queue(audio_response(b"PCM16", "audio/pcm"))

    audio, mime = await DeepSeekTtsProvider(cfg.tts.deepseek, speech=cfg).synthesize("hi")

    assert (audio, mime) == (b"PCM16", "audio/pcm")
    assert http.calls[0][2]["json"] == {
        "text": "hi",
        "voice_id": "tide",
        "format": "pcm",
        "filter_markdown": False,
    }


async def test_deepseek_tts_missing_key(http) -> None:
    cfg = _cfg()
    with pytest.raises(SpeechConfigError, match="api_key"):
        await DeepSeekTtsProvider(cfg.tts.deepseek, speech=cfg).synthesize("hi")
    assert http.calls == []


async def test_deepseek_tts_empty_audio(http) -> None:
    cfg = _cfg()
    cfg.tts.deepseek.api_key = "ds-key"
    http.queue(audio_response(b"", "audio/wav"))
    with pytest.raises(SpeechNetworkError, match="空音频"):
        await DeepSeekTtsProvider(cfg.tts.deepseek, speech=cfg).synthesize("hi")


# ---------------------------------------------------------------------------
# Edge
# ---------------------------------------------------------------------------


async def test_edge_synthesize_with_fake_module(monkeypatch, http) -> None:
    communicate_cls = install_fake_edge(monkeypatch)
    cfg = _cfg()

    audio, mime = await EdgeProvider(cfg.tts.edge, speech=cfg).synthesize("你好")

    assert (audio, mime) == (b"ID3fake", "audio/mpeg")
    assert len(communicate_cls.created) == 1
    instance = communicate_cls.created[0]
    assert instance.text == "你好"
    assert instance.voice == "zh-CN-XiaoxiaoNeural"
    assert instance.rate == "+0%"
    assert instance.pitch == "+0Hz"


async def test_edge_missing_dependency(monkeypatch, http) -> None:
    monkeypatch.setitem(sys.modules, "edge_tts", None)
    cfg = _cfg()
    with pytest.raises(SpeechUnavailableError, match="pip install liorium"):
        await EdgeProvider(cfg.tts.edge, speech=cfg).synthesize("hi")


async def test_edge_429_retries(monkeypatch, http) -> None:
    class RateLimited(Exception):
        status = 429

    communicate_cls = install_fake_edge(
        monkeypatch, failures=[RateLimited("429"), RateLimited("429")]
    )
    cfg = _cfg()

    audio, _ = await EdgeProvider(cfg.tts.edge, speech=cfg).synthesize("hi")

    assert audio == b"ID3fake"
    assert len(communicate_cls.created) == 3
    assert http.sleeps == [0.5, 1.0]


async def test_edge_invalid_rate(monkeypatch) -> None:
    install_fake_edge(monkeypatch)
    cfg = _cfg()
    cfg.tts.edge.rate = "fast"
    with pytest.raises(SpeechConfigError, match="rate"):
        await EdgeProvider(cfg.tts.edge, speech=cfg).synthesize("hi")


# ---------------------------------------------------------------------------
# FaustBot Cloud
# ---------------------------------------------------------------------------


def _cloud_cfg(tmp_path: Path):
    refer = tmp_path / "ref.wav"
    refer.write_bytes(b"RIFFREF")
    cfg = _cfg()
    cfg.tts.faustbot_cloud.base_url = "https://cloud.test/"
    cfg.tts.faustbot_cloud.service_key = "svc-key-1234"
    cfg.tts.faustbot_cloud.refer_wav = str(refer)
    cfg.tts.faustbot_cloud.prompt_text = "参考文本"
    cfg.tts.faustbot_cloud.prompt_language = "zh"
    return cfg


async def test_cloud_missing_base_url(http, tmp_path: Path) -> None:
    cfg = _cloud_cfg(tmp_path)
    cfg.tts.faustbot_cloud.base_url = ""
    with pytest.raises(SpeechConfigError, match="base_url"):
        await CloudTtsProvider(cfg.tts.faustbot_cloud, speech=cfg).synthesize("hi")
    assert http.calls == []


async def test_cloud_missing_reference(http) -> None:
    cfg = _cfg()
    cfg.tts.faustbot_cloud.base_url = "https://cloud.test"
    cfg.tts.faustbot_cloud.service_key = "svc"
    with pytest.raises(SpeechConfigError, match="参考音"):
        await CloudTtsProvider(cfg.tts.faustbot_cloud, speech=cfg).synthesize("hi")


async def test_cloud_uploads_reference_then_synthesizes(http, tmp_path: Path) -> None:
    cfg = _cloud_cfg(tmp_path)
    provider = CloudTtsProvider(cfg.tts.faustbot_cloud, speech=cfg)
    http.queue(
        text_response("", 404),
        json_response({"refer_hash": "rh-1"}),
        audio_response(b"WAV", "audio/wav"),
    )

    audio, mime = await provider.synthesize("你好", lang="ja")

    assert (audio, mime) == (b"WAV", "audio/wav")
    assert http.calls[0][0] == "GET"
    assert http.calls[0][1].startswith("https://cloud.test/v1/references/by-signature/")
    assert http.calls[0][2]["headers"] == {"Authorization": "Bearer svc-key-1234"}

    upload = http.calls[1]
    assert upload[1] == "https://cloud.test/v1/references"
    assert upload[2]["files"]["file"][0] == "ref.wav"
    assert upload[2]["files"]["file"][1] == b"RIFFREF"
    assert upload[2]["data"] == {"prompt_text": "参考文本", "prompt_language": "zh"}
    assert upload[2]["headers"] == {"Authorization": "Bearer svc-key-1234"}

    tts = http.calls[2]
    assert tts[1] == "https://cloud.test/v1/tts"
    assert tts[2]["json"] == {
        "refer_hash": "rh-1",
        "text": "你好",
        "text_language": "ja",
    }
    assert tts[2]["headers"] == {"Authorization": "Bearer svc-key-1234"}


async def test_cloud_reference_cache_hit(http, tmp_path: Path) -> None:
    cfg = _cloud_cfg(tmp_path)
    provider = CloudTtsProvider(cfg.tts.faustbot_cloud, speech=cfg)
    http.queue(
        text_response("", 404),
        json_response({"refer_hash": "rh-1"}),
        audio_response(b"WAV", "audio/wav"),
    )
    await provider.synthesize("第一次")

    http.queue(audio_response(b"WAV2", "audio/wav"))
    audio, _ = await provider.synthesize("第二次")

    assert audio == b"WAV2"
    assert len(http.calls) == 4
    assert http.calls[-1][1] == "https://cloud.test/v1/tts"


async def test_cloud_signature_lookup_hit_skips_upload(http, tmp_path: Path) -> None:
    cfg = _cloud_cfg(tmp_path)
    provider = CloudTtsProvider(cfg.tts.faustbot_cloud, speech=cfg)
    http.queue(
        json_response({"refer_hash": "rh-existing"}),
        audio_response(b"WAV", "audio/wav"),
    )

    await provider.synthesize("hi")

    assert len(http.calls) == 2
    assert http.calls[1][2]["json"]["refer_hash"] == "rh-existing"
    assert http.calls[1][2]["json"]["text_language"] == "zh"


async def test_cloud_missing_service_key(http, tmp_path: Path) -> None:
    cfg = _cloud_cfg(tmp_path)
    cfg.tts.faustbot_cloud.service_key = ""
    with pytest.raises(SpeechConfigError, match="service_key"):
        await CloudTtsProvider(cfg.tts.faustbot_cloud, speech=cfg).synthesize("hi")


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


async def test_factory_dispatches_by_config(http, monkeypatch) -> None:
    cfg = _cfg()
    cfg.tts.provider = "openai"
    cfg.tts.openai.api_key = "key"
    http.queue(audio_response(b"OK"))

    audio, mime = await synthesize("hi", config=cfg)

    assert (audio, mime) == (b"OK", "audio/mpeg")
    assert http.calls[0][1] == "https://api.openai.com/v1/audio/speech"


def test_get_tts_unknown_provider() -> None:
    cfg = _cfg()
    with pytest.raises(SpeechConfigError, match="未知 TTS provider"):
        get_tts("nope", cfg)


def test_get_tts_returns_named_provider() -> None:
    cfg = _cfg()
    assert get_tts("edge", cfg).name == "edge"
    assert get_tts("mimo", cfg).name == "mimo"
    assert get_tts("deepseek", cfg).name == "deepseek"
    assert get_tts("faustbot_cloud", cfg).name == "faustbot_cloud"


async def test_empty_text_via_entrypoint(http) -> None:
    cfg = _cfg()
    with pytest.raises(SpeechConfigError, match="文本不能为空"):
        await synthesize("  ", config=cfg)
    assert http.calls == []
