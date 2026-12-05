"""VAD（语音活动检测）Processor：silero-vad，512 samples @ 16k。

从 faust ``processors/builtin/vad.py`` 迁移：

- ``setup``：把 silero-vad 下载 / 校验到数据目录（``$LIORIUM_HOME/data/processors/VAD``，
  ``ctx.config["data_dir"]`` 可覆盖），并写 setup marker；
- ``start``：只做本地加载（缓存缺失明确报错，绝不偷偷联网）；
- ``invoke``：``{"audio": bytes}``（小端 float32，512 samples）→
  ``{"probability": float, "is_speech": bool}``。

本模块**不**把自己登记进任何 manager：由 AvatarFrontend 在 ``on_start`` 调用
:func:`register_vad_processor`。
"""

from __future__ import annotations

import gc
import logging
from pathlib import Path
from typing import Any

from liorium.processor import Processor, ProcessorContext, register_processor
from liorium.processor.base import resolve_data_dir, write_setup_marker
from liorium.processor.errors import ProcessorError, ProcessorNotFoundError
from liorium.processor.registry import get_processor

log = logging.getLogger("liorium.avatar_interact.vad")

SAMPLE_RATE = 16000
WINDOW_SIZE = 512
DEFAULT_THRESHOLD = 0.5

SILERO_REPO = "snakers4/silero-vad"
SILERO_CACHE_DIRNAME = "snakers4_silero-vad_master"
"""torch.hub 缓存目录名（与迁移前 faust 的磁盘布局一致）。"""

TORCH_MISSING_MESSAGE = (
    "PyTorch 未安装，VAD 语音检测不可用。"
    "请运行 pip install 'liorium[vad]'（或 pip install torch torchaudio）后重试。"
)


class VadProcessor(Processor):
    """``{"audio": bytes}`` → ``{"probability": float, "is_speech": bool}``。"""

    NAME = "VAD"
    #: 数据目录覆盖值；None = ``<LIORIUM_HOME>/data/processors/VAD``
    DATA_DIR: str | Path | None = None
    SETUP_VERSION = "1"
    SETUP_TIMEOUT = 900.0
    START_TIMEOUT = 120.0
    STOP_TIMEOUT = 15.0
    INVOKE_TIMEOUT = 10.0

    def __init__(self) -> None:
        self._torch: Any = None
        self._model: Any = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def setup(self, ctx: ProcessorContext) -> None:
        """下载 / 校验 silero-vad 到数据目录，写 setup marker。"""
        torch = self._import_torch()
        data_dir = self._resolve_data_dir(ctx)
        data_dir.mkdir(parents=True, exist_ok=True)
        ctx.log(f"准备 silero-vad 缓存: {data_dir}")
        self._ensure_cache(torch, data_dir, log_fn=ctx.log)
        write_setup_marker(data_dir, self.setup_fingerprint(ctx.config))
        ctx.log("silero-vad 就绪")

    def start(self, ctx: ProcessorContext) -> None:
        """只做本地加载：缓存缺失时明确报错，绝不偷偷联网。"""
        torch = self._import_torch()
        data_dir = self._resolve_data_dir(ctx)
        cache_dir = data_dir / SILERO_CACHE_DIRNAME
        if not (cache_dir.is_dir() and (cache_dir / "hubconf.py").is_file()):
            raise RuntimeError(f"silero-vad 缓存缺失: {cache_dir}（setup 未成功完成）")
        ctx.log(f"torch {torch.__version__}，从 {cache_dir} 加载 silero-vad")
        torch.hub.set_dir(str(data_dir))
        model, _ = torch.hub.load(repo_or_dir=str(cache_dir), model="silero_vad", source="local")
        model.to("cpu")
        model.eval()
        self._torch = torch
        self._model = model

    def invoke(self, ctx: ProcessorContext, data: Any) -> dict[str, Any]:
        if self._model is None or self._torch is None:
            raise RuntimeError("VAD 模型未加载")
        audio = data.get("audio") if isinstance(data, dict) else data
        frame = _as_frame(audio)
        if frame.ndim != 1 or frame.shape[0] != WINDOW_SIZE:
            raise ValueError(f"unexpected VAD frame shape: {frame.shape}")
        np = _require_numpy()
        tensor = self._torch.from_numpy(np.ascontiguousarray(frame))
        with self._torch.no_grad():
            raw = self._model(tensor, SAMPLE_RATE)
        probability = float(raw.item() if hasattr(raw, "item") else raw)
        return {"probability": probability, "is_speech": probability > _threshold(ctx.config)}

    def stop(self, ctx: ProcessorContext) -> None:
        self._model = None
        self._torch = None
        gc.collect()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _import_torch(self) -> Any:
        try:
            import torch
        except ModuleNotFoundError as exc:
            raise RuntimeError(TORCH_MISSING_MESSAGE) from exc
        return torch

    def _resolve_data_dir(self, ctx: ProcessorContext) -> Path:
        """``ctx.config["data_dir"]`` 优先，其次类属性 ``DATA_DIR``，最后默认目录。"""
        override = str(ctx.config.get("data_dir") or "").strip()
        if override:
            return Path(override).expanduser().resolve()
        return resolve_data_dir(self.NAME, self.DATA_DIR)

    def _ensure_cache(self, torch: Any, data_dir: Path, *, log_fn: Any = None) -> Path:
        """缓存缺失时才联网下载；下载后仍缺失就报错。"""
        torch.hub.set_dir(str(data_dir))
        cache_dir = data_dir / SILERO_CACHE_DIRNAME
        if cache_dir.is_dir() and (cache_dir / "hubconf.py").is_file():
            if log_fn is not None:
                log_fn(f"复用已有 silero-vad 缓存: {cache_dir}")
            return cache_dir
        if log_fn is not None:
            log_fn(f"下载 silero-vad: {SILERO_REPO}")
        torch.hub.load(repo_or_dir=SILERO_REPO, model="silero_vad", trust_repo=True)
        if not (cache_dir.is_dir() and (cache_dir / "hubconf.py").is_file()):
            raise RuntimeError(f"silero-vad 下载后仍找不到缓存: {cache_dir}")
        return cache_dir


