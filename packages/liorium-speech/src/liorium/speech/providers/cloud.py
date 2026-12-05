"""FaustBot Cloud TTS provider：参考音签名/上传缓存 + ``POST /v1/tts``。

协议参考 faust ``speech/cloud/client.py`` 与 ``speech/tts/synthesize.py`` 的云端分支：
- ``GET  /v1/references/by-signature/{signature}`` 查缓存，404 表示未上传；
- ``POST /v1/references`` multipart 上传参考音，返回 ``refer_hash``；
- ``POST /v1/tts`` 合成，服务密钥走 ``Authorization: Bearer``。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from ..config import CloudTtsConfig, SpeechConfig, config_path
from ..errors import SpeechConfigError, SpeechNetworkError
from ..types import AudioResult
from . import base

log = logging.getLogger("liorium.speech.providers.cloud")


class CloudTtsProvider:
    """FaustBot Cloud 语音合成（含进程内参考音缓存）。"""

    name = "faustbot_cloud"

    def __init__(self, cfg: CloudTtsConfig, *, speech: SpeechConfig) -> None:
        self.cfg = cfg
        self.speech = speech
        self._refer_cache: dict[str, str] = {}

    # -- 配置解析 ---------------------------------------------------------

    def _base_url(self) -> str:
        return base.require_value(
            self.cfg.base_url, field="FaustBot Cloud Base URL（tts.faustbot_cloud.base_url）"
        ).rstrip("/")

    def _headers(self) -> dict[str, str]:
        service_key = base.require_value(
            self.cfg.service_key,
            field="FaustBot Cloud 服务密钥（tts.faustbot_cloud.service_key）",
        )
        return {"Authorization": f"Bearer {service_key}"}

    def _reference(self) -> tuple[Path, str, str]:
        """返回 (参考音路径, 参考文本, 参考语言)；缺参考音是配置错误。"""
        gpt = self.speech.tts.gpt_sovits
        refer = (self.cfg.refer_wav or gpt.refer_wav).strip()
        if not refer:
            raise SpeechConfigError(
                "未配置 FaustBot Cloud 参考音（tts.faustbot_cloud.refer_wav 或 tts.gpt_sovits.refer_wav）"
            )
        path = Path(refer).expanduser()
        if not path.is_absolute():
            path = config_path().parent / path
        if not path.exists():
            raise SpeechConfigError(f"FaustBot Cloud 参考音不存在: {path}")
        prompt_text = self.cfg.prompt_text or gpt.prompt_text
        prompt_language = (self.cfg.prompt_language or gpt.prompt_language or "zh").strip()
        return path, prompt_text, prompt_language

    # -- 参考音 -----------------------------------------------------------

    @staticmethod
    def _signature(path: Path, prompt_text: str, prompt_language: str) -> str:
        payload = (
            path.read_bytes()
            + b"\n"
            + prompt_text.encode("utf-8")
            + b"\n"
            + prompt_language.encode("utf-8")
        )
        return hashlib.sha256(payload).hexdigest()

    async def _ensure_reference(self) -> str:
        path, prompt_text, prompt_language = self._reference()
        signature = self._signature(path, prompt_text, prompt_language)
        cached = self._refer_cache.get(signature)
        if cached:
            return cached

        headers = self._headers()
        base_url = self._base_url()

        async def lookup():
            resp = await base.http_get(
                f"{base_url}/v1/references/by-signature/{signature}",
                label="FaustBot Cloud 参考音查询",
                headers=headers,
                timeout=self.cfg.timeout_seconds,
            )
            if resp.status_code == 404:
                return None
            base.check_response(resp, label="FaustBot Cloud 参考音查询")
            return resp

        resp = await base.with_rate_limit_retry(lookup, label="FaustBot Cloud 参考音查询")
        refer_hash = ""
        if resp is not None:
            refer_hash = _refer_hash_from(resp, label="FaustBot Cloud 参考音查询")
        if not refer_hash:
            refer_hash = await base.with_rate_limit_retry(
                lambda: self._upload_reference(path, prompt_text, prompt_language),
                label="FaustBot Cloud 参考音上传",
            )
        self._refer_cache[signature] = refer_hash
        return refer_hash

    async def _upload_reference(self, path: Path, prompt_text: str, prompt_language: str) -> str:
        resp = await base.http_post(
            f"{self._base_url()}/v1/references",
            label="FaustBot Cloud 参考音上传",
            files={"file": (path.name, path.read_bytes(), "audio/wav")},
            data={"prompt_text": prompt_text, "prompt_language": prompt_language},
            headers=self._headers(),
            timeout=self.cfg.timeout_seconds,
        )
        base.check_response(resp, label="FaustBot Cloud 参考音上传")
        refer_hash = _refer_hash_from(resp, label="FaustBot Cloud 参考音上传")
        if not refer_hash:
            raise SpeechNetworkError("FaustBot Cloud 参考音上传未返回 refer_hash")
        return refer_hash

    # -- 合成 -------------------------------------------------------------

    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult:
        payload_text = base.require_text(text)
        _, _, prompt_language = self._reference()
        refer_hash = await self._ensure_reference()
        body = {
            "refer_hash": refer_hash,
            "text": payload_text,
            "text_language": str(lang or prompt_language or "zh"),
        }
        base_url = self._base_url()
        headers = self._headers()

        async def synthesize_once():
            resp = await base.http_post(
                f"{base_url}/v1/tts",
                label="FaustBot Cloud TTS",
                json=body,
                headers=headers,
                timeout=self.cfg.timeout_seconds,
            )
            base.check_response(resp, label="FaustBot Cloud TTS")
            return resp

        resp = await base.with_rate_limit_retry(synthesize_once, label="FaustBot Cloud TTS")
        if not resp.content:
            raise SpeechNetworkError("FaustBot Cloud TTS 返回空音频")
        return resp.content, base.response_mime(resp, "audio/wav")


def _refer_hash_from(resp, *, label: str) -> str:
    try:
        data = resp.json()
    except ValueError as exc:
        raise SpeechNetworkError(f"{label} 返回非 JSON: {base.snippet(resp.text)}") from exc
    if not isinstance(data, dict):
        raise SpeechNetworkError(f"{label} 返回非 JSON 对象")
    return str(data.get("refer_hash") or "").strip()


__all__ = ["CloudTtsProvider"]
