"""Araya 记忆自动维护子系统（内置于 ``MemoryRealm``，默认关闭）。"""

from __future__ import annotations

from .agent import ArayaToolRealm, run_araya_agent
from .api import ArayaAPI
from .loop import (
    MAX_STEPS,
    MAX_TIMEOUT_SECONDS,
    ArayaLoopError,
    ArayaStepLimitError,
    ArayaTimeoutError,
    run_tool_loop,
)
from .prompt import AUTO_INDEX_TEMPLATE, MAINTENANCE_SYSTEM_PROMPT, build_instruction
from .runner import ArayaMaintainer
from .state import (
    DEFAULT_IDLE_MINUTES,
    STATE_KEY,
    MaintenanceState,
    MaintenanceStateError,
    default_maintenance_state,
    normalize_maintenance_state,
    validate_idle_minutes,
)
from .tools import ArayaToolContext, build_araya_tools, is_araya_path, query_changes

__all__ = [
    "AUTO_INDEX_TEMPLATE",
    "ArayaAPI",
    "ArayaLoopError",
    "ArayaMaintainer",
    "ArayaStepLimitError",
    "ArayaTimeoutError",
    "ArayaToolContext",
    "ArayaToolRealm",
    "DEFAULT_IDLE_MINUTES",
    "MAX_STEPS",
    "MAX_TIMEOUT_SECONDS",
    "MAINTENANCE_SYSTEM_PROMPT",
    "MaintenanceState",
    "MaintenanceStateError",
    "STATE_KEY",
    "build_araya_tools",
    "build_instruction",
    "default_maintenance_state",
    "is_araya_path",
    "normalize_maintenance_state",
    "query_changes",
    "run_araya_agent",
    "run_tool_loop",
    "validate_idle_minutes",
]
