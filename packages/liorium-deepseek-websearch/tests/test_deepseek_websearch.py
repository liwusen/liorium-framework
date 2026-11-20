"""``DeepSeekSearchRealm``：工具装配、请求体、渲染、重试与错误。

全部用 ``httpx.MockTransport``，不访问真实 API。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from liorium.core.errors import RealmError
from liorium.deepseek_websearch import (
    FETCH_TOOL_NAME,
    REALM_ID,
    SEARCH_TOOL_NAME,
    DeepSeekSearchRealm,
)
from liorium.realm_base import JsonStateStore, RealmContext


def make_handler(responder: Any, calls: list[httpx.Request]) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return responder(request)

    return handle


async def started(
    tmp_path: Path,
    responder: Any,
    *,
    config: dict[str, Any] | None = None,
) -> tuple[DeepSeekSearchRealm, list[httpx.Request], httpx.AsyncClient]:
    calls: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(make_handler(responder, calls)))
    params = dict(config or {})
    realm = DeepSeekSearchRealm(SimpleNamespace(params=params), http_client=client)
    ctx = RealmContext(
        realm_id=REALM_ID,
        vfs=None,  # type: ignore[arg-type] - 本 realm 不用 VFS
        state=JsonStateStore(tmp_path / "realm_state" / "deepseekSearch.json", realm_id=REALM_ID),
        config=params,
    )
    # 与 RealmManager.start() 一致：先 load 再 start
    ctx.state.load()
    await realm.start(ctx)
    return realm, calls, client


def tool(realm: DeepSeekSearchRealm, name: str) -> Any:
    for item in realm.tools():
        if item.name == name:
            return item
    raise AssertionError(f"没有工具 {name}: {[item.name for item in realm.tools()]}")


def payload(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


async def test_start_exposes_search_and_fetch(tmp_path: Path) -> None:
    realm, _calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(200, json={"results": []}),
        config={"api_key": "k"},
    )
    try:
        assert realm.id == REALM_ID
        assert realm.instance_scope == "tree"
        assert [item.name for item in realm.tools()] == [SEARCH_TOOL_NAME, FETCH_TOOL_NAME]
        assert realm.mounts() == {}
        assert realm.context_items is not None
        schema = tool(realm, SEARCH_TOOL_NAME).args_schema.model_json_schema()
        assert schema["required"] == ["query"]
        assert schema["properties"]["count"]["default"] == 10
        assert schema["properties"]["need_content"]["default"] is False
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_search_request_and_rendering(tmp_path: Path) -> None:
    body = {
        "results": [
            {
                "rerank_score": 2.4,
                "title": "DeepSeek V4 模型发布",
                "url": "https://example.com/deepseek-v4",
                "snippet": "短摘要",
                "summary": "长摘要\n第二行",
                "content": "网页正文",
                "site_name": "Example News",
                "site_icon": "https://example.com/favicon.ico",
                "date": "2026-06-01T00:00:00+00:00",
                "authority": 3,
            }
        ]
    }
    realm, calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(200, json=body),
        config={"api_key": "config-key"},
    )
    try:
        result = await tool(realm, SEARCH_TOOL_NAME).ainvoke(
            {
                "query": "  DeepSeek V4  ",
                "count": 5,
                "ori_question": "V4 发布了什么？",
                "localization": "203.0.113.7",
                "need_content": True,
            }
        )
        assert len(calls) == 1
        request = calls[0]
        assert request.method == "POST"
        assert str(request.url) == "https://api.deepseek.com/v1/tools/search"
        assert request.headers["Authorization"] == "Bearer config-key"
        assert request.headers["Content-Type"] == "application/json"
        assert payload(request) == {
            "query": "DeepSeek V4",
            "count": 5,
            "need_content": True,
            "ori_question": "V4 发布了什么？",
            "localization": "203.0.113.7",
        }

        assert '搜索 "DeepSeek V4" 返回 1 条结果' in result
        assert "1. DeepSeek V4 模型发布" in result
        assert "URL: https://example.com/deepseek-v4" in result
        assert "站点: Example News" in result
        assert "发布: 2026-06-01T00:00:00+00:00" in result
        assert "权威性: 3/4" in result
        assert "相关度: 2.4/3" in result
        assert "摘要: 长摘要 第二行" in result
        assert "正文:\n网页正文" in result
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_search_omits_optional_fields_and_empty_results(tmp_path: Path) -> None:
    realm, calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(200, json={"results": []}),
        config={"api_key": "k"},
    )
    try:
        result = await tool(realm, SEARCH_TOOL_NAME).ainvoke({"query": "nothing"})
        assert payload(calls[0]) == {
            "query": "nothing",
            "count": 10,
            "need_content": False,
        }
        assert '搜索 "nothing" 没有结果' in result
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_search_uses_env_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("LIORIUM_DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("LIORIUM_DEEPSEEK_API_KEY", "env-key")
    realm, calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(200, json={"results": []}),
        config={},
    )
    try:
        await tool(realm, SEARCH_TOOL_NAME).ainvoke({"query": "q"})
        assert calls[0].headers["Authorization"] == "Bearer env-key"
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_missing_api_key_fails_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("LIORIUM_DEEPSEEK_API_KEY", raising=False)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    realm = DeepSeekSearchRealm(SimpleNamespace(params={}), http_client=client)
    ctx = RealmContext(
        realm_id=REALM_ID,
        vfs=None,  # type: ignore[arg-type]
        state=JsonStateStore(tmp_path / "realm_state" / "deepseekSearch.json", realm_id=REALM_ID),
    )
    ctx.state.load()
    try:
        with pytest.raises(RealmError, match="缺少 API key"):
            await realm.start(ctx)
    finally:
        await client.aclose()


async def test_fetch_request_and_rendering(tmp_path: Path) -> None:
    realm, calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(
            200, json={"title": "示例文章", "content": "# 示例文章\n\n正文内容。"}
        ),
        config={"api_key": "k"},
    )
    try:
        result = await tool(realm, FETCH_TOOL_NAME).ainvoke({"url": "https://example.com/a"})
        assert str(calls[0].url) == "https://api.deepseek.com/v1/tools/fetch"
        assert payload(calls[0]) == {"url": "https://example.com/a"}
        assert result == "# 示例文章\n\n正文内容。"
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_fetch_rejects_invalid_url_without_request(tmp_path: Path) -> None:
    realm, calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(200, json={"title": "", "content": "x"}),
        config={"api_key": "k"},
    )
    try:
        for bad in ("ftp://example.com/a", "example.com", "https://user:pass@example.com/a"):
            with pytest.raises(ValueError):
                await tool(realm, FETCH_TOOL_NAME).ainvoke({"url": bad})
        assert calls == []
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_retries_429_then_succeeds(tmp_path: Path) -> None:
    responses = [
        httpx.Response(429, json={"error": {"message": "slow down", "code": "rate_limit"}}),
        httpx.Response(200, json={"results": []}),
    ]

    def responder(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    realm, calls, client = await started(
        tmp_path,
        responder,
        config={"api_key": "k", "max_retries": 1, "retry_backoff": 0},
    )
    try:
        result = await tool(realm, SEARCH_TOOL_NAME).ainvoke({"query": "q"})
        assert len(calls) == 2
        assert "没有结果" in result
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_401_is_not_retried_and_reports_api_error(tmp_path: Path) -> None:
    realm, calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(
            401,
            json={
                "error": {
                    "message": "Authentication Fails",
                    "type": "authentication_error",
                    "param": None,
                    "code": "invalid_api_key",
                }
            },
        ),
        config={"api_key": "bad", "max_retries": 3, "retry_backoff": 0},
    )
    try:
        with pytest.raises(RealmError) as excinfo:
            await tool(realm, SEARCH_TOOL_NAME).ainvoke({"query": "q"})
        assert len(calls) == 1
        message = str(excinfo.value)
        assert "HTTP 401" in message
        assert "Authentication Fails" in message
        assert "invalid_api_key" in message
        assert "API Key 缺失或无效" in message
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_malformed_search_response_raises(tmp_path: Path) -> None:
    realm, _calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(200, json={"results": "not-a-list"}),
        config={"api_key": "k"},
    )
    try:
        with pytest.raises(RealmError, match="results"):
            await tool(realm, SEARCH_TOOL_NAME).ainvoke({"query": "q"})
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()


async def test_retry_after_is_capped(tmp_path: Path) -> None:
    realm, _calls, client = await started(
        tmp_path,
        lambda request: httpx.Response(429, headers={"Retry-After": "999"}),
        config={"api_key": "k", "max_retries": 1, "retry_backoff": 0, "max_retry_delay": 2.5},
    )
    try:
        delay = realm._retry_delay(httpx.Response(429, headers={"Retry-After": "999"}), 0)
        assert delay == 2.5
    finally:
        await realm.stop(realm.ctx)
        await client.aclose()
