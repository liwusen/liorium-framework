"""基座中间件链 —— **顺序由库固定，realm 只能往最外层追加**（计划 §4.1/§C8）。

固定顺序（外 → 内）::

    realm 中间件（按声明序）
      → context_merge    运行中到达的 Context 在安全点物化成独立 user 消息
      → mm_bridge        把 artifact 引用还原成图片块
      → tool_repair      永不允许悬空 tool_call 到达模型
      → server_tools     provider 托管工具规格（可选）
      → compact          保命压缩（payload 与主请求逐字节一致）
      → model_retry      最内层，只重放模型请求

``build_chain`` 是唯一装配点；任何重排都会破坏正确性前提（重试必须最内层，
repair 必须永远打开）。

``context_merge`` 紧跟 realm 之后（基座最外层）：它只**追加**消息，越外层越早
把新消息放进状态，内层（mm_bridge / tool_repair / compact）就能看到"最新一条
user 消息"，而它自己不需要看见任何重写。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain.agents.middleware import ModelRetryMiddleware
from liorium.core.types import ContextItem

from ...context import ContextChannel
from .compact import CompactMiddleware
from .context_merge import ContextMergeMiddleware
from .mm_bridge import MultimodalBridgeMiddleware
from .server_tools import ServerToolsMiddleware
from .tool_repair import ToolCallRepairMiddleware

#: 固定顺序的基座中间件类（不含 realm 层）
BASE_ORDER = (
    "context_merge",
    "mm_bridge",
    "tool_repair",
    "server_tools",
    "compact",
    "model_retry",
)


def build_chain(
    *,
    artifacts: Any,
    compact: CompactMiddleware | None = None,
    server_tool_specs: Sequence[Any] = (),
    max_retries: int = 2,
    realm_middlewares: Sequence[Any] = (),
    context_channel: ContextChannel | None = None,
    on_context_materialized: Callable[[Sequence[ContextItem]], None] | None = None,
    env_context: Callable[[], Sequence[ContextItem]] | None = None,
    vfs: Any = None,
    media_options: Any = None,
    media_capabilities: Sequence[str] | None = None,
    media_transport: Any = None,
    on_media_dropped: Callable[[str], None] | None = None,
    api_format: str | None = None,
) -> list[Any]:
    """装配完整中间件链：realm 外层 + 基座固定顺序。

    - ``compact`` 为 None 时（例如假模型测试）跳过压缩，但顺序其它项不变；
    - ``context_channel`` 为 None 时**不装** ``context_merge``（没有通道就没有
      待物化项，装了也是空转；宿主不用 ``inject()`` 时保持链条最短）；
    - ``on_context_materialized`` 只做观测（补 ``input.delivered`` 帧），不参与物化；
    - ``env_context``：回合进行中按 ``env_interval`` 节流取用 ``ENVIRONMENT`` 的
      同步回调，只在该中间件里生效（``context_channel`` 为空时一并失效）；
    - ``vfs``：``mm_bridge`` 请求期解析媒体引用（``None`` ⇒ 只降级成文本）。
    """
    chain: list[Any] = []
    chain.extend(realm_middlewares)
    if context_channel is not None:
        chain.append(
            ContextMergeMiddleware(
                context_channel,
                on_materialized=on_context_materialized,
                env_context=env_context,
            )
        )
    chain.append(
        MultimodalBridgeMiddleware(
            artifacts=artifacts,
            vfs=vfs,
            media_options=media_options,
            media_capabilities=media_capabilities,
            transport=media_transport,
            on_media_dropped=on_media_dropped,
            api_format=api_format,
        )
    )
    chain.append(ToolCallRepairMiddleware())
    if server_tool_specs:
        chain.append(ServerToolsMiddleware(specs=tuple(server_tool_specs)))
    if compact is not None:
        chain.append(compact)
    chain.append(
        ModelRetryMiddleware(
            max_retries=max_retries,
            retry_on=(Exception,),
            on_failure="error",
        )
    )
    return chain


__all__ = ["BASE_ORDER", "ContextMergeMiddleware", "build_chain"]
