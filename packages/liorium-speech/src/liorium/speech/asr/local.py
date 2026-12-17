"""本地 ASR Processor（FunASR / Whisper）。

模型在 liorium-processor 的 worker 子进程里加载，主进程只通过 ``invoke_processor`` 调用；
因此 torch / funasr / whisper 只在 worker 里 import，缺依赖时错误信息带安装提示。
"""

from __future__ import annotations

import gc
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from liorium.processor import Processor, ProcessorContext

from ..errors import SpeechConfigError, SpeechError, SpeechUnavailableError
from ..types import Transcript, TranscriptSegment
from ._segments import native_ms, seconds_to_ms
from .audio import decode_audio

log = logging.getLogger("liorium.speech.asr.local")

FUNASR_DEFAULT_MODEL = "FunAudioLLM/Fun-ASR-Nano-2512"
WHISPER_DEFAULT_MODEL = "small"
ENGINES = ("funasr", "whisper")

FUNASR_MISSING_MESSAGE = (
    "本地 ASR 需要 FunASR：pip install funasr（并安装 torch）。"
    "安装后重启服务再试。"
)
WHISPER_MISSING_MESSAGE = (
    "本地 ASR 需要 OpenAI Whisper：pip install openai-whisper（并安装 torch）。"
    "安装后重启服务再试。"
)


def _value(config: Any, name: str, default: Any = None) -> Any:
    if isinstance(config, Mapping):
        return config.get(name, default)
    return getattr(config, name, default)


def _settings(config: Any) -> dict[str, str]:
    """把 flat dict（或 AsrConfig）归一化成 Processor 的 5 键配置。"""
    if config is None:
        raw: Mapping[str, Any] = {}
    elif isinstance(config, Mapping):
        raw = config
    else:
        raw = {
            name: _value(config, name)
            for name in ("engine", "provider", "model", "device", "language", "initial_prompt")
        }

    engine = str(raw.get("engine") or raw.get("provider") or "funasr").strip().lower()
    if engine not in ENGINES:
        raise SpeechConfigError(
            f"本地 ASR 只支持 funasr / whisper（收到 {engine!r}）；"
            "openai / mimo / deepseek / faustbot_cloud 请在主进程使用 remote ASR"
        )

    nested = _value(config, engine, None) if not isinstance(config, Mapping) else None

    def pick(name: str, default: str) -> str:
        value = raw.get(name)
        if value in (None, ""):
            value = _value(nested, name, None) if nested is not None else None
        if value in (None, ""):
            return default
        return str(value)

    default_model = FUNASR_DEFAULT_MODEL if engine == "funasr" else WHISPER_DEFAULT_MODEL
    return {
        "engine": engine,
        "model": pick("model", default_model),
        "device": pick("device", "auto"),
        "language": pick("language", ""),
        "initial_prompt": pick("initial_prompt", ""),
    }


def _resolve_device(device: str) -> str:
    """``auto`` → 有 CUDA 用 ``cuda``，否则 ``cpu``；显式值原样保留。"""
    value = str(device or "auto").strip().lower()
    if value != "auto":
        return value
    try:
        import torch
    except ModuleNotFoundError:
        return "cpu"
    try:
        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def _load_funasr(settings: Mapping[str, str], data_dir: Path | None = None):
    """构造 FunASR ``AutoModel``（首次会下载模型）。测试 monkeypatch 本函数。"""
    if data_dir is not None:
        cache = Path(data_dir) / "modelscope"
        cache.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("MODELSCOPE_CACHE", str(cache))
    try:
        from funasr import AutoModel
    except ModuleNotFoundError as exc:
        raise SpeechUnavailableError(FUNASR_MISSING_MESSAGE) from exc

    device = _resolve_device(settings.get("device", "auto"))
    if device == "cuda":
        device = "cuda:0"
    return AutoModel(
        model=settings.get("model") or FUNASR_DEFAULT_MODEL,
        trust_remote_code=True,
        vad_model="fsmn-vad",
        vad_kwargs={"max_single_segment_time": 30000},
        device=device,
        disable_update=True,
    )


def _load_whisper(settings: Mapping[str, str], data_dir: Path | None = None):
    """``whisper.load_model``（``download_root`` 指向 ProcessorData）。测试 monkeypatch。"""
    try:
        import whisper
    except ModuleNotFoundError as exc:
        raise SpeechUnavailableError(WHISPER_MISSING_MESSAGE) from exc

    device = _resolve_device(settings.get("device", "auto"))
    download_root = None
    if data_dir is not None:
        download_root = str(Path(data_dir) / "whisper")
        Path(download_root).mkdir(parents=True, exist_ok=True)
    return whisper.load_model(
        settings.get("model") or WHISPER_DEFAULT_MODEL,
        device=device,
        download_root=download_root,
    )


