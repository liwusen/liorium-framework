"""GPT-SoVITS 服务管理与 TTS provider：复用/启停、请求体、错误映射。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from liorium.speech.errors import (
    SpeechConfigError,
    SpeechNetworkError,
    SpeechUnavailableError,
)
from liorium.speech.gpt_sovits import service as service_mod
from liorium.speech.providers import gpt_sovits as provider_mod


@pytest.fixture(autouse=True)
def _windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "_is_windows", lambda: True)


def _write(path: Path, data: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_install(root: Path) -> Path:
    _write(root / "api.py", b"# api")
    _write(root / "runtime" / "python.exe", b"exe")
    return root


def _cfg(root: Path, **overrides: Any) -> SimpleNamespace:
    values = {
        "root": str(root),
        "port": 5123,
        "device": "cpu",
        "model": "v5turbo",
        "variant": "standard",
        "refer_wav": "",
        "prompt_text": "",
        "prompt_language": "zh",
        "auto_start": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeProcess:
    instances: list["FakeProcess"] = []

    def __init__(self, args: list[str], *, exit_code: int | None = None, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.pid = 9000 + len(FakeProcess.instances)
        self.returncode = exit_code
        self.terminated = False
        self.killed = False
        FakeProcess.instances.append(self)

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return int(self.returncode or 0)


def test_status_adopts_listening_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _make_install(tmp_path / "install")
    monkeypatch.setattr(service_mod, "_is_port_open", lambda port: True)
    monkeypatch.setattr(service_mod, "_listening_pid", lambda port: 4321)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("端口已监听时不应拉起子进程")

    monkeypatch.setattr(service_mod.subprocess, "Popen", _boom)
    service = service_mod.GptSovitsService(_cfg(root))

    status = asyncio.run(service.status())
    started = asyncio.run(service.start())

    assert status["running"] is True
    assert status["pid"] == 4321
    assert status["owns_process"] is False
    assert started["owns_process"] is False
    assert "复用" in started["detail"]
    # 复用的服务不会被 stop 杀掉
    stopped = asyncio.run(service.stop())
    assert stopped["owns_process"] is False


def test_start_spawns_owned_process_and_stop_kills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _make_install(tmp_path / "install")
    probes = [False, True]
    monkeypatch.setattr(
        service_mod,
        "_is_port_open",
        lambda port: probes.pop(0) if probes else True,
    )
    monkeypatch.setattr(service_mod, "_listening_pid", lambda port: None)
    FakeProcess.instances = []
    monkeypatch.setattr(service_mod.subprocess, "Popen", FakeProcess)
    service = service_mod.GptSovitsService(_cfg(root))

    status = asyncio.run(service.start(timeout=1.0))

    proc = FakeProcess.instances[0]
    assert proc.args[0] == str(root / "runtime" / "python.exe")
    assert proc.args[1:3] == ["api.py", "-p"]
    assert proc.args[3] == "5123"
    assert proc.args[4] == "-d"
    assert proc.args[5] == "cpu"
    assert proc.args[6:] == ["--bind_addr", "127.0.0.1"]
    assert Path(proc.kwargs["cwd"]) == root
    assert status["running"] is True
    assert status["owns_process"] is True
    assert status["pid"] == proc.pid

    stopped = asyncio.run(service.stop())
    assert proc.terminated is True
    assert stopped["owns_process"] is False
    assert service._proc is None


def test_start_passes_v5_weights_explicitly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """V5 安装必须显式 ``-s/-g``，否则 api.py 回落到包内默认权重（音色不对）。"""
    root = _make_install(tmp_path / "install")
    _write(root / "GPT_SoVITS" / "module" / "models_v5.py", b"# v5")
    sovits = _write(
        root / "GPT_SoVITS" / "pretrained_models" / "gsv-v5-pretrained" / "s2Gv5turbo.pth",
        b"sovits",
    )
    _write(
        root / "GPT_SoVITS" / "pretrained_models" / "gsv-v5-pretrained" / "s2Gv5dev.pth",
        b"dev",
    )
    gpt = _write(root / "GPT_SoVITS" / "pretrained_models" / "s1v3.ckpt", b"gpt")
    probes = [False, True]
    monkeypatch.setattr(
        service_mod, "_is_port_open", lambda port: probes.pop(0) if probes else True
    )
    monkeypatch.setattr(service_mod, "_listening_pid", lambda port: None)
    FakeProcess.instances = []
    monkeypatch.setattr(service_mod.subprocess, "Popen", FakeProcess)
    service = service_mod.GptSovitsService(_cfg(root, model="v5turbo"))

    asyncio.run(service.start(timeout=1.0))

    args = FakeProcess.instances[0].args
    assert args[-4:] == ["-s", str(sovits), "-g", str(gpt)]


def test_ownership_persists_across_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI 是短进程：归属记录落盘后，新进程的 status/stop 仍认得出「自己拉起的」。"""
    root = _make_install(tmp_path / "install")
    probes = [False, True]
    monkeypatch.setattr(
        service_mod, "_is_port_open", lambda port: probes.pop(0) if probes else True
    )
    FakeProcess.instances = []
    monkeypatch.setattr(service_mod.subprocess, "Popen", FakeProcess)

    first = service_mod.GptSovitsService(_cfg(root))
    asyncio.run(first.start(timeout=1.0))
    pid = FakeProcess.instances[0].pid
    monkeypatch.setattr(service_mod, "_listening_pid", lambda port: pid)
    state = service_mod._read_owner_state(5123)
    assert state and state["pid"] == pid and state["root"] == str(root)

    # 模拟下一次 CLI 调用：新实例没有内存句柄，只能靠归属记录。
    terminated: list[int] = []
    monkeypatch.setattr(service_mod, "_terminate_pid", lambda pid: terminated.append(pid) or True)
    second = service_mod.GptSovitsService(_cfg(root))
    status = second.status_sync()
    assert status["owns_process"] is True
    assert status["pid"] == pid

    stopped = asyncio.run(second.stop())
    assert terminated == [pid]
    assert stopped["owns_process"] is False
    assert service_mod._read_owner_state(5123) is None


