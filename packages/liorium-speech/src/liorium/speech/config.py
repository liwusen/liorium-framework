"""语音配置：默认值、加载/保存、环境变量覆盖与打码视图。

配置文件默认 ``$LIORIUM_HOME/speech.json``（``LIORIUM_HOME`` 默认 ``~/.liorium``），
可用 ``LIORIUM_SPEECH_CONFIG`` 指向任意路径。所有小节 ``extra="forbid"``：拼错的字段
会被明确拒绝，而不是静默忽略。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .errors import SpeechConfigError

log = logging.getLogger("liorium.speech.config")

DEFAULT_CONFIG_NAME = "speech.json"
DEFAULT_HOME = "~/.liorium"
DEFAULT_COMPONENTS_ROOT = "~/.liorium/components/tts-hub"

#: 支持的 TTS / ASR provider 名（顺序即 CLI 提示顺序）。
TTS_PROVIDERS: tuple[str, ...] = (
    "gpt-sovits",
    "edge",
    "openai",
    "mimo",
    "deepseek",
    "faustbot_cloud",
)
ASR_PROVIDERS: tuple[str, ...] = (
    "funasr",
    "whisper",
    "openai",
    "mimo",
    "deepseek",
    "faustbot_cloud",
)

#: 打码字段名（按 key 递归匹配）。
SECRET_FIELDS: frozenset[str] = frozenset({"api_key", "service_key"})


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GptSovitsConfig(_Section):
    """GPT-SoVITS 外部服务与参考音配置。"""

    root: str = DEFAULT_COMPONENTS_ROOT
    variant: str = "standard"
    model: str = "v5turbo"
    port: int = Field(default=5000, ge=1, le=65535)
    device: str = "cuda"
    refer_wav: str = ""
    prompt_text: str = ""
    prompt_language: str = "zh"
    auto_start: bool = True


class EdgeTtsConfig(_Section):
    voice: str = "zh-CN-XiaoxiaoNeural"
    rate: str = "0%"
    pitch: str = "0%"


class OpenAITtsConfig(_Section):
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini-tts"
    voice: str = "alloy"
    format: str = "mp3"


class MiMoTtsConfig(_Section):
    # base_url 不在计划 JSON 中，但 MiMo 开放平台需要可替换端点（测试与代理）。
    base_url: str = "https://api.xiaomimimo.com/v1"
    api_key: str = ""
    model: str = "mimo-v2.5-tts"
    voice: str = ""
    format: str = "wav"
    refer_wav: str = ""


class CloudTtsConfig(_Section):
    base_url: str = ""
    service_key: str = ""
    # 参考音留空时回落到 tts.gpt_sovits 的同名字段。
    refer_wav: str = ""
    prompt_text: str = ""
    prompt_language: str = ""
    timeout_seconds: float = Field(default=120.0, gt=0)


class DeepSeekTtsConfig(_Section):
    """DeepSeek 整段 TTS：``POST /tools/tts``，返回 WAV 或裸 PCM。"""

    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    voice_id: str = "stella"
    format: str = "wav"
    filter_markdown: bool = True
    # 服务端边合成边返回，单次最多 30 分钟音频；给足超时。
    timeout_seconds: float = Field(default=600.0, gt=0)

    @field_validator("format")
    @classmethod
    def _check_format(cls, value: str) -> str:
        name = str(value or "").strip().lower()
        if name not in ("wav", "pcm"):
            raise ValueError(f"不支持的格式: {value!r}（可用: wav, pcm）")
        return name


class TtsConfig(_Section):
    provider: str = "gpt-sovits"
    gpt_sovits: GptSovitsConfig = Field(default_factory=GptSovitsConfig)
    edge: EdgeTtsConfig = Field(default_factory=EdgeTtsConfig)
    openai: OpenAITtsConfig = Field(default_factory=OpenAITtsConfig)
    mimo: MiMoTtsConfig = Field(default_factory=MiMoTtsConfig)
    deepseek: DeepSeekTtsConfig = Field(default_factory=DeepSeekTtsConfig)
    faustbot_cloud: CloudTtsConfig = Field(default_factory=CloudTtsConfig)

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, value: str) -> str:
        return _validate_provider(value, TTS_PROVIDERS)


class FunAsrConfig(_Section):
    model: str = "FunAudioLLM/Fun-ASR-Nano-2512"
    device: str = "auto"


class WhisperConfig(_Section):
    model: str = "small"
    device: str = "auto"
    language: str = ""
    initial_prompt: str = ""


class OpenAIAsrConfig(_Section):
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "whisper-1"
    language: str = ""
    #: ``verbose_json`` 才会返回句段原生时间戳；默认 ``json`` 保持既有响应形状。
    response_format: str = "json"

    @field_validator("response_format")
    @classmethod
    def _check_response_format(cls, value: str) -> str:
        name = str(value or "").strip().lower()
        if name not in ("json", "verbose_json"):
            raise ValueError(
                f"不支持的 response_format: {value!r}（可用: json, verbose_json）"
            )
        return name


class MiMoAsrConfig(_Section):
    base_url: str = "https://api.xiaomimimo.com/v1"
    api_key: str = ""
    model: str = "mimo-v2.5-asr"
    language: str = "auto"


class CloudAsrConfig(_Section):
    base_url: str = ""
    service_key: str = ""
    timeout_seconds: float = Field(default=120.0, gt=0)


class DeepSeekAsrConfig(_Section):
    """DeepSeek ASR：``POST /tools/asr``，语种自动识别。"""

    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    # 文档允许上传耗时 10 分钟，服务端另有 120 秒音频上限。
    timeout_seconds: float = Field(default=600.0, gt=0)


class AsrConfig(_Section):
    provider: str = "funasr"
    funasr: FunAsrConfig = Field(default_factory=FunAsrConfig)
    whisper: WhisperConfig = Field(default_factory=WhisperConfig)
    openai: OpenAIAsrConfig = Field(default_factory=OpenAIAsrConfig)
    mimo: MiMoAsrConfig = Field(default_factory=MiMoAsrConfig)
    deepseek: DeepSeekAsrConfig = Field(default_factory=DeepSeekAsrConfig)
    faustbot_cloud: CloudAsrConfig = Field(default_factory=CloudAsrConfig)

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, value: str) -> str:
        return _validate_provider(value, ASR_PROVIDERS)


class SpeechConfig(_Section):
    tts: TtsConfig = Field(default_factory=TtsConfig)
    asr: AsrConfig = Field(default_factory=AsrConfig)


def _validate_provider(value: str, allowed: tuple[str, ...]) -> str:
    name = str(value or "").strip().lower()
    if name not in allowed:
        raise ValueError(f"不支持的 provider: {value!r}（可用: {', '.join(allowed)}）")
    return name


def config_path() -> Path:
    """返回配置文件路径：``LIORIUM_SPEECH_CONFIG`` > ``$LIORIUM_HOME/speech.json``。"""
    override = os.environ.get("LIORIUM_SPEECH_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    home = os.environ.get("LIORIUM_HOME", "").strip() or DEFAULT_HOME
    return Path(home).expanduser() / DEFAULT_CONFIG_NAME


def _resolve_path(path: str | Path | None) -> Path:
    return Path(path).expanduser() if path is not None else config_path()


def _format_validation_error(exc: ValidationError, path: Path) -> str:
    details: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
        details.append(f"{loc}: {error.get('msg', '非法值')}")
    return f"配置校验失败: {path}: " + "; ".join(details)


def validate_config(data: Mapping[str, Any], *, path: str | Path | None = None) -> SpeechConfig:
    """校验原始字典并返回 :class:`SpeechConfig`；失败抛 :class:`SpeechConfigError`。"""
    target = _resolve_path(path)
    try:
        return SpeechConfig.model_validate(dict(data))
    except ValidationError as exc:
        raise SpeechConfigError(_format_validation_error(exc, target)) from exc


def apply_env_overrides(data: Mapping[str, Any]) -> dict[str, Any]:
    """返回应用了环境变量覆盖的深拷贝字典（只覆盖已设置的环境变量）。"""
    merged: dict[str, Any] = json.loads(json.dumps(dict(data)))

    def set_path(dotted: str, value: Any) -> None:
        keys = dotted.split(".")
        node: dict[str, Any] = merged
        for key in keys[:-1]:
            child = node.get(key)
            if not isinstance(child, dict):
                child = {}
                node[key] = child
            node = child
        node[keys[-1]] = value

    def env(name: str) -> str | None:
        return os.environ[name] if name in os.environ else None

    # 单值覆盖：provider 选择与 GPT-SoVITS root。
    if (value := env("LIORIUM_SPEECH_TTS_PROVIDER")) is not None:
        set_path("tts.provider", value)
    if (value := env("LIORIUM_SPEECH_ASR_PROVIDER")) is not None:
        set_path("asr.provider", value)
    if (value := env("LIORIUM_SPEECH_GPT_SOVITS_ROOT")) is not None:
        set_path("tts.gpt_sovits.root", value)

    # 共享端点/密钥：TTS 与 ASR 的同名小节一起覆盖。
    shared = (
        ("LIORIUM_SPEECH_OPENAI_BASE_URL", "openai", "base_url"),
        ("LIORIUM_SPEECH_OPENAI_KEY", "openai", "api_key"),
        ("LIORIUM_SPEECH_MIMO_KEY", "mimo", "api_key"),
        ("LIORIUM_SPEECH_DEEPSEEK_BASE_URL", "deepseek", "base_url"),
        ("LIORIUM_SPEECH_DEEPSEEK_KEY", "deepseek", "api_key"),
        ("LIORIUM_SPEECH_FAUSTBOT_BASE_URL", "faustbot_cloud", "base_url"),
        ("LIORIUM_SPEECH_FAUSTBOT_SERVICE_KEY", "faustbot_cloud", "service_key"),
    )
    for env_name, section, field in shared:
        value = env(env_name)
        if value is None:
            continue
        set_path(f"tts.{section}.{field}", value)
        set_path(f"asr.{section}.{field}", value)
    return merged


def load_config(path: str | Path | None = None) -> SpeechConfig:
    """加载配置；文件不存在时返回全默认并应用环境变量覆盖。

    非法 JSON、顶层非对象、字段校验失败都抛 :class:`SpeechConfigError`，
    消息包含配置路径与出错字段。
    """
    target = _resolve_path(path)
    data: dict[str, Any] = {}
    if target.exists():
        try:
            raw = target.read_text(encoding="utf-8")
        except OSError as exc:
            raise SpeechConfigError(f"读取配置失败: {target}: {exc}") from exc
        if raw.strip():
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SpeechConfigError(
                    f"配置 JSON 解析失败: {target}: 第 {exc.lineno} 行第 {exc.colno} 列: {exc.msg}"
                ) from exc
            if not isinstance(loaded, dict):
                raise SpeechConfigError(f"配置顶层必须是 JSON 对象: {target}")
            data = loaded
    return validate_config(apply_env_overrides(data), path=target)


def save_config(cfg: SpeechConfig, path: str | Path | None = None) -> Path:
    """原子写入配置（同目录临时文件 + ``os.replace``），文件权限 0600。"""
    target = _resolve_path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SpeechConfigError(f"创建配置目录失败: {target.parent}: {exc}") from exc

    payload = json.dumps(cfg.model_dump(), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _chmod_quiet(tmp_name)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _chmod_quiet(target)
    log.debug("已写入语音配置: %s", target)
    return target


def _chmod_quiet(path: str | Path) -> None:
    """尽力设置 0600；Windows 或受限文件系统上忽略。"""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def mask_secret(value: str) -> str:
    """密钥打码：空值原样返回，短密钥只留 ``***``，其余保留末 4 位。"""
    secret = str(value or "")
    if not secret:
        return ""
    if len(secret) <= 4:
        return "***"
    return "***" + secret[-4:]


def masked_view(cfg: SpeechConfig) -> dict[str, Any]:
    """返回可安全打印的配置字典：密钥字段打码，其余原样。"""
    return _mask(cfg.model_dump())


def _mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: mask_secret(str(item or "")) if key in SECRET_FIELDS else _mask(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask(item) for item in value]
    return value


def leaf_paths(model: type[BaseModel] = SpeechConfig) -> list[str]:
    """递归列出可 ``config set`` 的点路径（叶子字段）。"""
    paths: list[str] = []
    for name, field in model.model_fields.items():
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            paths.extend(f"{name}.{leaf}" for leaf in leaf_paths(annotation))
        else:
            paths.append(name)
    return paths


__all__ = [
    "ASR_PROVIDERS",
    "DEFAULT_COMPONENTS_ROOT",
    "DEFAULT_CONFIG_NAME",
    "SECRET_FIELDS",
    "TTS_PROVIDERS",
    "AsrConfig",
    "CloudAsrConfig",
    "CloudTtsConfig",
    "DeepSeekAsrConfig",
    "DeepSeekTtsConfig",
    "EdgeTtsConfig",
    "FunAsrConfig",
    "GptSovitsConfig",
    "MiMoAsrConfig",
    "MiMoTtsConfig",
    "OpenAIAsrConfig",
    "OpenAITtsConfig",
    "SpeechConfig",
    "TtsConfig",
    "WhisperConfig",
    "apply_env_overrides",
    "config_path",
    "leaf_paths",
    "load_config",
    "mask_secret",
    "masked_view",
    "save_config",
    "validate_config",
]
