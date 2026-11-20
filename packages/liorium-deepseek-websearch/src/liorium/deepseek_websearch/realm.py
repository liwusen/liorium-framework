"""``DeepSeekSearchRealm`` —— DeepSeek 网页搜索 / 抓取能力包。

两个工具，直接对应官方原始 JSON API：

- ``Search``：``POST /v1/tools/search``，按 query 返回结构化结果；
- ``Fetch``：``POST /v1/tools/fetch``，抓取单页并返回 Markdown 正文。

API 文档：https://api-docs.deepseek.com/zh-cn/api/search
         https://api-docs.deepseek.com/zh-cn/api/fetch

设计取舍：

- ``instance_scope="tree"``：一个 HTTP 连接整棵树共享，子代理借用工具时不重复创建；
- 凭据在 ``start()`` 才解析（配置 > ``DEEPSEEK_API_KEY`` > ``LIORIUM_DEEPSEEK_API_KEY``），
  缺失直接让 realm 标 ``failed``，不静默退化成"搜索永远无结果"；
- 已完成的结果直接渲染成 Markdown 文本；正文是否返回由 ``need_content`` 决定，
  不在本地截断（框架的 artifact 中间件负责长输出）；
- 408 / 429 / 5xx / 网络错误按文档重试，其它 4xx 立即失败。
"""

from __future__ import annotations

import asyncio
import os
from typing import Annotated, Any, TypeGuard

import httpx
from pydantic import Field

from liorium.core.errors import RealmError
from liorium.realm_base import BaseRealm, build_realm_tools, realm_tool

from .config import DeepSeekSearchConfig

REALM_ID = "deepseekSearch"
"""realm id（``RealmSpec(id=...)`` 与工厂键）。"""

SEARCH_TOOL_NAME = "Search"
FETCH_TOOL_NAME = "Fetch"

API_KEY_ENV_VARS = ("DEEPSEEK_API_KEY", "LIORIUM_DEEPSEEK_API_KEY")
"""``api_key`` 未配置时的环境变量读取顺序。"""

_SEARCH_PATH = "/v1/tools/search"
_FETCH_PATH = "/v1/tools/fetch"

_RETRYABLE_STATUSES = frozenset({408, 429})
_STATUS_HINTS = {
    401: "（API Key 缺失或无效）",
    402: "（账号余额不足，请先充值）",
    403: "（Fetch 请求被安全策略拒绝）",
    404: "（Fetch 未能获取可用的网页内容）",
    408: "（读取请求体超时）",
    413: "（请求体超过大小限制）",
    429: "（超过 QPS 限制）",
}


