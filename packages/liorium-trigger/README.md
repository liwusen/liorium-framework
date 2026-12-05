# liorium-trigger

触发器能力包：`datetime` / `interval` / `py-eval` / `event` 四种触发器，到点后按
`IMMEDIATE` / `MAJOR` / `BATCHED` / `ENVIRONMENT` 四档优先级唤醒 Agent。

```bash
uv add liorium-trigger
```

## 快速开始

```python
from pathlib import Path

from liorium.agent import AgentSpec, LioriumAgent, RealmSpec
from liorium.trigger_realm import TriggerRealm

agent = LioriumAgent(
    spec=AgentSpec(
        id="demo",
        inbox_dir=Path("agents/demo"),
        model="deepseek::chat",
        realms=[RealmSpec(id="trigger")],
    ),
    realm_factories={"trigger": TriggerRealm},
    model_factory=make_chat_model,
)
await agent.start()

await agent.send_to_realm(
    "trigger",
    "trigger.add",
    {
        "id": "heartbeat",
        "type": "interval",
        "interval_seconds": 300,
        "priority": "major",
        "recall_description": "每 5 分钟自检一次",
    },
)
```

- 三个工具：`trigger_list` / `trigger_add` / `trigger_remove`
- 状态：`<inbox_dir>/realm_state/trigger.json`
- 只读文档：`agent://docs/trigger/TRIGGER.md`
- 四档优先级与 Agent 的 `Bucket` 字符串值一一对应

完整用法（字段、四档语义、py-eval 常量、宿主消息、从 faust 迁移）见随包发布的
[`docs/TRIGGER.md`](src/liorium/trigger_realm/docs/TRIGGER.md)，或运行时的
`read("agent://docs/trigger/TRIGGER.md")`。
