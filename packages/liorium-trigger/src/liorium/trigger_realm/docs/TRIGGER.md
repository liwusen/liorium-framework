# 触发器

触发器在**没有用户消息**时唤醒你：到某个时间点、每隔一段时间、某个表达式为真，
或宿主送来一次性事件。到点后你收到一条 `<Trigger>…</Trigger>` 文本；是否开新回合
由 `priority` 决定。

只在确实需要“未来 / 周期 / 条件唤醒”时使用触发器。一次性命令用 `execute`，
后台命令用 `job`；不要用触发器轮询代替正常工具调用。

## 工具

### `trigger_list()`

列出当前 Agent 的全部触发器，返回稳定 JSON：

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

### `trigger_add(trigger_json: str)`

参数是一个 **JSON 字符串**，不是对象。同 `id` 再次添加会覆盖旧触发器。

通用字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 稳定 id；同 id 覆盖 |
| `type` | 是 | `datetime` / `interval` / `py-eval` / `event` |
| `priority` | 否 | `immediate` / `major` / `batched` / `environment`，默认 `major` |
| `recall_description` | 否 | 给模型看的一句话用途说明，会出现在唤醒 payload 里 |
| `lifespan` | 否 | 从创建时起算的存活秒数；到期删除，**不触发** |

成功返回：

```text
触发器添加成功：heartbeat（interval / major）
```

非法 JSON、未知类型、非法优先级返回 `添加触发器出错: …`，不会中断当前回合。

### `trigger_remove(trigger_id: str)`

按 id 删除触发器。删除**不会撤回**已经进入 Agent 队列的唤醒。

```text
触发器移除成功，ID: heartbeat
```

不存在时返回 `错误：没有 id 为 'heartbeat' 的触发器`。

## 优先级

| 值 | 行为 | 典型用途 |
|---|---|---|
| `immediate` | 立刻投递，可抢占当前回合 | 必须马上打断的告警 |
| `major` | 排队，当前回合结束后开新回合 | 常规提醒（默认） |
| `batched` | 参与合批窗口，窗口到期后整批投递 | 可合并的低频事件 |
| `environment` | 永不开回合，只在回合开始/安全点作为上下文 | 背景状态、天气、在线人数 |

除 `immediate` 外没有优先级阶梯；其余按 FIFO。`batched` 的实际延迟由 Agent
合批窗口决定，不要依赖精确时间。

## 四种触发器

### `datetime`：到点一次

```json
{
  "id": "standup",
  "type": "datetime",
  "priority": "major",
  "target": "2026-11-21 09:30:00",
  "recall_description": "提醒我参加站会"
}
```

- `target` 接受 `YYYY-MM-DD HH:MM:SS` 或 ISO 8601（如 `2026-11-21T09:30:00+08:00`）；
- 无时区按进程本地时区解释；跨时区部署请写带偏移的 ISO 8601；
- 触发一次后自动删除。

### `interval`：固定间隔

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
- `last_triggered` 会持久化，进程重启后从上次触发时间继续计时；
- 需要停止时显式 `trigger_remove`，不要依赖记忆。

### `py-eval`：表达式为真就触发

```json
{
  "id": "late-night",
  "type": "py-eval",
  "priority": "environment",
  "eval_code": "HOUR >= 23 or HOUR < 6",
  "recall_description": "深夜时段"
}
```

- 每轮轮询执行一次 `eval_code`；结果为真就投递；
- **可重复触发**：表达式持续为真时每个轮询周期都会投递；只提醒一次请配合 `lifespan`，
  或在触发后 `trigger_remove`；
- 表达式异常只记日志，不删除触发器；
- 可用常量：`HOUR` / `MINUTE` / `SECOND` / `WEEKDAY`（0=周一）/ `MONTH` / `DAY` /
  `EPOCH` / `USER_IDLE_SEC` / `FREETIME_MIN`；
- `py-eval` 在 Agent 进程内执行任意 Python 表达式，**不是沙箱**；只放可信代码，
  不要放密钥。

### `event`：一次性事件

```json
{
  "id": "build-finished",
  "type": "event",
  "event_name": "ci.build_finished",
  "priority": "major",
  "payload": {"repo": "liorium", "status": "success"}
}
```

下一次轮询触发一次，随后删除；`payload` 原样进入唤醒文本。

## 收到唤醒后

1. 读 `<Trigger>` 里的 `id` / `type` / `priority` / `recall_description` / `payload`，
   判断要做什么；不要仅凭 id 猜。
2. 需要持续存在的工作用工具继续；一次性任务完成后可以删除对应触发器。
3. datetime / event 会自动删除；interval / py-eval 会继续触发，直到删除或 `lifespan`
   到期。

## 限制与坑

- 删除触发器不撤回已投递的唤醒；
- `py-eval` 会重复触发，除非删除或设置 `lifespan`；
- 进程退出期间不会补发错过的触发；
- 定时器精度受轮询间隔限制，不要用于硬实时；
- 触发器 payload / 状态是明文 JSON，不要放密钥；
- 触发器是否投递只取决于 Agent 是否启动，与前端是否在线无关。
