# liorium-todo-realm

状态化待办能力包：一个可写 VFS 文档 `todo://todo.md` + 一次持久的清单 + **每 50 个回合**的上下文提醒。

```bash
uv add liorium-todo-realm
```

## 快速开始

```python
from liorium.agent import AgentSpec, RealmSpec, LioriumAgent
from liorium.todo_realm import TodoRealm

agent = LioriumAgent(
    spec=AgentSpec(
        id="demo",
        inbox_dir=...,
        model="...",
        realms=[RealmSpec(id="todo")],          # 节奏默认 50 回合
    ),
    realm_factories={"todo": TodoRealm},        # 类本身就是 (spec) -> Realm 工厂
    ...
)
```

节奏按 spec 覆盖（`params` 进 spec 指纹 ⇒ 改节奏会触发 `apply()`）：

```python
realms=[RealmSpec(id="todo", config={"context_every": 10, "context_first": False})]
```

## VFS 文档：`todo://todo.md`

没有专用工具 —— 核心的 `read` / `write` / `edit` 就是操作界面（每个 Agent 有自己的 VFS，
所以每个 Agent 也有自己的清单）：

```text
read("todo://todo.md")                                    # 看清单
write("todo://todo.md", 整份新内容)                        # 整份替换
edit("todo://todo.md", "- [pending] t1 写周报", "- [processing] t1 写周报")   # 改状态
edit("todo://todo.md", "- [pending] t1 写周报\n", "")      # 删掉这一条
```

规范格式（解析时忽略空行与 `#` 标题；其它行格式不对**整份拒绝**、状态不动）：

```text
# 待办

- [processing] t2 回邮件
- [pending] t1 写周报
- [blocked] t3 等审批
- [finished] t4 已完成
```

- 新条目可以不写 id（自动分配 `tN`）；已有条目必须保留 id，否则视为新条目；
- 文档里删掉的行 = 删除待办；id 删除后**不复用**；
- 写入成功返回一行计数（如 `未完成 3 条（pending 1 / processing 1 / blocked 1），已完成 1 条`）；
  格式错误抛 `ValueError`，由 `write` / `edit` 显示成「写入失败」文本，不中断回合。

## 宿主消息：不经模型直接改待办（2026-11-14）

外部主程序（GUI / webhook / cron）可以绕过模型直接把改动交给这个 realm，并拿到结果：

```python
reply = await agent.send_to_realm("todo", "todo.add", {"text": "写周报"})
# → "已添加 t1 [pending] 写周报"（与 VFS 读出来的状态一致）

await agent.send_to_realm("todo", "todo.update", {"id": "t1", "status": "finished"})
await agent.send_to_realm("todo", "todo.remove", {"id": "t1"})
await agent.send_to_realm("todo", "todo.list", {"include_finished": False})
```

- 名字只看最后一段（`todo.add` / `host.todo.add` 都行），支持
  `add` / `update` / `remove` / `list` 四个动作；不认识的抛 `RealmError`；
- 每次改动照常触发 `realm` 事件帧 `todo.changed`（`counts` + `ids`），宿主 UI 可以直接刷新；
- 业务错误仍按既有约定返回 `错误：…` 文本（不抛），与工具行为一致；
- 调用在宿主 task 里立即执行（不等回合结束），详见 [`docs/EXTENDING.md` §1.6](../../docs/EXTENDING.md)。

## 四个状态

| 状态 | 含义 | 会触发提醒 |
|---|---|---|
| `pending` | 还没开始 | 是 |
| `processing` | 在做 | 是 |
| `blocked` | 卡在外部条件上 | 否（但注入时会一起列出来） |
| `finished` | 完成 | 否 |

文档里的状态大小写都收（`PROCESSING` / `processing` 等价）；状态文件里统一小写。

## Prompt 片段的行为纪律

`prompt_fragment()` 除了文档格式，还要求模型：

- 3 步以上 / 用户明确列出的多项任务先建清单，每项单独一行，不合并、不遗漏；
- 不要为了更新待办单独开一轮，和当前操作放在同一批工具调用里；
- 同一时刻最多一条 `processing`，完成立即 `finished`，不重新打开已完成项；
- 丢失原文先 `read`，不凭记忆猜 `tN` 或重写整份清单。

## 每 50 回合注入一次：只在真的有活时

```python
class TodoRealm(BaseRealm):
    context_every = 50      # 每 50 个 run() 给一次机会（0 = 不参与）
    context_first = True    # 第 1 回合先提醒一次（针对上次启动遗留的待办）

    def context_items(self, turn):
        if not any(t.state in ("pending", "processing") for t in self._items):
            return None     # ← 返回空 = 不消费周期
        return ContextItem(source="realm:todo", text=render_context(self._items))
```

框架侧语义（`RealmManager.context_for_turn`：

- 每执行一个回合 `due -= 1`；`due` 归零那一回合才调用 `context_items()`；
- 返回空 ⇒ **不消费这个周期**：清单空着不浪费额度，一有 `pending`/`processing` 就立刻提醒；
- 返回非空 ⇒ 相位重置为 `50` 并落盘（`__context_due__` 键），所以**跨重启保留**；
- 注入落在消息列表末尾的一条独立 user 消息里（格式 `<context source="realm:todo" …>`），
  前面的历史前缀照常命中缓存 —— 这也是它不写进 `prompt_fragment()` 的原因。

一次到期回合里模型看到的历史：

```text
user:      今天要写周报
user:      <context source="realm:todo" at="18:20">待办提醒：2 条未完成
           - [processing] t1 写周报
           - [pending] t2 回邮件

           请按实际进度更新 `todo://todo.md` 里的状态：开始做 → processing；卡住 → blocked；做完立即 → finished；同一时刻最多一条 processing。不要为了刷新清单中断当前任务。</context>
assistant: …
```

## 状态文件

`<inbox>/realm_state/todo.json`（`state_scope="agent"`：待办跟着 Agent 走，`reset_dialog()`
不会清空）。

```json
{
  "items": [
    {"id": "t1", "text": "写周报", "state": "processing",
     "created_at": "2026-11-07T21:40:00", "updated_at": "2026-11-07T21:41:00"}
  ],
  "next_id": 2,
  "__context_due__": 47
}
```

- `items` / `next_id` 由本包维护；`next_id` 保证删除后的 id **不复用**；
- `__context_due__` 是框架保留键（双下划线前缀），realm 不要读写；
- 每次 VFS 写入立刻落盘（`save()` = `update_many` + `flush`）；
- 状态文件损坏（未知状态 / 缺字段）⇒ `on_start()` 抛错，该 realm 标 `failed`
  并在 `status().realms[*].error` 里可见，其它 realm 照常。

## 依赖

```text
liorium-core  ←  liorium-vfs  ←  liorium-realm-base  ←  liorium-todo-realm
```

不依赖 `liorium.agent`。它是"能力包不必背 Agent 运行时"的示范：
`tests/test_architecture.py` 把允许面钉死在 `{liorium.core, liorium.vfs, liorium.realm_base}`。

## 不做

- 没有优先级 / 截止时间 / 负责人（需要就扩 `Todo` 字段，或另写一个 realm —— 一个节奏一个 realm）；
- 框架不会替你改状态：状态迁移由模型通过 `write` / `edit` 完成，提醒只是提醒。
