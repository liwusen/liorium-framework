"""``HarnessPort`` 的 Agent 实现：桥回调工具 / 事件 / 用量 / 状态。"""

from __future__ import annotations

import base64
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from liorium.core.errors import HarnessError
from liorium.core.log import get_logger
from liorium.core.ports import ToolDescriptor
from liorium.core.redact import redact_secrets
from liorium.core.types import ev_realm
from liorium.realm_base import overrides_hook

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

    def __init__(self, agent: LioriumAgent, realm_id: str = "") -> None:
        self._agent = agent
        self._realm_id = realm_id or "bridge"
        self._log = get_logger(f"harness.{agent.spec.id}.{self._realm_id}")

    def info(self) -> Mapping[str, Any]:
        agent = self._agent
        vfs = getattr(agent, "vfs", None)
        mounts = sorted(str(prefix) for prefix in vfs.mounts) if vfs is not None else []
        return {
            "agent_id": agent.spec.id,
            "thread_id": agent.thread_id,
            "turn_id": CURRENT_TURN_ID.get() or agent._worker.current_turn_id,
            "workspace_root": str(agent.spec.effective_workspace_root),
            "model": agent.spec.model,
            "api_format": agent.api_format or "",
            "realms": [item.id for item in agent.realms.status()],
            "mounts": mounts,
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

    async def invoke_tool(
        self,
        name: str,
        args: Mapping[str, Any],
        *,
        allow_execute: bool = False,
    ) -> Any:
        if name == "execute" and not allow_execute:
            raise HarnessError(
                "不允许从被执行的代码递归调用 execute；受信 realm 需显式 allow_execute=True"
            )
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

    # -- 调试视图（Monitor 用；不影响回合） --------------------------------

    def queues(self) -> Mapping[str, Any]:
        """输入队列快照：bucket 计数 + 每条 pending 条目的只读事实。"""
        agent = self._agent
        inbox = agent._inbox
        queues = agent.queues
        status = agent.status()
        counts = {str(name).lower(): int(count) for name, count in status.pending_by_bucket}
        labels = {
            "immediate": ("IMMEDIATE", "立即投递；可取消在途且未外化的模型轮。", True),
            "major": ("MAJOR", "排队等当前回合结束。", True),
            "batched": ("BATCHED", "按合批窗口到期后开自己的回合。", True),
            "environment": ("ENVIRONMENT", "永不开回合；只在安全点作为 context 搭车。", False),
        }
        buckets = []
        for key, (label, description, opens_turn) in labels.items():
            buckets.append(
                {
                    "id": key,
                    "label": label,
                    "count": counts.get(key, 0),
                    "opens_turn": opens_turn,
                    "description": description,
                }
            )

        now = time.monotonic()
        items = []
        for item in queues.list():
            payload = _jsonable(item)
            pushed_at = payload.get("pushed_at")
            deadline = payload.get("deadline")
            if isinstance(pushed_at, (int, float)) and pushed_at > 0:
                payload["age_seconds"] = max(0.0, now - float(pushed_at))
            else:
                payload["age_seconds"] = None
            if isinstance(deadline, (int, float)):
                payload["deadline_in_seconds"] = max(0.0, float(deadline) - now)
            else:
                payload["deadline_in_seconds"] = None
            items.append(payload)

        window = inbox.batch_window
        return {
            "queue_depth": status.queue_depth,
            "pending_context": status.pending_context,
            "buckets": buckets,
            "items": items,
            "queue_max": inbox.queue_max,
            "env_interval": inbox.env_interval,
            "env_remaining": inbox.env_interval_remaining(),
            "batch_window": {
                "quiet_gap": window.quiet_gap,
                "min_age": window.min_age,
                "max_age": window.max_age,
                "max_size": window.max_size,
            },
        }

    def system_prompts(self) -> Mapping[str, Any]:
        """当前 system prompt 全文 + 按来源拆分的片段。"""
        prompt = self._agent._prompt
        if prompt is None:
            return {"text": "", "fingerprint": "", "parts": []}
        parts = []
        for part in getattr(prompt, "parts", ()) or ():
            parts.append(
                {
                    "source": str(getattr(part, "source", "") or ""),
                    "label": str(getattr(part, "label", "") or ""),
                    "kind": str(getattr(part, "kind", "") or ""),
                    "text": str(getattr(part, "text", "") or ""),
                }
            )
        if not parts:
            for name, text in getattr(prompt, "sections", ()) or ():
                parts.append(
                    {
                        "source": f"section:{name}",
                        "label": str(name),
                        "kind": "section",
                        "text": str(text or ""),
                    }
                )
        return {
            "text": str(getattr(prompt, "text", "") or ""),
            "fingerprint": str(prompt.fingerprint()) if hasattr(prompt, "fingerprint") else "",
            "parts": parts,
        }

    def realm_detail(self, realm_id: str) -> Mapping[str, Any]:
        """一个已装配 realm 的完整只读快照（配置 / 钩子 / 工具 / 挂载）。"""
        manager = self._agent.realms
        if realm_id not in manager.order:
            raise HarnessError(f"realm 不存在: {realm_id}")
        record = manager.record(realm_id)
        instance = record.instance
        status = next(
            (item for item in manager.status() if getattr(item, "id", "") == realm_id),
            None,
        )
        hooks = [
            name
            for name in (
                "tools",
                "prompt_fragment",
                "middleware",
                "mounts",
                "skills",
                "dirty",
                "context_items",
                "on_turn_start",
                "on_turn_end",
                "on_model_start",
                "on_message",
            )
            if overrides_hook(instance, name)
        ]
        fragment = ""
        try:
            fragment = str(instance.prompt_fragment() or "")
        except Exception as exc:  # noqa: BLE001 - 详情展示不能因一个钩子失败而中断
            fragment = f"<prompt_fragment 失败: {type(exc).__name__}: {exc}>"
        cls = type(instance)
        tools = []
        for tool in getattr(record, "tools", ()) or ():
            name = str(getattr(tool, "name", "") or "")
            if name:
                tools.append(
                    {
                        "name": name,
                        "description": str(getattr(tool, "description", "") or ""),
                    }
                )
        return {
            "id": realm_id,
            "state": getattr(status, "state", record.state),
            "error": getattr(status, "error", record.error),
            "shared": bool(getattr(status, "shared", realm_id in manager.borrowed)),
            "class": f"{cls.__module__}.{cls.__qualname__}",
            "module": cls.__module__,
            "config": redact_secrets(getattr(instance, "config", {}) or {}),
            "requires": list(getattr(instance, "requires", ()) or ()),
            "state_scope": str(getattr(instance, "state_scope", "") or ""),
            "instance_scope": str(getattr(instance, "instance_scope", "") or ""),
            "context_every": int(getattr(instance, "context_every", 0) or 0),
            "context_first": bool(getattr(instance, "context_first", False)),
            "context_due": int(getattr(status, "context_due", 0) or 0),
            "context_injections": int(getattr(status, "context_injections", 0) or 0),
            "started_at": getattr(record, "started_at", None),
            "tools": tools,
            "mounts": list(getattr(status, "mounts", ()) or ()),
            "hooks": hooks,
            "prompt_fragment": fragment,
        }


__all__ = ["AgentHarnessPort"]