def test_ownership_state_for_other_root_is_not_adopted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """归属记录的 root 对不上（另一套安装 / 端口被别人占了）时不认领、不误杀。"""
    root = _make_install(tmp_path / "install")
    other = _make_install(tmp_path / "other")
    service_mod._write_owner_state(5123, pid=999, root=str(other))
    monkeypatch.setattr(service_mod, "_is_port_open", lambda port: True)
    monkeypatch.setattr(service_mod, "_listening_pid", lambda port: 999)
    terminated: list[int] = []
    monkeypatch.setattr(service_mod, "_terminate_pid", lambda pid: terminated.append(pid) or True)

    service = service_mod.GptSovitsService(_cfg(root))
    assert service.status_sync()["owns_process"] is False
    asyncio.run(service.stop())
    assert terminated == []
    assert service_mod._read_owner_state(5123) is not None


def test_start_reports_early_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _make_install(tmp_path / "install")
    monkeypatch.setattr(service_mod, "_is_port_open", lambda port: False)
    FakeProcess.instances = []

    def _spawn(args: list[str], **kwargs: Any) -> FakeProcess:
        return FakeProcess(args, exit_code=7, **kwargs)

    monkeypatch.setattr(service_mod.subprocess, "Popen", _spawn)
    service = service_mod.GptSovitsService(_cfg(root))

    with pytest.raises(SpeechUnavailableError, match="提前退出"):
        asyncio.run(service.start(timeout=0.05))
    assert service._proc is None


def test_start_requires_install_and_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(service_mod, "_is_port_open", lambda port: False)
    missing = service_mod.GptSovitsService(_cfg(tmp_path / "nothing"))
    with pytest.raises(SpeechUnavailableError, match="未找到"):
        asyncio.run(missing.start(timeout=0.1))

    root = tmp_path / "install"
    _write(root / "api.py")
    no_runtime = service_mod.GptSovitsService(_cfg(root))
    with pytest.raises(SpeechUnavailableError, match="runtime"):
        asyncio.run(no_runtime.start(timeout=0.1))


def test_synthesize_posts_text_language_and_parses_audio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _make_install(tmp_path / "install")
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        calls.append((url, kwargs))
        return httpx.Response(
            200,
            content=b"RIFFwav",
            headers={"content-type": "audio/x-wav"},
        )

    monkeypatch.setattr(service_mod, "http_post", fake_post)
    service = service_mod.GptSovitsService(_cfg(root))

    audio, mime = asyncio.run(service.synthesize("你好", "ja"))

    assert audio == b"RIFFwav"
    assert mime == "audio/x-wav"
    url, kwargs = calls[0]
    assert url == "http://127.0.0.1:5123/"
    assert kwargs["json"] == {"text": "你好", "text_language": "ja"}


def test_synthesize_maps_http_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = service_mod.GptSovitsService(_cfg(_make_install(tmp_path / "install")))

    async def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(500, text="boom")

    monkeypatch.setattr(service_mod, "http_post", fake_post)
    with pytest.raises(SpeechNetworkError, match="500"):
        asyncio.run(service.synthesize("hi"))


def test_ensure_reference_posts_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    refer = _write(tmp_path / "ref.wav", b"wav")
    calls: list[dict[str, Any]] = []

    async def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(service_mod, "http_post", fake_post)
    service = service_mod.GptSovitsService(
        _cfg(_make_install(tmp_path / "install"), prompt_text="参考文本")
    )

    asyncio.run(service.ensure_reference(refer))

    assert calls[0]["url"].endswith("/change_refer")
    assert calls[0]["json"] == {
        "refer_wav_path": str(refer),
        "prompt_text": "参考文本",
        "prompt_language": "zh",
    }

    with pytest.raises(SpeechConfigError, match="不存在"):
        asyncio.run(service.ensure_reference(tmp_path / "missing.wav"))


# ── provider ────────────────────────────────────────────────


