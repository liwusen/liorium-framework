"""``liorium.deepseek_websearch`` —— DeepSeek 网页搜索 / 抓取能力包。

提供 ``deepseekSearch`` realm（``Search`` / ``Fetch`` 两个工具）。用法：

```python
from liorium.agent import AgentSpec, RealmSpec, LioriumAgent
from liorium.deepseek_websearch import DeepSeekSearchRealm

agent = LioriumAgent(
    spec=AgentSpec(
        ...,
        realms=[RealmSpec(id="deepseekSearch", config={"api_key": "sk-..."})],
    ),
    realm_factories={"deepseekSearch": DeepSeekSearchRealm},
)
```

API key 也可以放在 ``DEEPSEEK_API_KEY`` / ``LIORIUM_DEEPSEEK_API_KEY`` 环境变量里；
profile 支持 ``${DEEPSEEK_API_KEY}`` 展开。
"""

from __future__ import annotations

__version__ = "1.0.0-rc.1"

from .config import DeepSeekSearchConfig
from .realm import (
    API_KEY_ENV_VARS,
    FETCH_TOOL_NAME,
    REALM_ID,
    SEARCH_TOOL_NAME,
    DeepSeekSearchRealm,
)

__all__ = [
    "API_KEY_ENV_VARS",
    "FETCH_TOOL_NAME",
    "REALM_ID",
    "SEARCH_TOOL_NAME",
    "DeepSeekSearchConfig",
    "DeepSeekSearchRealm",
    "__version__",
]