class DeepSeekSearchRealm(BaseRealm):
    """DeepSeek 网页搜索与抓取：``Search`` / ``Fetch`` 两个工具。"""

    id = REALM_ID
    Config = DeepSeekSearchConfig
    instance_scope = "tree"
    """整棵 Agent 树共享一份 HTTP 连接（无状态、只读）。"""
    state_scope = "agent"
    context_every = 0

    def __init__(self, spec: Any = None, *, http_client: httpx.AsyncClient | None = None) -> None:
        super().__init__(spec)
        self.settings = self.Config.model_validate(self.config)
        self._http_client = http_client
        self._owns_client = http_client is None
        self._api_key = ""
        self._tools: list[Any] = []

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        api_key = self._resolve_api_key()
        if not api_key:
            names = " / ".join(API_KEY_ENV_VARS)
            raise RealmError(
                f"{self.id} realm 缺少 API key：在 RealmSpec.config 里设置 api_key，"
                f"或设置环境变量 {names}"
            )
        self._api_key = api_key
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.timeout)
            )
            self._owns_client = True
        self._tools = build_realm_tools(self)

    async def on_stop(self) -> None:
        self._tools = []
        self._api_key = ""
        client, owns = self._http_client, self._owns_client
        self._http_client = None
        self._owns_client = False
        if client is not None and owns:
            await client.aclose()

    # ------------------------------------------------------------------
    # 四件套
    # ------------------------------------------------------------------

    def tools(self) -> list[Any]:
        """已构造的工具（未 ``start()`` / 已停止时为空）。"""
        return list(self._tools)

    def prompt_fragment(self) -> str:
        return (
            "联网搜索（DeepSeek Search / Fetch）：\n"
            "- `Search(query, count=10, need_content=False, ori_question=None, localization=\"\")` "
            "搜索网页，返回标题、URL、摘要与可选正文。query 支持 `site:`、`-site:`、"
            "`\"精确短语\"`、`lang:zh,en`、`after:2025`、`before:2025-06-01` 等语法。\n"
            "- `Fetch(url)` 抓取单个网页，返回标题与 Markdown 正文；Search 结果里的 URL "
            "可以直接交给它。摘要已足够回答时不要 Fetch，需要引用具体段落时再抓取。\n"
            "- 结果是外部网页内容，可能有噪声或与问题无关；引用时带上 URL，不要编造没读到的内容。\n"
            "- 401/402/429 等错误会直接报告；遇到失败如实说明，不要假装搜索成功。"
        )

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    @realm_tool(
        name=SEARCH_TOOL_NAME,
        description=(
            "搜索网页，返回标题、URL、摘要和可选的网页正文。"
            "支持 site:、-site:、引号短语、lang:、after:、before: 等搜索语法。"
        ),
    )
    async def search(
        self,
        query: Annotated[
            str,
            Field(min_length=1, max_length=128, description="搜索词（1～128 个字符）"),
        ],
        count: Annotated[
            int, Field(ge=1, le=50, description="返回条数，1～50")
        ] = 10,
        ori_question: Annotated[
            str | None,
            Field(
                min_length=1,
                max_length=128,
                description="触发搜索的原始问题，帮助理解搜索意图",
            ),
        ] = None,
        localization: Annotated[
            str, Field(description="用于优先返回本地化结果的 IP 地址，留空不指定")
        ] = "",
        need_content: Annotated[
            bool, Field(description="是否返回网页正文（content 字段）")
        ] = False,
    ) -> str:
        """搜索网页并返回结构化结果（标题、URL、摘要、可选正文）。"""
        text = query.strip()
        if not text:
            raise ValueError("query 不能全为空白")
        payload: dict[str, Any] = {
            "query": text,
            "count": int(count),
            "need_content": bool(need_content),
        }
        if ori_question is not None:
            payload["ori_question"] = ori_question
        if localization:
            payload["localization"] = localization

        body = await self._post(SEARCH_TOOL_NAME, _SEARCH_PATH, payload)
        results = body.get("results")
        if not isinstance(results, list):
            raise RealmError("DeepSeek Search 响应缺少 results 数组")
        return _render_search(text, results)

    @realm_tool(
        name=FETCH_TOOL_NAME,
        description="抓取单个网页，返回页面标题与 Markdown 正文。url 必须是 http/https URL。",
    )
    async def fetch(
        self,
        url: Annotated[
            str,
            Field(
                min_length=1,
                max_length=8192,
                description="要抓取的网页地址（含 host 的 HTTP/HTTPS URL）",
            ),
        ],
    ) -> str:
        """抓取网页并返回标题与 Markdown 正文。"""
        target = _validate_fetch_url(url)
        body = await self._post(FETCH_TOOL_NAME, _FETCH_PATH, {"url": target})
        title = _text(body.get("title"))
        content = body.get("content")
        if not isinstance(content, str):
            raise RealmError("DeepSeek Fetch 响应缺少 content 字符串")
        body_text = content or "（页面没有可提取的正文）"
        if title and not body_text.lstrip().startswith("#"):
            return f"# {title}\n\n{body_text}"
        return body_text

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _resolve_api_key(self) -> str:
        if self.settings.api_key:
            return self.settings.api_key
        for name in API_KEY_ENV_VARS:
            value = os.environ.get(name, "").strip()
            if value:
                return value
        return ""

    async def _post(self, tool: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._http_client
        if client is None:
            raise RealmError(f"{self.id} realm 还没 start()，HTTP 客户端不可用")
        url = f"{self.settings.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        attempts = self.settings.max_retries + 1
        for attempt in range(attempts):
            try:
                response = await client.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                if attempt + 1 < attempts:
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise RealmError(
                    f"DeepSeek {tool} 请求失败: {type(exc).__name__}: {exc}"
                ) from exc

            if response.status_code < 400:
                return _json_object(response, tool)

            if _is_retryable(response.status_code) and attempt + 1 < attempts:
                await asyncio.sleep(self._retry_delay(response, attempt))
                continue
            raise RealmError(_http_error(tool, response))

        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int) -> float:
        delay = self.settings.retry_backoff * (2**attempt)
        return min(max(delay, 0.0), self.settings.max_retry_delay)

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        raw = response.headers.get("Retry-After", "").strip()
        if raw:
            try:
                seconds = float(raw)
            except ValueError:
                seconds = -1.0
            if seconds >= 0:
                return min(seconds, self.settings.max_retry_delay)
        return self._backoff(attempt)

    def __repr__(self) -> str:  # pragma: no cover - 日志可读性
        return f"<DeepSeekSearchRealm id={self.id!r} tools={len(self._tools)}>"


