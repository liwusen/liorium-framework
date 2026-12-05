"""liorium-speech 测试夹具：记录型假 HTTP 客户端与假 edge_tts 模块。

所有 provider 走 ``liorium.speech.providers.base.http_post/http_get``，这里只替换
该类模块里的 ``httpx.AsyncClient`` 与 ``_sleep``，不联网、不真等待。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from liorium.speech.providers import base


class RecordingHTTP:
    """按顺序返回预置响应，并记录每次请求的 method/url/kwargs。"""

    def __init__(self) -> None:
        self.responses: list[httpx.Response] = []
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.sleeps: list[float] = []

    def queue(self, *responses: httpx.Response) -> None:
        self.responses.extend(responses)

    def _take(self, method: str, url: str, kwargs: dict[str, Any]) -> httpx.Response:
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"未预置响应: {method} {url}")
        return self.responses.pop(0)

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def client(self, **kwargs: Any) -> "_RecordingClient":
        return _RecordingClient(self, **kwargs)

    @property
    def urls(self) -> list[str]:
        return [url for _, url, _ in self.calls]


class _RecordingClient:
    def __init__(self, http: RecordingHTTP, **kwargs: Any) -> None:
        self.http = http
        self.kwargs = kwargs

    async def __aenter__(self) -> "_RecordingClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.http._take("POST", url, kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.http._take("GET", url, kwargs)


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> RecordingHTTP:
    """替换 base 里的 HTTP 客户端与 sleep；返回记录器。"""
    recorder = RecordingHTTP()
    monkeypatch.setattr(base.httpx, "AsyncClient", recorder.client)
    monkeypatch.setattr(base, "_sleep", recorder._sleep)
    return recorder


def audio_response(data: bytes = b"ID3fake", mime: str = "audio/mpeg") -> httpx.Response:
    return httpx.Response(200, content=data, headers={"content-type": mime})


def json_response(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def text_response(text: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=text)


class FakeCommunicate:
    """替代 ``edge_tts.Communicate``；失败队列在实例间共享，模拟每次重试。"""

    created: list["FakeCommunicate"] = []

    def __init__(
        self,
        text: str,
        voice: str,
        *,
        rate: str = "+0%",
        pitch: str = "+0Hz",
    ) -> None:
        self.text = text
        self.voice = voice
        self.rate = rate
        self.pitch = pitch
        self.saves: list[str] = []
        FakeCommunicate.created.append(self)

    async def save(self, path: str) -> None:
        self.saves.append(path)
        Path(path).write_bytes(b"ID3fake")


def install_fake_edge(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failures: list[BaseException] | None = None,
    payload: bytes = b"ID3fake",
) -> type[FakeCommunicate]:
    """把假 edge_tts 装进 ``sys.modules``；``failures`` 非空时按顺序先抛异常。"""
    FakeCommunicate.created = []
    pending = list(failures or [])

    class _Communicate(FakeCommunicate):
        async def save(self, path: str) -> None:
            self.saves.append(path)
            if pending:
                raise pending.pop(0)
            Path(path).write_bytes(payload)

    module = types.ModuleType("edge_tts")
    module.Communicate = _Communicate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "edge_tts", module)
    return _Communicate


def install_fake_module(
    monkeypatch: pytest.MonkeyPatch, name: str, **attrs: Any
) -> types.ModuleType:
    """注入一个假模块（可选依赖替身）。"""
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module