class FakeService:
    instances: list["FakeService"] = []

    def __init__(self, cfg: Any, *, speech: Any = None) -> None:
        self.cfg = cfg
        self.speech = speech
        self.port = int(getattr(cfg, "port", 5000))
        self.running = False
        self.started = 0
        self.references: list[tuple[str, str, str]] = []
        self.synthesized: list[tuple[str, str | None]] = []
        FakeService.instances.append(self)

    def status_sync(self) -> dict[str, Any]:
        return {"running": self.running, "port": self.port}

    async def start(self, **kwargs: Any) -> dict[str, Any]:
        self.started += 1
        self.running = True
        return {"running": True, "port": self.port}

    async def ensure_reference(
        self, refer_wav: str, prompt_text: str, prompt_language: str
    ) -> None:
        self.references.append((refer_wav, prompt_text, prompt_language))

    async def synthesize(self, text: str, lang: str | None = None) -> tuple[bytes, str]:
        self.synthesized.append((text, lang))
        return b"wav", "audio/wav"


@pytest.fixture
def fake_service(monkeypatch: pytest.MonkeyPatch) -> type[FakeService]:
    FakeService.instances = []
    provider_mod.reset_service_cache()
    monkeypatch.setattr(provider_mod, "GptSovitsService", FakeService)
    yield FakeService
    provider_mod.reset_service_cache()


def _provider_cfg(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    refer = _write(tmp_path / "ref.wav", b"wav")
    return _cfg(
        tmp_path / "install",
        refer_wav=str(refer),
        prompt_text="参考文本",
        **overrides,
    )


def test_provider_requires_running_service_when_auto_start_off(
    fake_service: type[FakeService], tmp_path: Path
) -> None:
    provider = provider_mod.GptSovitsProvider(_provider_cfg(tmp_path, auto_start=False), speech=None)
    with pytest.raises(SpeechUnavailableError, match="未运行"):
        asyncio.run(provider.synthesize("hi"))
    assert fake_service.instances[0].started == 0


def test_provider_starts_sets_reference_and_synthesizes(
    fake_service: type[FakeService], tmp_path: Path
) -> None:
    provider = provider_mod.GptSovitsProvider(_provider_cfg(tmp_path), speech=None)

    audio, mime = asyncio.run(provider.synthesize("  你好  ", "ja"))

    service = fake_service.instances[0]
    assert service.started == 1
    assert service.references == [
        (str(tmp_path / "ref.wav"), "参考文本", "zh")
    ]
    assert service.synthesized == [("你好", "ja")]
    assert (audio, mime) == (b"wav", "audio/wav")


def test_provider_caches_service_per_root(
    fake_service: type[FakeService], tmp_path: Path
) -> None:
    cfg = _provider_cfg(tmp_path, auto_start=False)
    first = provider_mod.GptSovitsProvider(cfg, speech=None)
    second = provider_mod.GptSovitsProvider(cfg, speech=None)

    assert provider_mod.get_service(first.cfg) is provider_mod.get_service(second.cfg)
    assert len(fake_service.instances) == 1

    provider_mod.reset_service_cache()
    provider_mod.get_service(first.cfg)
    assert len(fake_service.instances) == 2


def test_provider_warns_when_synthesis_overlaps(
    fake_service: type[FakeService],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """同一端口并发合成：不排队、不报错，但记一条 warning。"""
    provider = provider_mod.GptSovitsProvider(_provider_cfg(tmp_path), speech=None)
    service = provider_mod.get_service(provider.cfg)
    service.running = True
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow(text: str, lang: str | None = None) -> tuple[bytes, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return b"wav", "audio/wav"

    service.synthesize = slow  # type: ignore[method-assign]

    async def main() -> None:
        first = asyncio.create_task(provider.synthesize("一"))
        await entered.wait()
        second = asyncio.create_task(provider.synthesize("二"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

    with caplog.at_level("WARNING", logger="liorium.speech.providers.gpt_sovits"):
        asyncio.run(main())
    assert calls == 2
    assert any("并发" in record.message for record in caplog.records)


def test_provider_requires_reference_and_text(
    fake_service: type[FakeService], tmp_path: Path
) -> None:
    cfg = _provider_cfg(tmp_path)
    cfg.refer_wav = ""
    provider = provider_mod.GptSovitsProvider(cfg, speech=None)
    with pytest.raises(SpeechConfigError, match="refer_wav"):
        asyncio.run(provider.synthesize("hi"))

    with pytest.raises(SpeechConfigError, match="不能为空"):
        asyncio.run(
            provider_mod.GptSovitsProvider(_provider_cfg(tmp_path), speech=None).synthesize("   ")
        )


def test_provider_resolves_relative_reference_against_config_dir(
    fake_service: type[FakeService],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    _write(config_dir / "voice.wav", b"wav")
    monkeypatch.setenv("LIORIUM_SPEECH_CONFIG", str(config_dir / "speech.json"))
    cfg = _provider_cfg(tmp_path)
    cfg.refer_wav = "voice.wav"
    provider = provider_mod.GptSovitsProvider(cfg, speech=None)

    asyncio.run(provider.synthesize("hi"))

    assert fake_service.instances[0].references[0][0] == str(config_dir / "voice.wav")