def _require_numpy() -> Any:
    """惰性取 numpy：``import liorium.avatar_interact`` 不要求装了 numpy。"""
    try:
        import numpy
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "VAD 需要 numpy：pip install numpy（或 pip install 'liorium[avatar]'）"
        ) from exc
    return numpy


def _as_frame(audio: Any) -> Any:
    """音频载荷 → 1 维 float32（``bytes`` 按小端 float32 解析）。"""
    np = _require_numpy()
    if isinstance(audio, (bytes, bytearray, memoryview)):
        if len(audio) % 4 != 0:
            raise ValueError(f"VAD 音频字节数不是 4 的倍数: {len(audio)}")
        return np.frombuffer(audio, dtype="<f4").astype(np.float32, copy=False)
    return np.asarray(audio, dtype=np.float32)


def _threshold(config: dict[str, Any]) -> float:
    """判定阈值：``ctx.config["threshold"]``，非法值退回 0.5。"""
    try:
        value = float((config or {}).get("threshold", DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD
    if not (0.0 <= value <= 1.0):
        return DEFAULT_THRESHOLD
    return value


def register_vad_processor() -> str:
    """幂等注册 :class:`VadProcessor`，返回最终名字。

    同名同类 → 直接返回名字；同名异类 → 抛 ``ProcessorError``（不静默覆盖别人的注册）。
    """
    try:
        existing = get_processor(VadProcessor.NAME)
    except ProcessorNotFoundError:
        name = register_processor(VadProcessor, owner="avatar-interact")
        log.debug("VAD Processor 已注册: %s", name)
        return name
    if existing.cls is VadProcessor:
        return existing.name
    raise ProcessorError(
        f"Processor 名字冲突: {VadProcessor.NAME} 已由 {existing.owner} "
        f"({existing.cls.__name__}) 注册，无法登记 {VadProcessor.__name__}"
    )


__all__ = [
    "DEFAULT_THRESHOLD",
    "SAMPLE_RATE",
    "SILERO_CACHE_DIRNAME",
    "TORCH_MISSING_MESSAGE",
    "VadProcessor",
    "WINDOW_SIZE",
    "register_vad_processor",
]
