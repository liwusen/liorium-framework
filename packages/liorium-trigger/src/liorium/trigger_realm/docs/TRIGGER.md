# 触发器

触发器让 Agent 在**没有用户消息**时被唤醒：到某个时间点、每隔一段时间、某个表达式为真、
或宿主送来一个一次性事件。到点后它只做一件事——通过 `ctx.push()` 往 Agent 的入站队列投递
一条 `<Trigger>` 文本，然后由 Agent 的 bucket 语义决定“什么时候开回合”。

- 包：`liorium-trigger`；模块：`liorium.trigger_realm`
- Realm id：`trigger`
- 状态文件：`<inbox_dir>/realm_state/trigger.json`
- 只读文档：`agent://docs/trigger/TRIGGER.md`（本文件）
- 工具：`trigger_list` / `trigger_add` / `trigger_remove`

---

## 1. 启用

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
```

`RealmSpec.config` 可覆盖两个运行参数：

| 键 | 默认 | 含义 |
|---|---|---|
| `poll_interval` | `0.5` | `py-eval` 的最小求值间隔（秒），也是后台轮询的等待上限。必须 `> 0`。 |
| `auto_poll` | `true` | `false` 时不启动后台轮询任务，宿主自己调用 `realm.poll_once()`。 |

```python
realms=[RealmSpec(id="trigger", config={"poll_interval": 1.0})]
```

> `auto_poll=false` 适合由外部调度器驱动（例如宿主已有自己的 tick 循环），也方便测试时
> 注入固定时钟：`await realm.poll_once(now=1_700_000_000.0)`。

---

## 2. 四档优先级

`priority` 只有四个合法值，字符串值与 `liorium.agent.runtime.inbox.Bucket` 完全一致；
`TriggerRealm` 只是把它原样交给 `ctx.push(bucket=...)`：

| 值 | 何时投递 | 是否开回合 | 典型用途 |
|---|---|---|---|
| `immediate` | 立刻投递；当前模型轮未外化时可被取消 | 是（抢占） | 告警、必须马上打断的事件 |
| `major` | 排队，等当前回合结束 | 是 | 常规提醒（默认） |
| `batched` | 参与合批窗口，窗口到期后整批投递 | 是（窗口到期后） | 低频感知事件，允许合并 |
| `environment` | 永不单独投递；回合开始时搭车，回合中按 `env_interval` 节流注入 | 否 | 背景状态、天气、在线人数等上下文 |

补充：

- 没有“优先级阶梯”。除 `immediate` 插队外，其余按 FIFO；
- `batched` 的窗口由 Agent 的 `BatchWindow` 决定（默认 `quiet_gap=2.5s`、`max_age=15s`）；
- `environment` 只产生上下文，不会因为触发器而单独唤醒模型；
- 删除触发器**不会**撤回已经进入 Agent 队列的唤醒；它只阻止后续触发。

---

## 3. 四种触发器

所有触发器共有的字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 稳定 id；同 id 添加即覆盖 |
| `type` | 是 | `datetime` / `interval` / `py-eval` / `event` |
| `priority` | 否 | 四档之一，默认 `major` |
| `recall_description` | 否 | 给模型看的一句话说明，会出现在投递的 JSON 里 |
| `lifespan` | 否 | 从 `created_at` 起算的存活秒数；到期直接删除，**不触发** |
| `created_at` | 否 | epoch 秒；默认添加时刻 |

### 3.1 `datetime`：到点一次

```json
{
  "id": "standup",
  "type": "datetime",
  "priority": "major",
  "target": "2026-11-21 09:30:00",
  "recall_description": "提醒我参加站会"
}
```

- `target` 接受 `YYYY-MM-DD HH:MM:SS` 或 ISO 8601（`2026-11-21T09:30:00+08:00`）；
- 无时区的 `target` 按**进程本地时区**解释；
- 触发一次后自动从状态里删除。

### 3.2 `interval`：固定间隔

```json
{
  "id": "heartbeat",
  "type": "interval",
  "interval_seconds": 300,
  "priority": "major",
  "recall_description": "每 5 分钟自检一次"
}
```

- `interval_seconds` 必须 `>= 1`；
- `last_triggered` 是内部字段，会随状态持久化；添加时可省略（默认当前时刻）；
- 每次触发后更新 `last_triggered` 并落盘；进程重启后从上次触发时间继续计时。

### 3.3 `py-eval`：表达式为真就触发

```json
{
  "id": "late-night",
  "type": "py-eval",
  "priority": "environment",
  "eval_code": "HOUR >= 23 or HOUR < 6",
  "recall_description": "深夜时段"
}
```

- 每轮轮询执行一次 `eval_code`；结果为真就投递一次；
- **可重复触发**：只要表达式持续为真，每个 `poll_interval` 都会投递一次。需要“只提醒一次”
  请配合 `lifespan`，或触发后在工具里删除它；
- 表达式抛异常只记日志，不会删除触发器，也不会拖垮轮询；
- 可用常量（每轮按 `now` 重算）：

| 常量 | 含义 |
|---|---|
| `HOUR` / `MINUTE` / `SECOND` | 本地时间 |
| `WEEKDAY` | `0`=周一 … `6`=周日 |
| `MONTH` / `DAY` | 本地日期 |
| `EPOCH` | 当前 epoch 秒 |
| `USER_IDLE_SEC` | 距最近一次 `origin="user"` 回合开始的秒数（从未交互时为 `1e9`） |
| `FREETIME_MIN` | `USER_IDLE_SEC / 60` |

> **安全**：`py-eval` 用 `eval(code, {"__builtins__": builtins}, constants)` 在 Agent 进程内
> 执行任意 Python 表达式。它和 faust 触发器系统保持同一能力面，只应存放可信代码。
> 不要让模型或外部用户直接写入 `eval_code`。

### 3.4 `event`：一次性事件

```json
{
  "id": "build-finished",
  "type": "event",
  "event_name": "ci.build_finished",
  "priority": "major",
  "payload": {"repo": "liorium", "status": "success"}
}
```

- 下一次轮询就触发一次，随后删除；
- 宿主用它模拟“外部事件到达”：先 `trigger_add`，再等 Agent 被唤醒；
- `payload` 会原样进入投递文本。

---

## 4. 工具

三个工具由 realm 自动注册（`@realm_tool`），模型可以直接调用。

### `trigger_list`

返回稳定 JSON：

```json
{
  "triggers": [
    {
      "id": "heartbeat",
      "type": "interval",
      "priority": "major",
      "interval_seconds": 300,
      "last_triggered": 1763700000.0,
      "created_at": 1763700000.0
    }
  ]
}
```

### `trigger_add`

参数是一个 JSON **字符串**：

```python
await trigger_add('{"id":"heartbeat","type":"interval","interval_seconds":300}')
# → "触发器添加成功：heartbeat（interval / major）"
```

同 id 覆盖旧触发器。非法 JSON / 未知类型 / 非法优先级返回 `添加触发器出错: …`，不中断回合。

### `trigger_remove`

```python
await trigger_remove("heartbeat")
# → "触发器移除成功，ID: heartbeat"
```

不存在时返回 `错误：没有 id 为 'heartbeat' 的触发器`。

---

## 5. 宿主消息（不经模型）

外部程序（GUI / webhook / cron）可以直接操作触发器并拿到结果：

```python
reply = await agent.send_to_realm(
    "trigger",
    "trigger.add",
    {
        "id": "build-finished",
        "type": "event",
        "event_name": "ci.build_finished",
        "priority": "major",
        "payload": {"status": "success"},
    },
)
# → "已添加触发器 build-finished（event / major）"

