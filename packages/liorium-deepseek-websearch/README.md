# liorium-deepseek-websearch

DeepSeek 官方网页搜索 / 抓取 API 的 Liorium 能力包：把 **Search** 和 **Fetch** 两个工具装成
`deepseekSearch` realm。

- `Search` → `POST https://api.deepseek.com/v1/tools/search`
- `Fetch` → `POST https://api.deepseek.com/v1/tools/fetch`

接口文档：

- <https://api-docs.deepseek.com/zh-cn/api/search>
- <https://api-docs.deepseek.com/zh-cn/api/fetch>

## 快速开始

```python
from liorium.agent import AgentSpec, RealmSpec, LioriumAgent
from liorium.deepseek_websearch import DeepSeekSearchRealm

agent = LioriumAgent(
    spec=AgentSpec(
        id="demo",
        inbox_dir=...,
        model="...",
        realms=[
            RealmSpec(
                id="deepseekSearch",
                config={"api_key": "sk-..."},   # 也可以留给环境变量
            )
        ],
    ),
    realm_factories={"deepseekSearch": DeepSeekSearchRealm},
    ...
)
```

profile 写法（密钥可以用 `${DEEPSEEK_API_KEY}` 展开，不必把明文写进 JSON）：

```json
{
  "id": "deepseekSearch",
  "source": "liorium.deepseek_websearch:DeepSeekSearchRealm",
  "config": {
    "api_key": "${DEEPSEEK_API_KEY}",
    "max_retries": 2
  }
}
```

## 配置

`DeepSeekSearchRealm.Config`（Pydantic，`extra="forbid"`）：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `api_key` | `""` | Bearer 凭据；空时读 `DEEPSEEK_API_KEY`，再读 `LIORIUM_DEEPSEEK_API_KEY` |
| `base_url` | `https://api.deepseek.com` | API 根地址；端点固定为 `/v1/tools/...` |
| `timeout` | `30.0` | 单次请求超时（秒） |
| `max_retries` | `2` | 408 / 429 / 5xx / 网络错误的额外尝试次数（0～5） |
| `retry_backoff` | `0.5` | 指数退避基数（秒） |
| `max_retry_delay` | `5.0` | 单次重试等待上限（秒），`Retry-After` 也受限 |

API key 缺失会让 realm 在 `start()` 时标 `failed`，不会静默退化成“搜索永远无结果”。

## 工具

### `Search`

```text
Search(
    query,                    # 1～128 字符，支持 site: / -site: / "短语" / lang: / after: / before:
    count=10,                 # 1～50
    ori_question=None,        # 触发搜索的原始问题，帮助理解意图
    localization="",          # 优先本地化结果的 IP 地址
    need_content=False,       # true 时返回网页正文
)
```

返回渲染后的 Markdown：序号、标题、URL、站点 / 发布时间 / 权威性 / 相关度、摘要，
以及 `need_content=true` 时的正文。没有结果时返回明确的“没有结果”文本。

### `Fetch`

```text
Fetch(url)                    # http/https、含 host、不能带用户名密码、≤ 8192 字符
```

返回 `# 标题` + Markdown 正文。Fetch 的 403 / 404（安全策略、无法提取正文）会以
`RealmError` 报告，不返回半成品。

## 错误与重试

| HTTP | 行为 |
|---|---|
| 408 / 429 / 5xx | 按 `max_retries` + 指数退避重试；429 优先遵守 `Retry-After` |
| 网络错误 | 同上重试 |
| 400 / 401 / 402 / 403 / 404 / 413 | 立即失败，错误信息带状态码、API `message`/`code` 与简短提示 |

Search 与 Fetch 都是只读请求，重试不会产生写副作用。

## 实例作用域

`instance_scope="tree"`：整棵 Agent 树共享一份 HTTP 连接和工具实例；子代理借用工具时
不会重复 `start()`。realm 没有 VFS 挂载、没有状态、没有周期上下文。

## 测试

```bash
uv run pytest -q packages/liorium-deepseek-websearch
```

测试用 `httpx.MockTransport`，不访问真实 API。