def _extract_funasr_text(result: Any) -> str:
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, Mapping):
        return str(result.get("text") or "").strip()
    if isinstance(result, (list, tuple)) and result:
        return _extract_funasr_text(result[0])
    return ""


def _segment_text(item: Mapping[str, Any], *, sentence_fallback: bool = False) -> str:
    text = item.get("text")
    if text is None and sentence_fallback:
        text = item.get("sentence")
    if not isinstance(text, str):
        raise ValueError(f"ASR 句段缺少字符串文本: {text!r}")
    return text


def _whisper_segments(result: Mapping[str, Any]) -> tuple[TranscriptSegment, ...] | None:
    """Whisper 原生 ``segments[*].start/end``（秒）→ 毫秒；缺失 → ``None``。"""
    native = result.get("segments")
    if native is None:
        return None
    if not isinstance(native, (list, tuple)):
        raise ValueError(f"Whisper segments 必须是列表: {type(native).__name__}")
    segments: list[TranscriptSegment] = []
    for index, item in enumerate(native):
        if not isinstance(item, Mapping):
            raise ValueError(f"Whisper segments[{index}] 必须是对象: {item!r}")
        segments.append(
            TranscriptSegment(
                start_ms=seconds_to_ms(item.get("start"), f"Whisper segments[{index}].start"),
                end_ms=seconds_to_ms(item.get("end"), f"Whisper segments[{index}].end"),
                text=_segment_text(item),
            )
        )
    return tuple(segments)


def _funasr_result(result: Any) -> Mapping[str, Any] | None:
    if isinstance(result, Mapping):
        return result
    if isinstance(result, (list, tuple)) and result:
        return _funasr_result(result[0])
    return None


def _funasr_segments(result: Any) -> tuple[TranscriptSegment, ...] | None:
    """FunASR 原生 ``sentence_info[*].start/end``（毫秒）；缺失 → ``None``。"""
    payload = _funasr_result(result)
    if payload is None:
        return None
    native = payload.get("sentence_info")
    if native is None:
        return None
    if not isinstance(native, (list, tuple)):
        raise ValueError(f"FunASR sentence_info 必须是列表: {type(native).__name__}")
    segments: list[TranscriptSegment] = []
    for index, item in enumerate(native):
        if not isinstance(item, Mapping):
            raise ValueError(f"FunASR sentence_info[{index}] 必须是对象: {item!r}")
        segments.append(
            TranscriptSegment(
                start_ms=native_ms(
                    item.get("start"), f"FunASR sentence_info[{index}].start"
                ),
                end_ms=native_ms(item.get("end"), f"FunASR sentence_info[{index}].end"),
                text=_segment_text(item, sentence_fallback=True),
            )
        )
    return tuple(segments)


