"""``liorium.trigger_realm`` —— 触发器能力包（``trigger://``）。

- ``TriggerRealm``：后台轮询 ``datetime`` / ``interval`` / ``py-eval`` / ``event``
  触发器，到点后按四档优先级（``IMMEDIATE`` / ``MAJOR`` / ``BATCHED`` / ``ENVIRONMENT``）
  通过 ``ctx.push`` 投递唤醒；
- 三个模型工具：``trigger_list`` / ``trigger_add`` / ``trigger_remove``；
- 状态落在 ``<inbox>/realm_state/trigger.json``（``state_scope="agent"``），重启后恢复；
- ``trigger://docs/TRIGGER.md`` 是随包发布的只读使用说明。

最小用法：

```python
from liorium.agent import AgentSpec, RealmSpec, LioriumAgent
from liorium.trigger_realm import TriggerRealm

agent = LioriumAgent(
    spec=AgentSpec(..., realms=[RealmSpec(id="trigger")]),
    realm_factories={"trigger": TriggerRealm},
    ...
)
```
"""

from __future__ import annotations

__version__ = "0.3.1"

from .models import (
    PRIORITIES,
    TRIGGER_TYPES,
    BaseTrigger,
    DateTimeTrigger,
    EventTrigger,
    IntervalTrigger,
    PyEvalTrigger,
    Trigger,
    TriggerPriority,
    parse_trigger,
    render_trigger_text,
    trigger_to_dict,
)
from .realm import DOC_NAME, DOC_URI, MOUNT_PREFIX, TriggerRealm

__all__ = [
    "DOC_NAME",
    "DOC_URI",
    "MOUNT_PREFIX",
    "PRIORITIES",
    "TRIGGER_TYPES",
    "BaseTrigger",
    "DateTimeTrigger",
    "EventTrigger",
    "IntervalTrigger",
    "PyEvalTrigger",
    "Trigger",
    "TriggerPriority",
    "TriggerRealm",
    "__version__",
    "parse_trigger",
    "render_trigger_text",
    "trigger_to_dict",
]
