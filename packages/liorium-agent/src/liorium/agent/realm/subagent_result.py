"""``SubagentResultRealm`` —— 子代理的最终结论通道（``finalResultTool``）。

faust 的 ``finalResultTool`` 对应物：每个子代理 Agent 装配**一份**这个 realm，
``finalResultTool(result=...)`` 把模型整理的结论写回父侧 ``ChildRecord``，
立刻落盘（``subagents://<name>/finalResult.md``）并发 ``finalResult`` 事件。

为什么不放进父的 ``SubagentRealm``：工具表是按 Agent 装配的 —— 父的
建 / 启动子代理的写接口（``TASK.md`` / ``input.md``）不该出现在子代理的工具里；而每个子代理
必须绑定到**自己的** ``ChildRecord``。所以它是 ``instance_scope="agent"``
的独立 realm，由 ``SubagentRealm._ensure_agent()`` 用闭包工厂按子代理构造。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from liorium.realm_base import BaseRealm, realm_tool

if TYPE_CHECKING:  # pragma: no cover
    from .subagent import ChildRecord, SubagentRealm

SUBAGENT_RESULT_REALM_ID = "subagent_result"
"""realm id（``RealmSpec(id=...)`` 与工厂键）。"""

FINAL_RESULT_TOOL_NAME = "finalResultTool"
"""工具名与 faust 保持一致（见 ``docs/design/subagent.md`` 的冻结格式）。"""


class SubagentResultRealm(BaseRealm):
    """只提供一个工具：把最终结论写回父侧的 ``ChildRecord``。"""

    id = SUBAGENT_RESULT_REALM_ID
    instance_scope = "agent"
    """每个子代理一份：工具必须绑定它自己的 ``ChildRecord``。"""
    state_scope = "agent"

    def __init__(
        self,
        *,
        owner: "SubagentRealm",
        record: "ChildRecord",
        spec: Any = None,
    ) -> None:
        super().__init__(spec)
        self.owner = owner
        self.record = record

    @realm_tool(
        name=FINAL_RESULT_TOOL_NAME,
        description="设置当前 Subagent 的最终结论与总结。完成任务后始终调用一次。",
    )
    async def set_final_result(self, result: str) -> str:
        await self.owner.set_final_result(self.record, result)
        return "最终结果已记录"


__all__ = [
    "FINAL_RESULT_TOOL_NAME",
    "SUBAGENT_RESULT_REALM_ID",
    "SubagentResultRealm",
]
