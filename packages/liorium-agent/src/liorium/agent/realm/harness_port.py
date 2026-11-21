"""``HarnessPort`` 的 Agent 实现：桥回调工具 / 事件 / 用量 / 状态。"""

from __future__ import annotations

import base64
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from liorium.core.errors import HarnessError
from liorium.core.log import get_logger
from liorium.core.ports import ToolDescriptor
from liorium.core.types import ev_realm

from ..runtime.state import CURRENT_TURN_ID

if TYPE_CHECKING:  # pragma: no cover
    from ..agent import LioriumAgent


def _jsonable(value: Any) -> Any:
    """dataclass / tuple / Path / Enum / bytes → JSON 可序列化结构。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {key: _jsonable(item) for key, item in asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def _tool_schema(tool: Any) -> Mapping[str, Any]:
    try:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        converted = convert_to_openai_tool(tool)
        function = converted.get("function", converted)
        schema = function.get("parameters")
        if isinstance(schema, Mapping):
            return schema
    except Exception:  # noqa: BLE001 - 没有 schema 也要能列出工具
        pass
    return {"type": "object", "properties": {}}


class AgentHarnessPort:
    """一个 realm 的 harness 视图；工具集是 Agent 过滤后的**原始**工具。"""

    def __init__(self, agent: "LioriumAgent", realm_id: str = "") -> None:
        self._agent = agent
        self._realm_id = realm_id or "bridge"
        self._log = get_logger(f"harness.{agent.spec.id}.{self._realm_id}")

    def info(self) -> Mapping[str, Any]:
        agent = self._agent
        return {
            "agent_id": agent.spec.id,
            "thread_id": agent.thread_id,
            "turn_id": CURRENT_TURN_ID.get() or agent._worker.current_turn_id,
            "workspace_root": str(agent.spec.effective_workspace_root),
            "model": agent.spec.model,
            "api_format": agent.api_format or "",
            "realms": [item.id for item in agent.realms.status()],
            "bridge_version": 1,
        }

    def list_tools(self) -> Sequence[ToolDescriptor]:
        tools = getattr(self._agent, "_raw_tools", {})
        return [
            ToolDescriptor(
                name=name,
                description=str(getattr(tool, "description", "") or ""),
                schema=_tool_schema(tool),
            )
            for name, tool in tools.items()
        ]

    async def invoke_tool(self, name: str, args: Mapping[str, Any]) -> Any:
        if name == "execute":
            raise HarnessError("不允许从 execute 递归调用 execute")
        tools = getattr(self._agent, "_raw_tools", {})
        tool = tools.get(name)
        if tool is None:
            raise HarnessError(f"工具不存在: {name}")
        payload = dict(args or {})
        try:
            if hasattr(tool, "ainvoke"):
                result = await tool.ainvoke(payload)
            else:  # pragma: no cover - realm 工具都是 BaseTool
                result = tool.invoke(payload)
        except HarnessError:
            raise
        except Exception as exc:  # noqa: BLE001 - 原样交给桥转换成错误帧
            raise HarnessError(f"工具 {name} 调用失败: {type(exc).__name__}: {exc}") from exc
        return _jsonable(result)

    def emit(self, name: str, data: Mapping[str, Any]) -> None:
        if not isinstance(name, str) or not name.strip():
            raise HarnessError("emit 需要非空事件名")
        self._agent._hub.publish(
            ev_realm(
                self._realm_id,
                name.strip(),
                dict(data or {}),
                CURRENT_TURN_ID.get() or self._agent._worker.current_turn_id,
            )
        )

    def log(self, level: str, message: str, **fields: Any) -> None:
        method = getattr(self._log, str(level or "info").lower(), None)
        if not callable(method):
            method = self._log.info
        if fields:
            method("%s %s", message, _jsonable(fields))
        else:
            method("%s", message)

    async def usage(self) -> Mapping[str, Any]:
        snapshot = await self._agent.usage()
        return _jsonable(snapshot)

    def status(self) -> Mapping[str, Any]:
        return _jsonable(self._agent.status())


__all__ = ["AgentHarnessPort"]