await agent.send_to_realm("trigger", "trigger.update", {"id": "heartbeat", "interval_seconds": 60})
await agent.send_to_realm("trigger", "trigger.remove", {"id": "heartbeat"})
await agent.send_to_realm("trigger", "trigger.list", {})
await agent.send_to_realm("trigger", "trigger.clear", {})
```

- 名字只看最后一段（`trigger.add` / `host.trigger.add` 都行）；
- `add` / `update` 的 `data` 可以直接是触发器对象，也可以包在 `trigger` 或 `trigger_json` 里；
- 业务错误返回 `错误：…` 文本（不抛）；未知消息名抛 `RealmError`；
- 每次改动广播 `trigger.changed` 事件帧。

---

## 6. 持久化与生命周期

- 每次添加 / 更新 / 删除 / 触发后写 `realm_state/trigger.json`（原子替换）；
- `on_start()` 从状态恢复全部触发器；损坏的状态会让 realm 启动失败（`failed`），不会静默清空；
- `on_stop()` 取消后台轮询任务；重启后按持久化的 `last_triggered` / `target` 继续；
- `lifespan` 在每轮轮询里检查：`created_at + lifespan <= now` 时删除，不触发；
- 每个 Agent（含子代理）各一份状态，因为 `state_scope="agent"`。

状态文件形如：

```json
{
  "triggers": [
    {
      "id": "heartbeat",
      "type": "interval",
      "priority": "major",
      "interval_seconds": 300,
      "last_triggered": 1763700000.0,
      "created_at": 1763700000.0
    }
  ]
}
```

---

## 7. VFS 文档

`agent://docs/trigger/TRIGGER.md` 是只读文档（等价路径 `/docs/trigger/TRIGGER.md`），
内容随包发布。Agent 可以：

