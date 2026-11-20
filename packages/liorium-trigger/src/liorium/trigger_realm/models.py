"""触发器数据模型与纯函数（不碰 Agent / VFS / langchain）。

四种类型沿用 faust 触发器系统的语义：

- ``datetime``：到点触发一次，随后删除；
- ``interval``：每隔 ``interval_seconds`` 秒触发，``last_triggered`` 持久化；
- ``py-eval``：每轮轮询执行 ``eval_code``，表达式为真就触发（可重复）；
- ``event``：每次轮询到就触发一次，随后删除（宿主用它模拟一次性事件）。

优先级只有四档，和 ``liorium.agent.runtime.inbox.Bucket`` 的字符串值完全一致：
``IMMEDIATE`` / ``MAJOR`` / ``BATCHED`` / ``ENVIRONMENT``。本包不 import agent，
所以自己定义同值的 ``str`` 枚举；``RealmContext.push(bucket=...)`` 直接收字符串。
"""

from __future__ import annotations

import datetime as dt
import json
import time
from collections.abc import Mapping
from enum import Enum
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator


class TriggerPriority(str, Enum):
    """触发器到点后的投递方式（四档，语义由 Agent 的 ``Bucket`` 决定）。

    - ``IMMEDIATE``：立刻抢占当前回合（未外化的模型轮可被取消）；
    - ``MAJOR``：排队，当前回合结束后开新回合（默认）；
    - ``BATCHED``：参与合批窗口，窗口到期后整批开一个回合；
    - ``ENVIRONMENT``：永不开回合，只在回合开始/安全点作为上下文搭车。
    """

    IMMEDIATE = "immediate"
    MAJOR = "major"
    BATCHED = "batched"
    ENVIRONMENT = "environment"


PRIORITIES: tuple[str, ...] = tuple(priority.value for priority in TriggerPriority)
"""四档全部合法值（顺序即文档介绍顺序）。"""

TRIGGER_TYPES: tuple[str, ...] = ("datetime", "interval", "py-eval", "event")
"""四种触发器类型。"""


class BaseTrigger(BaseModel):
    """所有触发器共有的字段。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, description="用户指定的稳定 id；同 id 添加即覆盖")
    type: Any
    priority: TriggerPriority = TriggerPriority.MAJOR
    recall_description: str | None = None
    """给模型看的一句话说明（最终也会出现在触发器 payload 里）。"""

    @field_validator("priority", mode="before")
    @classmethod
    def _normalize_priority(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    lifespan: int | None = Field(default=None, ge=0)
    """从 ``created_at`` 起算的存活秒数；到期直接删除，不触发。``None`` = 永久。"""

    created_at: float = Field(default_factory=time.time)

    @field_validator("id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("触发器 id 不能为空")
        return text


class DateTimeTrigger(BaseTrigger):
    """到点触发一次。``target`` 可写 ``YYYY-MM-DD HH:MM:SS`` 或 ISO 8601。"""

    type: Literal["datetime"]
    target: dt.datetime

    @field_validator("target", mode="before")
    @classmethod
    def _parse_target(cls, value: Any) -> Any:
        if isinstance(value, dt.datetime):
            return value
        if isinstance(value, str):
            text = value.strip()
            try:
                return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
            try:
                return dt.datetime.fromisoformat(text)
            except ValueError as exc:
                raise ValueError(
                    f"无法解析 target {value!r}（用 'YYYY-MM-DD HH:MM:SS' 或 ISO 8601）"
                ) from exc
        return value


class IntervalTrigger(BaseTrigger):
    """固定间隔重复触发。"""

    type: Literal["interval"]
    interval_seconds: int = Field(ge=1)
    last_triggered: float = Field(default_factory=time.time)


class PyEvalTrigger(BaseTrigger):
    """每轮轮询求值一次；为真就触发（可重复，直到被删除或 lifespan 到期）。"""

    type: Literal["py-eval"]
    eval_code: str = Field(min_length=1)


class EventTrigger(BaseTrigger):
    """一次性事件：下一次轮询触发一次，随后删除。"""

    type: Literal["event"]
    event_name: str = Field(min_length=1)
    payload: dict[str, Any] | None = None


Trigger = Annotated[
    Union[DateTimeTrigger, IntervalTrigger, PyEvalTrigger, EventTrigger],
    Field(discriminator="type"),
]
"""四种触发器的判别联合（Pydantic 用 ``type`` 选择）。"""

_TYPE_TO_CLASS: dict[str, type[BaseTrigger]] = {
    "datetime": DateTimeTrigger,
    "interval": IntervalTrigger,
    "py-eval": PyEvalTrigger,
    "event": EventTrigger,
}


def parse_trigger(raw: Mapping[str, Any] | BaseTrigger) -> BaseTrigger:
    """把 dict / 已是模型的对象解析成具体的触发器模型；非法输入抛 ``ValueError``。"""
    if isinstance(raw, BaseTrigger):
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(f"触发器必须是对象，得到 {type(raw).__name__}")
    payload = dict(raw)
    trigger_type = str(payload.get("type") or "").strip()
    trigger_cls = _TYPE_TO_CLASS.get(trigger_type)
    if trigger_cls is None:
        allowed = " / ".join(TRIGGER_TYPES)
        raise ValueError(f"未知触发器类型 {trigger_type!r}（允许 {allowed}）")
    payload["type"] = trigger_type
    return trigger_cls.model_validate(payload)


def trigger_to_dict(trigger: BaseTrigger) -> dict[str, Any]:
    """可 JSON 化 / 可持久化的稳定快照（``datetime`` 转 ISO 字符串）。"""
    return trigger.model_dump(mode="json")


def render_trigger_text(trigger: BaseTrigger | Mapping[str, Any]) -> str:
    """把一条触发器渲染成注入 Agent 的 ``<Trigger>`` 文本。

    格式与 faust 触发器系统保持一致（``<Trigger>触发器唤醒了你，请根据触发器内容执行
    相应操作。{payload}``），这样迁移过来的提示词 / 技能不必改写。
    """
    payload = trigger_to_dict(trigger) if isinstance(trigger, BaseTrigger) else dict(trigger)
    detail = json.dumps(payload, ensure_ascii=False, default=str)
    return f"<Trigger>触发器唤醒了你，请根据触发器内容执行相应操作。{detail}"


__all__ = [
    "PRIORITIES",
    "TRIGGER_TYPES",
    "BaseTrigger",
    "DateTimeTrigger",
    "EventTrigger",
    "IntervalTrigger",
    "PyEvalTrigger",
    "Trigger",
    "TriggerPriority",
    "parse_trigger",
    "render_trigger_text",
    "trigger_to_dict",
]
