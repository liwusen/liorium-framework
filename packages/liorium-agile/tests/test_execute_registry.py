"""``execute`` 模块代理注册表：白名单 / owner / 热注册 / 停用失败。"""

from __future__ import annotations

import pytest

from liorium.core_tool.runner.modules import (
    ExecuteModuleError,
    ExecuteModuleRegistry,
    ModuleMethodNotFound,
    ModuleNotRegistered,
)


async def test_register_call_and_allowlist():
    registry = ExecuteModuleRegistry()

    async def hello(name: str) -> str:
        return f"hi {name}"

    token = registry.register("agile", "agile", {"hello": hello})
    assert token
    assert registry.names() == ["agile"]
    assert registry.methods("agile") == ["hello"]
    assert await registry.call("agile", "hello", ["world"]) == "hi world"

    with pytest.raises(ModuleMethodNotFound):
        await registry.call("agile", "secret")
    with pytest.raises(ModuleNotRegistered):
        await registry.call("other", "hello")


def test_reserved_and_invalid_names():
    registry = ExecuteModuleRegistry()
    with pytest.raises(ExecuteModuleError):
        registry.register("agile", "vfs", {"x": lambda: None})
    with pytest.raises(ExecuteModuleError):
        registry.register("agile", "bad-name", {"x": lambda: None})
    with pytest.raises(ExecuteModuleError):
        registry.register("agile", "agile", {})


def test_owner_conflict_and_hot_replace():
    registry = ExecuteModuleRegistry()

    async def one():
        return 1

    async def two():
        return 2

    registry.register("agile", "agile", {"one": one})
    with pytest.raises(ExecuteModuleError):
        registry.register("other", "agile", {"two": two})
    registry.register("agile", "agile", {"two": two})
    assert registry.methods("agile") == ["two"]


async def test_unregister_owner():
    registry = ExecuteModuleRegistry()

    async def hello():
        return "hi"

    registry.register("agile", "agile", {"hello": hello})
    registry.register("agile", "equeue", {"list": hello})
    assert registry.names() == ["agile", "equeue"]
    assert sorted(registry.unregister("agile")) == ["agile", "equeue"]
    with pytest.raises(ModuleNotRegistered):
        await registry.call("agile", "hello")
