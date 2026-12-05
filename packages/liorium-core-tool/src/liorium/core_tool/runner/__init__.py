"""执行抽象：类型 / shell 选择 / 一次性 / 常驻 Shell / 常驻 Python / 池。"""

from __future__ import annotations

from .pool import DefaultRunnerFactory, RunnerPool
from .modules import (
    ExecuteModuleError,
    ExecuteModuleRegistry,
    MethodTable,
    ModuleMethodNotFound,
    ModuleNotRegistered,
)
from .shell_plan import SHELL_CHOICES, ShellPlan, shell_plan
from .models import (
    CompletedExecution,
    ExecRequest,
    ExecResult,
    Execution,
    Language,
    Runner,
    RunnerFactory,
    RunnerSpec,
    SessionState,
    TaskExecution,
)

__all__ = [
    "CompletedExecution",
    "DefaultRunnerFactory",
    "ExecRequest",
    "ExecResult",
    "ExecuteModuleError",
    "ExecuteModuleRegistry",
    "Execution",
    "Language",
    "MethodTable",
    "ModuleMethodNotFound",
    "ModuleNotRegistered",
    "Runner",
    "RunnerFactory",
    "RunnerPool",
    "RunnerSpec",
    "SHELL_CHOICES",
    "SessionState",
    "ShellPlan",
    "TaskExecution",
    "shell_plan",
]