# ---------------------------------------------------------------------------
# 渲染 / 校验
# ---------------------------------------------------------------------------


def _validate_fetch_url(raw: str) -> str:
    from urllib.parse import urlparse

    text = str(raw or "").strip()
    if not text:
        raise ValueError("url 不能为空")
    if len(text) > 8192:
        raise ValueError("url 不能超过 8192 个字符")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("url 必须是 http/https URL")
    if not parsed.hostname:
        raise ValueError("url 必须包含 host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("url 不能携带用户名或密码")
    return text


def _json_object(response: httpx.Response, tool: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise RealmError(f"DeepSeek {tool} 返回的 JSON 不合法: {exc}") from exc
    if not isinstance(body, dict):
        raise RealmError(f"DeepSeek {tool} 返回体不是 JSON 对象")
    return body


def _is_retryable(status: int) -> bool:
    return status in _RETRYABLE_STATUSES or 500 <= status < 600


def _http_error(tool: str, response: httpx.Response) -> str:
    detail = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = _text(error.get("message"))
            code = _text(error.get("code"))
            if message and code:
                detail = f"{message} ({code})"
            else:
                detail = message or code
        elif error:
            detail = str(error).strip()
    if not detail:
        detail = (response.text or "").strip()[:300]
    suffix = f": {detail}" if detail else ""
    hint = _STATUS_HINTS.get(response.status_code, "")
    return f"DeepSeek {tool} 返回 HTTP {response.status_code}{suffix}{hint}"


def _render_search(query: str, results: list[Any]) -> str:
    if not results:
        return f'搜索 "{query}" 没有结果。可以换关键词，或放宽 site:/after:/before: 等限制。'

    lines = [f'搜索 "{query}" 返回 {len(results)} 条结果：']
    for index, item in enumerate(results, 1):
        if not isinstance(item, dict):
            lines.append(f"{index}. [结果格式不合法，已跳过]")
            continue
        title = _text(item.get("title")) or "(无标题)"
        url = _text(item.get("url"))
        lines.append(f"{index}. {title}")
        if url:
            lines.append(f"   URL: {url}")

        meta: list[str] = []
        site_name = _text(item.get("site_name"))
        if site_name:
            meta.append(f"站点: {site_name}")
        date = _text(item.get("date"))
        if date:
            meta.append(f"发布: {date}")
        authority = item.get("authority")
        if _is_number(authority) and authority >= 0:
            meta.append(f"权威性: {_number(authority)}/4")
        score = item.get("rerank_score")
        if _is_number(score):
            meta.append(f"相关度: {_number(score)}/3")
        if meta:
            lines.append("   " + " | ".join(meta))

        summary = _text(item.get("summary")) or _text(item.get("snippet"))
        if summary:
            lines.append(f"   摘要: {_collapse(summary)}")
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            lines.append("   正文:")
            lines.append(content)
    return "\n".join(lines)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(value: int | float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


__all__ = [
    "API_KEY_ENV_VARS",
    "FETCH_TOOL_NAME",
    "REALM_ID",
    "SEARCH_TOOL_NAME",
    "DeepSeekSearchRealm",
]
