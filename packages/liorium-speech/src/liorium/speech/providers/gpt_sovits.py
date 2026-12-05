"""GPT-SoVITS TTS provider：把合成请求转给本机 ``api.py`` 服务。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import SpeechConfigError, SpeechUnavailableError
from ..gpt_sovits.discovery import default_hub
from ..gpt_sovits.service import GptSovitsService
from ..types import AudioResult
from .base import require_text

if TYPE_CHECKING:  # 只用于类型，运行期不让 provider 依赖配置模型
    from ..config import GptSovitsConfig, SpeechConfig

log = logging.getLogger("liorium.speech.providers.gpt_sovits")

#: 进程内按 (root, port, device) 复用的服务实例。
_SERVICES: dict[str, GptSovitsService] = {}

#: 每台服务的在飞合成数：同一端口并发只记一次 warning（不排队、不报错）。
_INFLIGHT: dict[str, int] = {}


def reset_service_cache() -> None:
    """测试 / 配置重载时清空服务实例缓存。"""
    _SERVICES.clear()
    _INFLIGHT.clear()


def _get(cfg: Any, name: str, default: Any = None) -> Any:
    if isinstance(cfg, dict):
        return cfg.get(name, default)
    return getattr(cfg, name, default)


def _cache_key(cfg: Any) -> str:
    root = str(_get(cfg, "root", "") or default_hub())
    port = int(_get(cfg, "port", 5000) or 5000)
    device = str(_get(cfg, "device", "cuda") or "cuda")
    return f"{root}|{port}|{device}"


def get_service(
    cfg: Any,
    *,
    speech: Any = None,
    factory: type[GptSovitsService] | None = None,
) -> GptSovitsService:
    """取（或创建）按 root 缓存的服务实例；``factory`` 便于测试替换。"""
    if factory is None:
        factory = GptSovitsService
    key = _cache_key(cfg)
    service = _SERVICES.get(key)
    if service is None:
        service = factory(cfg, speech=speech)
        _SERVICES[key] = service
    else:
        # 同一安装的服务实例被复用，但参考音/设备等配置可能刚被改过。
        service.cfg = cfg
        service.speech = speech
    return service


class GptSovitsProvider:
    """``TTSProvider`` 实现：自动拉起/复用服务，并保证参考音已设置。"""

    name = "gpt-sovits"

    def __init__(self, cfg: "GptSovitsConfig", *, speech: "SpeechConfig") -> None:
        self.cfg = cfg
        self.speech = speech

    @property
    def _auto_start(self) -> bool:
        return bool(_get(self.cfg, "auto_start", True))

    def _resolved_refer(self) -> str:
        raw = str(_get(self.cfg, "refer_wav", "") or "").strip()
        if not raw:
            raise SpeechConfigError(
                "未配置 GPT-SoVITS 参考音频（tts.gpt_sovits.refer_wav）"
            )
        path = Path(raw).expanduser()
        if not path.is_absolute():
            # 相对路径按 speech.json 所在目录解析（与 faust 的 CONFIG_ROOT 一致）。
            from ..config import config_path

            path = config_path().parent / path
        if not path.is_file():
            raise SpeechConfigError(f"GPT-SoVITS 参考音频不存在: {path}")
        return str(path)

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult:
        payload_text = require_text(text)
        service = get_service(self.cfg, speech=self.speech)

        status = service.status_sync()
        if not status.get("running"):
            if not self._auto_start:
                raise SpeechUnavailableError(
                    f"GPT-SoVITS 服务未运行（端口 {service.port}）；"
                    "启动服务或把 tts.gpt_sovits.auto_start 设为 true"
                )
            await service.start()

        key = _cache_key(self.cfg)
        busy = _INFLIGHT.get(key, 0)
        if busy:
            log.warning(
                "GPT-SoVITS 端口 %s 已有 %d 个合成请求在跑，本请求与它们并发（不排队）",
                service.port,
                busy,
            )
        _INFLIGHT[key] = busy + 1
        try:
            await service.ensure_reference(
                self._resolved_refer(),
                str(_get(self.cfg, "prompt_text", "") or ""),
                str(_get(self.cfg, "prompt_language", "zh") or "zh"),
            )
            return await service.synthesize(payload_text, lang)
        finally:
            remaining = _INFLIGHT.get(key, 1) - 1
            if remaining > 0:
                _INFLIGHT[key] = remaining
            else:
                _INFLIGHT.pop(key, None)


__all__ = [
    "GptSovitsProvider",
    "get_service",
    "reset_service_cache",
]