class ASRProcessor(Processor):
    """``{audio, filename, mime}`` → ``{status, text, engine, language, segments, raw}``。"""

    NAME = "ASR"
    SETUP_TIMEOUT = 1800.0
    START_TIMEOUT = 600.0
    INVOKE_TIMEOUT = 300.0
    STOP_TIMEOUT = 15.0

    def __init__(self) -> None:
        self._model: Any = None
        self._engine = ""
        self._settings: dict[str, str] = {}

    def setup_fingerprint(self, config: dict[str, Any]) -> str:
        """只把影响安装/下载的字段纳入指纹。

        ``language`` / ``initial_prompt`` 等纯运行参数改了就换不了模型文件，
        因此不参与指纹——换语言或提示词仍复用同一份 setup 缓存。
        """
        settings = _settings(config)
        return f"{settings['engine']}:{settings['model']}:{settings['device']}"

    def _load(self, settings: Mapping[str, str], data_dir: Path) -> Any:
        engine = settings["engine"]
        if engine == "funasr":
            return _load_funasr(settings, data_dir)
        if engine == "whisper":
            return _load_whisper(settings, data_dir)
        raise SpeechConfigError(f"未知本地 ASR 引擎: {engine}")

    def setup(self, ctx: ProcessorContext) -> None:
        """构造模型触发下载/校验，然后释放（真正加载在 start）。"""
        settings = _settings(ctx.config)
        ctx.log(f"准备 {settings['engine']} 模型 {settings['model']}（首次会下载）")
        model = self._load(settings, ctx.data_dir)
        del model
        gc.collect()
        ctx.write_marker(self.setup_fingerprint(ctx.config))
        ctx.log("模型准备完成")

    def start(self, ctx: ProcessorContext) -> None:
        settings = _settings(ctx.config)
        ctx.log(f"加载 {settings['engine']} 模型 {settings['model']}（device={settings['device']}）")
        self._model = self._load(settings, ctx.data_dir)
        self._engine = settings["engine"]
        self._settings = settings
        ctx.log("ASR 模型已就绪")

    def _transcribe(
        self, samples: Any
    ) -> tuple[str, str | None, tuple[TranscriptSegment, ...] | None, Any]:
        settings = self._settings
        if self._engine == "funasr":
            result = self._model.generate(input=samples, dtype="float32")
            return (
                _extract_funasr_text(result),
                settings.get("language") or None,
                _funasr_segments(result),
                result,
            )

        result = self._model.transcribe(
            samples,
            language=settings.get("language") or None,
            initial_prompt=settings.get("initial_prompt") or None,
            fp16="cuda" in str(settings.get("device", "")).lower(),
        )
        if not isinstance(result, Mapping):
            return str(result or "").strip(), None, None, result
        text = str(result.get("text") or "").strip()
        language = result.get("language") or settings.get("language") or None
        return text, str(language) if language else None, _whisper_segments(result), result

    def invoke(self, ctx: ProcessorContext, data: Any) -> dict[str, Any]:
        payload = data if isinstance(data, Mapping) else {}
        filename = str(payload.get("filename") or "audio.wav")
        raw = payload.get("audio")
        if not raw:
            return {"status": "error", "error": f"ASR 音频不能为空: {filename}"}
        if self._model is None:
            return {"status": "error", "error": "ASR 模型未加载（start 未成功完成）"}

        try:
            samples = decode_audio(bytes(raw), filename)
            text, language, segments, native = self._transcribe(samples)
        except SpeechError as exc:
            return {"status": "error", "error": str(exc)}
        except Exception as exc:  # worker 内不让单次推理异常打断整个 Processor
            log.exception("ASR 推理失败")
            return {"status": "error", "error": f"ASR 推理失败: {exc}"}

        return {
            "status": "success",
            "text": text,
            "engine": self._engine,
            "language": language or "",
            "segments": segments,
            "raw": native,
        }

    def stop(self, ctx: ProcessorContext) -> None:
        self._model = None
        self._settings = {}
        gc.collect()


def register_asr_processor() -> str:
    """幂等注册 ``ASR`` Processor；同名异类明确报错。"""
    from liorium.processor import (
        ProcessorNotFoundError,
        get_processor,
        register_processor,
    )

    try:
        entry = get_processor(ASRProcessor.NAME)
    except ProcessorNotFoundError:
        return register_processor(ASRProcessor)
    if isinstance(entry.cls, type) and issubclass(entry.cls, ASRProcessor):
        return entry.name
    raise SpeechConfigError(
        f"Processor 名字 {ASRProcessor.NAME} 已被 {entry.cls.__name__} 占用，无法注册本地 ASR"
    )


async def transcribe_local(
    audio: bytes,
    *,
    filename: str,
    mime: str,
    config: Any,
) -> Transcript:
    """通过 worker 内的 ASR Processor 转写；返回统一 :class:`Transcript`。"""
    raw = bytes(audio or b"")
    if not raw:
        raise SpeechError(f"ASR 音频不能为空: {filename}")
    settings = _settings(config)
    register_asr_processor()

    from liorium.processor import ProcessorError, invoke_processor

    try:
        result = await invoke_processor(
            ASRProcessor.NAME,
            {"audio": raw, "filename": filename, "mime": mime},
            requirer="liorium.speech",
            config=settings,
            wait_timeout=None,
        )
    except ProcessorError as exc:
        raise SpeechUnavailableError(f"本地 ASR 不可用: {exc}") from exc

    if not isinstance(result, Mapping):
        raise SpeechError(f"本地 ASR 返回格式异常: {result!r}")
    if result.get("status") != "success":
        raise SpeechError(str(result.get("error") or "本地 ASR 失败"))
    language = result.get("language") or None
    segments = result.get("segments")
    return Transcript(
        text=str(result.get("text") or "").strip(),
        language=str(language) if language else None,
        raw=result.get("raw"),
        segments=tuple(segments) if segments is not None else None,
    )


__all__ = [
    "ASRProcessor",
    "FUNASR_DEFAULT_MODEL",
    "WHISPER_DEFAULT_MODEL",
    "register_asr_processor",
    "transcribe_local",
]
