"""配置层测试：默认值、环境变量覆盖、校验、原子写与打码。"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from liorium.speech.config import (
    SpeechConfig,
    config_path,
    leaf_paths,
    load_config,
    mask_secret,
    masked_view,
    save_config,
)
from liorium.speech.errors import SpeechConfigError


def test_defaults_match_plan() -> None:
    cfg = load_config()
    assert cfg.tts.provider == "gpt-sovits"
    assert cfg.tts.gpt_sovits.model_dump() == {
        "root": "~/.liorium/components/tts-hub",
        "variant": "standard",
        "model": "v5turbo",
        "port": 5000,
        "device": "cuda",
        "refer_wav": "",
        "prompt_text": "",
        "prompt_language": "zh",
        "auto_start": True,
    }
    assert cfg.tts.edge.model_dump() == {
        "voice": "zh-CN-XiaoxiaoNeural",
        "rate": "0%",
        "pitch": "0%",
    }
    assert cfg.tts.openai.base_url == "https://api.openai.com/v1"
    assert cfg.tts.openai.api_key == ""
    assert cfg.tts.openai.model == "gpt-4o-mini-tts"
    assert cfg.tts.openai.voice == "alloy"
    assert cfg.tts.openai.format == "mp3"
    assert cfg.tts.mimo.api_key == ""
    assert cfg.tts.mimo.model == "mimo-v2.5-tts"
    assert cfg.tts.mimo.voice == ""
    assert cfg.tts.mimo.format == "wav"
    assert cfg.tts.mimo.refer_wav == ""
    assert cfg.tts.deepseek.model_dump() == {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "voice_id": "stella",
        "format": "wav",
        "filter_markdown": True,
        "timeout_seconds": 600.0,
    }
    assert cfg.tts.faustbot_cloud.base_url == ""
    assert cfg.tts.faustbot_cloud.service_key == ""

    assert cfg.asr.provider == "funasr"
    assert cfg.asr.funasr.model == "FunAudioLLM/Fun-ASR-Nano-2512"
    assert cfg.asr.funasr.device == "auto"
    assert cfg.asr.whisper.model_dump() == {
        "model": "small",
        "device": "auto",
        "language": "",
        "initial_prompt": "",
    }
    assert cfg.asr.openai.model == "whisper-1"
    assert cfg.asr.openai.response_format == "json"
    assert cfg.asr.openai.base_url == "https://api.openai.com/v1"
    assert cfg.asr.mimo.model == "mimo-v2.5-asr"
    assert cfg.asr.mimo.language == "auto"
    assert cfg.asr.deepseek.model_dump() == {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "timeout_seconds": 600.0,
    }
    assert cfg.asr.faustbot_cloud.base_url == ""


def test_config_path_uses_liorium_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("LIORIUM_HOME", str(home))
    monkeypatch.delenv("LIORIUM_SPEECH_CONFIG", raising=False)
    assert config_path() == home / "speech.json"


def test_config_path_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "custom" / "speech.json"
    monkeypatch.setenv("LIORIUM_SPEECH_CONFIG", str(target))
    assert config_path() == target


def test_missing_file_returns_defaults() -> None:
    cfg = load_config()
    assert isinstance(cfg, SpeechConfig)
    assert cfg.tts.provider == "gpt-sovits"
    assert not config_path().exists()


def test_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "speech.json"
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LIORIUM_SPEECH_CONFIG", str(target))
    monkeypatch.setenv("LIORIUM_SPEECH_TTS_PROVIDER", "edge")
    monkeypatch.setenv("LIORIUM_SPEECH_ASR_PROVIDER", "whisper")
    monkeypatch.setenv("LIORIUM_SPEECH_GPT_SOVITS_ROOT", "D:/gpt-sovits")
    monkeypatch.setenv("LIORIUM_SPEECH_OPENAI_BASE_URL", "https://proxy.test/v1")
    monkeypatch.setenv("LIORIUM_SPEECH_OPENAI_KEY", "sk-openai-1234")
    monkeypatch.setenv("LIORIUM_SPEECH_MIMO_KEY", "mimo-key")
    monkeypatch.setenv("LIORIUM_SPEECH_DEEPSEEK_BASE_URL", "https://ds-proxy.test/v1")
    monkeypatch.setenv("LIORIUM_SPEECH_DEEPSEEK_KEY", "ds-key")
    monkeypatch.setenv("LIORIUM_SPEECH_FAUSTBOT_BASE_URL", "https://cloud.test")
    monkeypatch.setenv("LIORIUM_SPEECH_FAUSTBOT_SERVICE_KEY", "svc-key")

    cfg = load_config()
    assert cfg.tts.provider == "edge"
    assert cfg.asr.provider == "whisper"
    assert cfg.tts.gpt_sovits.root == "D:/gpt-sovits"
    assert cfg.tts.openai.base_url == "https://proxy.test/v1"
    assert cfg.asr.openai.base_url == "https://proxy.test/v1"
    assert cfg.tts.openai.api_key == "sk-openai-1234"
    assert cfg.asr.openai.api_key == "sk-openai-1234"
    assert cfg.tts.mimo.api_key == "mimo-key"
    assert cfg.asr.mimo.api_key == "mimo-key"
    assert cfg.tts.deepseek.base_url == "https://ds-proxy.test/v1"
    assert cfg.asr.deepseek.base_url == "https://ds-proxy.test/v1"
    assert cfg.tts.deepseek.api_key == "ds-key"
    assert cfg.asr.deepseek.api_key == "ds-key"
    assert cfg.tts.faustbot_cloud.base_url == "https://cloud.test"
    assert cfg.asr.faustbot_cloud.base_url == "https://cloud.test"
    assert cfg.tts.faustbot_cloud.service_key == "svc-key"
    assert cfg.asr.faustbot_cloud.service_key == "svc-key"


def test_empty_env_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "speech.json"
    target.write_text(json.dumps({"tts": {"openai": {"api_key": "from-file"}}}), encoding="utf-8")
    monkeypatch.setenv("LIORIUM_SPEECH_OPENAI_KEY", "")
    cfg = load_config(target)
    assert cfg.tts.openai.api_key == ""


def test_invalid_json_reports_path(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text("{not json", encoding="utf-8")
    with pytest.raises(SpeechConfigError) as info:
        load_config(target)
    message = str(info.value)
    assert str(target) in message
    assert "JSON" in message


def test_top_level_not_object(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(SpeechConfigError, match="顶层必须是 JSON 对象"):
        load_config(target)


def test_invalid_provider_reports_field(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text(json.dumps({"tts": {"provider": "nope"}}), encoding="utf-8")
    with pytest.raises(SpeechConfigError) as info:
        load_config(target)
    message = str(info.value)
    assert "tts.provider" in message
    assert "不支持的 provider" in message


def test_invalid_asr_provider_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "speech.json"
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LIORIUM_SPEECH_ASR_PROVIDER", "azure")
    with pytest.raises(SpeechConfigError, match="asr.provider"):
        load_config(target)


def test_deepseek_invalid_tts_format(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text(json.dumps({"tts": {"deepseek": {"format": "mp3"}}}), encoding="utf-8")
    with pytest.raises(SpeechConfigError, match="tts.deepseek.format"):
        load_config(target)


def test_unknown_field_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text(json.dumps({"tts": {"unknown": 1}}), encoding="utf-8")
    with pytest.raises(SpeechConfigError) as info:
        load_config(target)
    assert "tts.unknown" in str(info.value)


def test_openai_asr_response_format_accepts_verbose_json(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text(
        json.dumps({"asr": {"openai": {"response_format": " VERBOSE_JSON "}}}),
        encoding="utf-8",
    )

    assert load_config(target).asr.openai.response_format == "verbose_json"


def test_openai_asr_response_format_rejects_unknown(tmp_path: Path) -> None:
    target = tmp_path / "speech.json"
    target.write_text(
        json.dumps({"asr": {"openai": {"response_format": "srt"}}}),
        encoding="utf-8",
    )

    with pytest.raises(SpeechConfigError, match="asr.openai.response_format"):
        load_config(target)


def test_save_config_roundtrip_and_atomic(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "speech.json"
    cfg = load_config()
    cfg.tts.provider = "edge"
    cfg.tts.gpt_sovits.port = 6123
    cfg.asr.openai.response_format = "verbose_json"
    save_config(cfg, target)

    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8"))["tts"]["gpt_sovits"]["port"] == 6123
    assert load_config(target).tts.provider == "edge"
    assert load_config(target).asr.openai.response_format == "verbose_json"
    leftovers = list(target.parent.glob("*.tmp")) + list(target.parent.glob(".speech.json.*"))
    assert leftovers == []
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_masked_view_masks_secrets() -> None:
    cfg = load_config()
    cfg.tts.openai.api_key = "sk-super-secret-9876"
    cfg.asr.openai.api_key = "sk-asr-secret-4321"
    cfg.tts.faustbot_cloud.service_key = "svc-secret-5555"
    cfg.tts.mimo.refer_wav = "C:/voices/ref.wav"

    view = masked_view(cfg)
    dumped = json.dumps(view)
    assert "sk-super-secret-9876" not in dumped
    assert "sk-asr-secret-4321" not in dumped
    assert "svc-secret-5555" not in dumped
    assert view["tts"]["openai"]["api_key"] == "***9876"
    assert view["asr"]["openai"]["api_key"] == "***4321"
    assert view["tts"]["faustbot_cloud"]["service_key"] == "***5555"
    # refer_wav 不是密钥，原样保留；空密钥保持空串。
    assert view["tts"]["mimo"]["refer_wav"] == "C:/voices/ref.wav"
    assert view["tts"]["mimo"]["api_key"] == ""


def test_mask_secret_shapes() -> None:
    assert mask_secret("") == ""
    assert mask_secret("ab") == "***"
    assert mask_secret("abcd") == "***"
    assert mask_secret("sk-abcdefgh1234") == "***1234"


def test_leaf_paths_cover_sections() -> None:
    paths = leaf_paths()
    assert "tts.provider" in paths
    assert "tts.openai.api_key" in paths
    assert "tts.faustbot_cloud.service_key" in paths
    assert "asr.whisper.initial_prompt" in paths
    assert "asr.openai.response_format" in paths
    assert len(paths) == len(set(paths))
