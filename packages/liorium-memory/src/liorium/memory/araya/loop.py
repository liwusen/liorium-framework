"""Araya 维护循环的异常、常量与兼容入口。

实际运行由 :func:`liorium.memory.araya.agent.run_araya_agent` 创建每轮临时
``LioriumAgent`` 完成；本模块不在顶层导入 ``liorium.agent`` / ``OutputStore``。
"""

from __future__ import annotations

from typing import Any

MAX_STEPS = 80
"""单轮维护最多允许的模型调用次数。"""
MAX_TIMEOUT_SECONDS = 15 * 60
"""单轮维护总超时（秒）。"""


class ArayaLoopError(RuntimeError):
    """维护循环失败的基类。"""


class ArayaStepLimitError(ArayaLoopError):
    """模型调用次数超过上限。"""


class ArayaTimeoutError(ArayaLoopError, TimeoutError):
    """维护循环超时。"""


_STEP_LIMIT_MARKER = "单回合模型调用超过上限"


def _map_agent_error(detail: str, *, max_steps: int) -> ArayaLoopError:
    """把 LioriumAgent 的 ``error`` 终态文本映射回 Araya 异常类型。"""
    text = str(detail or "维护回合失败")
    if _STEP_LIMIT_MARKER in text:
        return ArayaStepLimitError(
            f"维护循环超过最大步数 {int(max_steps)}（{text}）"
        )
    if text.startswith("维护"):
        return ArayaLoopError(text)
    return ArayaLoopError(f"维护回合失败: {text}")


async def run_tool_loop(
    chat_model: Any,
    tools: list[Any],
    *,
    system_prompt: str,
    instruction: str,
    max_steps: int = MAX_STEPS,
    timeout: float = MAX_TIMEOUT_SECONDS,
) -> str:
    """兼容旧入口：把固定工具交给临时 ``LioriumAgent`` 执行一轮。"""
    if chat_model is None:
        raise ArayaLoopError("没有可用的主模型（ctx.chat_model）")
    if int(max_steps) <= 0:
        raise ValueError("max_steps 必须大于 0")
    if float(timeout) <= 0:
        raise ValueError("timeout 必须大于 0")
    from .agent import run_tools_with_agent

    return await run_tools_with_agent(
        chat_model,
        tools,
        system_prompt=system_prompt,
        instruction=instruction,
        max_steps=int(max_steps),
        timeout=float(timeout),
    )


__all__ = [
    "ArayaLoopError",
    "ArayaStepLimitError",
    "ArayaTimeoutError",
    "MAX_STEPS",
    "MAX_TIMEOUT_SECONDS",
    "run_tool_loop",
]
