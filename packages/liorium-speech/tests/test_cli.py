"""CLI 测试：退出码、--json 稳定字段、密钥打码与配置落盘。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from liorium.speech import cli
from liorium.speech.config import config_path, load_config, save_config
from liorium.speech.errors import SpeechNetworkError


def _write_config(**sections) -> Path:
    cfg = load_config()
    for dotted, value in sections.items():
        node = cfg
        keys = dotted.split("__")
        for key in keys[:-1]:
            node = getattr(node, key)
        setattr(node, keys[-1], value)
    save_config(cfg)
    return config_path()


def test_config_show_json_masks_key(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    _write_config(tts__provider="openai")
    monkeypatch.setenv("LIORIUM_SPEECH_OPENAI_KEY", "sk-very-secret-9999")

    assert cli.main(["config", "show", "--json"]) == 0

    out = capsys.readouterr().out
    assert "sk-very-secret-9999" not in out
    payload = json.loads(out)
    assert payload["tts"]["provider"] == "openai"
    assert payload["tts"]["openai"]["api_key"] == "***9999"
    assert payload["asr"]["openai"]["api_key"] == "***9999"


def test_config_show_human_masks_key(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    monkeypatch.setenv("LIORIUM_SPEECH_OPENAI_KEY", "sk-human-secret-4321")

    assert cli.main(["config", "show"]) == 0

    out = capsys.readouterr().out
    assert "sk-human-secret-4321" not in out
    assert "***4321" in out
    assert "配置文件:" in out


def test_config_set_persists_provider(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config", "set", "tts.provider", "edge"]) == 0

    cfg = load_config()
    assert cfg.tts.provider == "edge"
    assert "tts.provider" in capsys.readouterr().out


def test_config_set_json_value_types(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config", "set", "tts.gpt_sovits.port", "7000"]) == 0
    assert cli.main(["config", "set", "tts.gpt_sovits.auto_start", "false"]) == 0

    cfg = load_config()
    assert cfg.tts.gpt_sovits.port == 7000
    assert cfg.tts.gpt_sovits.auto_start is False


def test_config_set_secret_prints_mask(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config", "set", "tts.openai.api_key", "sk-full-secret-7777"]) == 0

    out = capsys.readouterr().out
    assert "sk-full-secret-7777" not in out
    assert "***7777" in out
    # 落盘的仍是完整密钥（供 provider 使用）。
    assert load_config().tts.openai.api_key == "sk-full-secret-7777"


def test_config_set_unknown_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config", "set", "tts.nope", "1"]) == 1
    err = capsys.readouterr().err
    assert "未知配置项" in err
    assert "tts.provider" in err


def test_config_set_invalid_provider(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["config", "set", "tts.provider", "azure"]) == 1
    err = capsys.readouterr().err
    assert "tts.provider" in err
    # 失败不落盘。
    assert load_config().tts.provider == "gpt-sovits"


def test_usage_error_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["bogus"]) == 1
    assert "参数错误" in capsys.readouterr().err


def test_doctor_json_structure(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload["ok"], bool)
    names = [check["name"] for check in payload["checks"]]
    assert "python" in names
    assert "httpx" in names
    assert "tts.provider" in names
    assert "asr.provider" in names
    for check in payload["checks"]:
        assert set(check) == {"name", "ok", "detail"}
        assert isinstance(check["ok"], bool)
        assert isinstance(check["detail"], str)
    python_check = payload["checks"][names.index("python")]
    assert python_check["ok"] is True


def test_doctor_does_not_leak_key(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    monkeypatch.setenv("LIORIUM_SPEECH_TTS_PROVIDER", "openai")
    monkeypatch.setenv("LIORIUM_SPEECH_OPENAI_KEY", "sk-doctor-secret-1212")

    assert cli.main(["doctor", "--json"]) == 0
    json_out = capsys.readouterr().out
    assert "sk-doctor-secret-1212" not in json_out

    assert cli.main(["doctor"]) == 0
    human_out = capsys.readouterr().out
    assert "sk-doctor-secret-1212" not in human_out
    assert "[ok]" in human_out


def test_doctor_reports_missing_deepseek_key(
    capsys: pytest.CaptureFixture[str], monkeypatch
) -> None:
    monkeypatch.setenv("LIORIUM_SPEECH_TTS_PROVIDER", "deepseek")
    monkeypatch.setenv("LIORIUM_SPEECH_ASR_PROVIDER", "deepseek")
    monkeypatch.delenv("LIORIUM_SPEECH_DEEPSEEK_KEY", raising=False)

    assert cli.main(["doctor", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    checks = {check["name"]: check for check in payload["checks"]}
    assert checks["tts.provider"]["ok"] is False
    assert "tts.deepseek.api_key" in checks["tts.provider"]["detail"]
    assert checks["asr.provider"]["ok"] is False
    assert "asr.deepseek.api_key" in checks["asr.provider"]["detail"]


def _install_fake_service(monkeypatch, *, status=None, start=None, stop=None):
    pkg = types.ModuleType("liorium.speech.gpt_sovits")
    pkg.__path__ = []  # type: ignore[attr-defined]
    service_module = types.ModuleType("liorium.speech.gpt_sovits.service")

    class FakeService:
        def __init__(self, cfg, *, speech=None):
            self.cfg = cfg
            self.speech = speech

        async def status(self):
            return status

        async def start(self):
            return start

        async def stop(self):
            return stop

    service_module.GptSovitsService = FakeService  # type: ignore[attr-defined]
    pkg.service = service_module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liorium.speech.gpt_sovits", pkg)
    monkeypatch.setitem(sys.modules, "liorium.speech.gpt_sovits.service", service_module)
    import liorium.speech

    monkeypatch.setattr(liorium.speech, "gpt_sovits", pkg, raising=False)


def test_tts_status_prints_mapping(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    _install_fake_service(monkeypatch, status={"running": False, "port": 5000})

    assert cli.main(["tts", "status"]) == 0

    out = capsys.readouterr().out
    assert "running: False" in out
    assert "port: 5000" in out


def test_tts_failure_maps_to_exit_2(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    async def broken():
        raise SpeechNetworkError("端口被占用")

    _install_fake_service(monkeypatch, status=None)
    import liorium.speech.gpt_sovits.service as service_module  # type: ignore

    service_module.GptSovitsService.status = lambda self: broken()  # type: ignore[attr-defined]

    assert cli.main(["tts", "status"]) == 2
    assert "端口被占用" in capsys.readouterr().err


def test_tts_missing_module_is_unavailable(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    # 父包存在但 service 子模块缺失 → 惰性导入失败 → 退出码 2。
    pkg = types.ModuleType("liorium.speech.gpt_sovits")
    pkg.__path__ = []  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "liorium.speech.gpt_sovits", pkg)
    monkeypatch.delitem(sys.modules, "liorium.speech.gpt_sovits.service", raising=False)
    import liorium.speech

    monkeypatch.setattr(liorium.speech, "gpt_sovits", pkg, raising=False)

    assert cli.main(["tts", "status"]) == 2
    assert "不可用" in capsys.readouterr().err