```text
read("agent://docs/trigger/TRIGGER.md")
```

文档挂载点 `/docs/trigger` 整体只读；触发器本身通过工具或宿主消息修改，不通过写 VFS 修改。

---

## 8. 事件帧

realm 通过 `ctx.emit` 发两帧（宿主可订阅，不影响回合）：

| 事件 | 时机 | 数据 |
|---|---|---|
| `trigger.changed` | 添加 / 更新 / 删除 / 清空 | `action`、`id`、`count`、`ids` |
| `trigger.fired` | 成功 `ctx.push` 之后 | `id`、`type`、`priority`、`entry_id`（入站条目 id） |

投递文本格式与 faust 触发器系统一致：

```text
<Trigger>触发器唤醒了你，请根据触发器内容执行相应操作。{"id": "...", "type": "...", ...}
```

---

## 9. 从 faust 迁移

| faust | liorium |
|---|---|
| `priority="interrupt"` | `priority="immediate"` |
| `priority="normal"` | `priority="major"` |
| `priority="batched"` | `priority="batched"` |
| 无对应 | `priority="environment"`（只做上下文，不开回合） |
| `datetime` / `interval` / `py-eval` / `event` | 同名同语义 |
| `nimble-expire` | 不迁移（faust 专属集成）；用 `event` + 宿主消息表达 |
| 前端在线才允许触发 | 不迁移；liorium 没有全局“前端在线”信号 |
| append/fire 过滤器、CSV 留痕 | 不迁移；需要就在宿主侧包一层 |

触发器 JSON 的字段基本不变；把 `priority` 按上表替换即可。

---

## 10. 限制与坑

- **删除不撤回**：已经 `ctx.push` 的唤醒无法按 id 从 Agent 队列撤回；
- **`py-eval` 会重复触发**：表达式持续为真时每个 `poll_interval` 都会触发；
- **时区**：无时区的 `target` 按进程本地时区解释；跨时区部署请写带偏移的 ISO 8601；
- **进程内定时**：轮询只在进程运行时有效；进程退出期间不会补发错过的触发；
- **`auto_poll=false`** 时没有任何后台任务；宿主必须自己周期性调用 `poll_once()`；
- **没有前端在线闸门**：触发器是否投递只取决于 Agent 是否 `start()`，与前端连接无关；
- **不要放密钥**：触发器 payload / 状态文件都是明文 JSON。
