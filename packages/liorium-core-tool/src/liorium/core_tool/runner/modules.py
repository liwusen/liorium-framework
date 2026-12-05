"""``execute`` 的可编程模块代理注册表（2026-12-04，Agile 迁移 Phase 1）。

Python 内核里原先只有四个内置桥代理（``tool`` / ``vfs`` / ``harness`` / ``artifacts``）。
本模块让**能力包**把自己的对象以受限方法表的形式注册成内核里的一个名字，例如 Agile
注册 ``agile``（``install`` / ``list`` / ...）与 ``equeue``（``list`` / ``mute``）。

约束（写进实现，不靠调用方自觉）：

- 名字必须是标识符，且不能覆盖四个内置代理；
- **方法白名单**：只有注册时给出的方法可调用，其余一律 ``ModuleMethodNotFound``；
- 一个名字只有一个 owner；owner 重注册即热替换（方法表整体换新）；
- owner 停用后调用**明确失败**（``ModuleNotRegistered``），不静默 no-op；
- 注册 / 注销都在宿主事件循环里发生，注册表本身不加锁（同 loop 单任务使用）。
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

RESERVED_NAMES = frozenset({"tool", "vfs", "harness", "artifacts", "modules"})
"""内核里已有的桥代理 / 命名空间；注册表不允许覆盖（``BridgeError`` 不是代理名）。"""


class ExecuteModuleError(RuntimeError):
    """``execute`` 模块代理的通用错误。"""


class ModuleNotRegistered(ExecuteModuleError):
    """调用了一个没有注册（或已被 owner 注销）的模块名。"""


class ModuleMethodNotFound(ExecuteModuleError):
    """模块存在，但调用不在白名单里的方法。"""


@dataclass(frozen=True)
class _Entry:
    owner: str
    name: str
    token: str
    methods: Mapping[str, Callable[..., Awaitable[Any]]]


MethodTable = Mapping[str, Callable[..., Awaitable[Any]]]


class ExecuteModuleRegistry:
    """``id -> (owner, 方法白名单)`` 的注册表；由 ``CoreToolRealm`` 提供为能力。"""

    def __init__(self) -> None:
        self._modules: dict[str, _Entry] = {}
        self._seq = 0

    # ------------------------------------------------------------------
    # 注册 / 注销
    # ------------------------------------------------------------------

    def register(self, owner: str, name: str, methods: MethodTable) -> str:
        """注册（或热替换）一个模块代理；返回本次注册的 token。

        - ``owner``：谁注册的（realm id / 能力包名），注销时按它整批摘除；
        - ``name``：内核里的名字（``agile`` / ``equeue`` …）；
        - ``methods``：方法白名单（名字 → async 可调用对象）。空表非法。
        """
        owner_text = str(owner or "").strip()
        if not owner_text:
            raise ExecuteModuleError("execute 模块注册需要非空 owner")
        module_name = str(name or "").strip()
        if not _IDENT.match(module_name):
            raise ExecuteModuleError(f"execute 模块名必须是标识符: {name!r}")
        if module_name in RESERVED_NAMES:
            raise ExecuteModuleError(
                f"execute 模块名 {module_name!r} 是内置代理名，不能覆盖"
                f"（保留: {sorted(RESERVED_NAMES)}）"
            )
        table: dict[str, Callable[..., Awaitable[Any]]] = {}
        for method, fn in dict(methods or {}).items():
            method_name = str(method or "").strip()
            if not _IDENT.match(method_name):
                raise ExecuteModuleError(
                    f"模块 {module_name!r} 的方法名必须是标识符: {method!r}"
                )
            if not callable(fn):
                raise ExecuteModuleError(
                    f"模块 {module_name!r} 的方法 {method_name!r} 不是可调用对象"
                )
            table[method_name] = fn
        if not table:
            raise ExecuteModuleError(f"模块 {module_name!r} 没有提供任何方法（白名单不能为空）")

        existing = self._modules.get(module_name)
        if existing is not None and existing.owner != owner_text:
            raise ExecuteModuleError(
                f"execute 模块名 {module_name!r} 已被 {existing.owner!r} 占用"
                f"（注册方: {owner_text!r}）"
            )
        self._seq += 1
        token = f"{owner_text}:{module_name}:{self._seq}"
        self._modules[module_name] = _Entry(
            owner=owner_text, name=module_name, token=token, methods=table
        )
        return token

    def unregister(self, owner: str, name: str | None = None) -> list[str]:
        """摘掉某个 owner 的模块（给了 ``name`` 只摘一个）；返回被摘掉的名字。"""
        owner_text = str(owner or "").strip()
        removed: list[str] = []
        for module_name, entry in list(self._modules.items()):
            if entry.owner != owner_text:
                continue
            if name is not None and module_name != str(name).strip():
                continue
            self._modules.pop(module_name, None)
            removed.append(module_name)
        return removed

    def clear(self) -> None:
        """清空全部注册（Agent 关闭 / 测试用）。"""
        self._modules.clear()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def names(self) -> list[str]:
        return sorted(self._modules)

    def has(self, name: str) -> bool:
        return str(name or "").strip() in self._modules

    def owner_of(self, name: str) -> str | None:
        entry = self._modules.get(str(name or "").strip())
        return entry.owner if entry is not None else None

    def methods(self, name: str) -> list[str]:
        entry = self._modules.get(str(name or "").strip())
        return sorted(entry.methods) if entry is not None else []

    def describe(self) -> dict[str, dict[str, Any]]:
        """``name -> {owner, methods}``（status / 诊断用）。"""
        return {
            module_name: {"owner": entry.owner, "methods": sorted(entry.methods)}
            for module_name, entry in sorted(self._modules.items())
        }

    def __len__(self) -> int:
        return len(self._modules)

    # ------------------------------------------------------------------
    # 调用
    # ------------------------------------------------------------------

    async def call(
        self,
        name: str,
        method: str,
        args: list[Any] | tuple[Any, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
    ) -> Any:
        """按白名单调用；模块不存在 / 方法不存在 / 参数非法都明确报错。"""
        module_name = str(name or "").strip()
        entry = self._modules.get(module_name)
        if entry is None:
            raise ModuleNotRegistered(
                f"execute 模块 {module_name!r} 未注册（能力包未装配或已停用）"
            )
        method_name = str(method or "").strip()
        fn = entry.methods.get(method_name)
        if fn is None:
            raise ModuleMethodNotFound(
                f"模块 {module_name!r} 没有方法 {method_name!r}"
                f"（白名单: {sorted(entry.methods)}）"
            )
        positionals = list(args or ())
        keywords = dict(kwargs or {})
        result = fn(*positionals, **keywords)
        if inspect.isawaitable(result):
            result = await result
        return result


__all__ = [
    "ExecuteModuleError",
    "ExecuteModuleRegistry",
    "ModuleMethodNotFound",
    "ModuleNotRegistered",
    "MethodTable",
    "RESERVED_NAMES",
]
