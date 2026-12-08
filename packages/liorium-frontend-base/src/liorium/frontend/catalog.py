"""进程内前端观察目录：池/前端注册，Monitor 只读查询。

目录只保存**当前存活**的前端实例；实例停止即注销。快照会即时读取
``instance.state`` / ``error``，因此前端自己的后台任务失败不需要额外上报。
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from liorium.core import redact_secrets

from .http import get_registry

__all__ = [
    "FrontendObservation",
    "frontend_snapshot",
    "get_frontend",
    "list_frontends",
    "register_frontend",
    "unregister_frontend",
    "update_frontend",
]

_LOCK = threading.RLock()
_ENTRIES: dict[tuple[str, str], "FrontendObservation"] = {}


@dataclass
class FrontendObservation:
    """一个前端实例的最小注册信息（不持有 Agent）。"""

    conversation: str
    id: str
    instance: Any = None
    state: str = "new"
    error: str | None = None
    config: Mapping[str, Any] = field(default_factory=dict)
    source: str = ""


def _key(conversation: str, frontend_id: str) -> tuple[str, str]:
    return str(conversation), str(frontend_id)


def register_frontend(
    *,
    conversation: str,
    frontend_id: str,
    instance: Any = None,
    config: Mapping[str, Any] | None = None,
    state: str = "new",
    error: str | None = None,
    source: str = "",
) -> None:
    """登记或更新一个前端；同一 ``(conversation, id)`` 覆盖旧记录。"""
    conversation, frontend_id = _key(conversation, frontend_id)
    if not conversation or not frontend_id:
        return
    with _LOCK:
        current = _ENTRIES.get((conversation, frontend_id))
        if current is None:
            current = FrontendObservation(conversation=conversation, id=frontend_id)
            _ENTRIES[(conversation, frontend_id)] = current
        if instance is not None:
            current.instance = instance
        if config is not None:
            current.config = dict(config)
        if state:
            current.state = str(state)
        if error is not None:
            current.error = error
        if source:
            current.source = source


def update_frontend(
    conversation: str, frontend_id: str, *, state: str | None = None, error: str | None = None
) -> None:
    """只更新状态；实例对象仍由原登记持有。"""
    with _LOCK:
        current = _ENTRIES.get(_key(conversation, frontend_id))
        if current is None:
            return
        if state is not None:
            current.state = str(state)
        if error is not None:
            current.error = error


def unregister_frontend(conversation: str, frontend_id: str) -> None:
    with _LOCK:
        _ENTRIES.pop(_key(conversation, frontend_id), None)


def _factory_path(value: Any) -> str:
    module = str(getattr(value, "__module__", "") or "")
    qualname = str(getattr(value, "__qualname__", "") or getattr(value, "__name__", "") or "")
    return f"{module}.{qualname}".strip(".")


def _http_mounts(observation: FrontendObservation) -> list[dict[str, Any]]:
    instance = observation.instance
    owner = str(getattr(instance, "_mount_owner", "") or "")
    if not owner:
        owner = f"{observation.id}:{observation.conversation}"
    try:
        registry = get_registry()
        mounts = [
            {
                "prefix": mount.prefix,
                "url_path": registry.url_path(mount.prefix),
                "inflight": mount.inflight,
                "retired": bool(mount.retired),
            }
            for mount in registry.snapshot().values()
            if mount.owner == owner
        ]
    except Exception:  # noqa: BLE001 - 只读展示，registry 未绑定不应让列表失败
        return []
    return sorted(mounts, key=lambda item: str(item["prefix"]))


def _instance_detail(instance: Any) -> Any:
    describe = getattr(instance, "describe", None)
    if not callable(describe):
        return {}
    try:
        value = describe()
    except Exception as exc:  # noqa: BLE001 - 单实例详情失败不影响列表
        return {"describe_error": f"{type(exc).__name__}: {exc}"}
    return value if isinstance(value, Mapping) else {"value": value}


def frontend_snapshot(observation: FrontendObservation) -> dict[str, Any]:
    """把一个注册项变成可 JSON 的只读快照。"""
    instance = observation.instance
    state = str(getattr(instance, "state", observation.state) or observation.state)
    error = getattr(instance, "error", None) or observation.error
    spec = getattr(instance, "spec", None)
    config = getattr(spec, "config", None) or observation.config
    cls = type(instance) if instance is not None else None
    type_path = (
        f"{cls.__module__}.{cls.__qualname__}" if cls is not None else observation.source
    )
    return {
        "id": observation.id,
        "conversation": observation.conversation,
        "state": state,
        "error": error,
        "type": type_path,
        "source": observation.source or type_path,
        "requires": list(getattr(instance, "requires", ()) or ()),
        "config": redact_secrets(config),
        "details": redact_secrets(_instance_detail(instance)),
        "http": _http_mounts(observation),
    }


def list_frontends(conversation: str) -> list[dict[str, Any]]:
    key = str(conversation)
    with _LOCK:
        records = [
            FrontendObservation(**vars(item))
            for (item_conversation, _), item in _ENTRIES.items()
            if item_conversation == key
        ]
    records.sort(key=lambda item: item.id)
    return [frontend_snapshot(item) for item in records]


def get_frontend(conversation: str, frontend_id: str) -> dict[str, Any] | None:
    with _LOCK:
        current = _ENTRIES.get(_key(conversation, frontend_id))
        if current is None:
            return None
        record = FrontendObservation(**vars(current))
    return frontend_snapshot(record)
