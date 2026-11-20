"""``DeepSeekSearchRealm.Config``：realm 的可序列化配置。

凭据优先级：``RealmSpec.config["api_key"]`` > ``DEEPSEEK_API_KEY`` >
``LIORIUM_DEEPSEEK_API_KEY``。空 ``api_key`` 是合法默认值 —— profile 可以只写
``{"base_url": "..."}``，把密钥留在环境变量里（profile 支持 ``${VAR}`` 展开）。
"""

from __future__ import annotations

from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DeepSeekSearchConfig(BaseModel):
    """DeepSeek 网页搜索 / 抓取能力包的配置。"""

    model_config = ConfigDict(extra="forbid")

    api_key: str = ""
    """Bearer 凭据；为空时从环境变量读取（见模块文档）。"""

    base_url: str = "https://api.deepseek.com"
    """API 根地址；端点固定为 ``/v1/tools/search`` 与 ``/v1/tools/fetch``。"""

    timeout: float = Field(default=30.0, gt=0)
    """单次 HTTP 请求超时（秒）。"""

    max_retries: int = Field(default=2, ge=0, le=5)
    """可重试错误（408 / 429 / 5xx / 网络错误）的额外尝试次数。"""

    retry_backoff: float = Field(default=0.5, ge=0)
    """指数退避基数（秒）：第 n 次重试等待 ``retry_backoff * 2 ** n``。"""

    max_retry_delay: float = Field(default=5.0, ge=0)
    """单次重试等待上限（秒）；``Retry-After`` 也会被限制在这个值内。"""

    @field_validator("api_key")
    @classmethod
    def _strip_api_key(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        text = str(value or "").strip().rstrip("/")
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("base_url 必须是含 host 的 http(s) URL")
        if parsed.query or parsed.fragment:
            raise ValueError("base_url 不能带 query 或 fragment")
        return text


__all__ = ["DeepSeekSearchConfig"]
