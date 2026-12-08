# Realm prompt_fragment 修订稿 v2（已落地）

> 状态：**已按本稿落地（2026-12-08）**。
> 本版按反馈重写：删掉通用原则、逐工具介绍、实现细节；只保留工作流。`mcp` 与 `deepseekSearch` 返回空串。

## 1. 取舍

| realm | 新 fragment | 理由 |
|---|---|---|
| `core` | 1 句 | 只保留“专用工具 vs execute / job”的选择规则；工具用法在 docstring |
| `todo` | 5 条 | 建单时机、读写顺序、文档格式、状态迁移是跨工具工作流 |
| `skills` | 1 句 | 技能清单已给入口；只补“先读 SKILL.md 再执行” |
| `memory` | 3 条 | 写入前检索、长期事实边界、图谱查询顺序 |
| `trigger` | 5 条 | 何时用触发器、类型生命周期、优先级选择、py-eval 边界 |
| `agile` | 3 条 | 何时用、reload 时机、非沙箱与 onPush 限制 |
| `nimble` | 4 条 | 创建场景、唤醒后读 console、唤醒语义、进程生命周期 |
| `avatar` | 4 条 | 立即控制 vs 语音 token、覆盖关系、能力查询、交互分级 |
| `subagents` | 8 条 | 建/启动/等待/查看/修改/隔离/并行/失败，都是 VFS 工作流 |
| `mcp` | **空** | 工具由外部 server 提供，描述随工具走；prompt 列 server/tool 只是重复工具介绍 |
| `deepseekSearch` | **空** | `Search` / `Fetch` docstring 已覆盖用法；没有跨工具工作流 |

---

## 2. 保留的 fragment

### `core`

```text
文件读写与搜索用 `read` / `write` / `edit` / `search` / `find`，不要用 `execute` 或 Shell 绕开；需要后台继续跑的命令用 `job`。
```

按实际工具子集裁剪：没有 `execute` / `job` 时不出现对应句子。

### `todo`

```text
待办（`todo://todo.md`）：
- 3 步以上、用户列了多项、或收到新任务集时，先 `read` 再建/追加；每项单独一行。
- 与当前工作同一批调用里读写，不要为刷新清单单独开一轮。
- 条目格式沿用文件里的现有写法；新条目省略 `tN`，已有条目保留原 `tN`。格式错、未知 id、重复 id 会整份拒绝。
- 开始做置 `processing`，卡外部条件置 `blocked`，完成立即置 `finished`；同时最多一条 `processing`，已完成不要重开。
- 有 pending/processing 时，`<context source="realm:todo">` 会提醒；那是提醒，不是新任务。
```

### `skills`

```text
技能清单是入口：用到某项技能时先 `read` 它的 `SKILL.md`，按其中流程执行，不要凭名字猜。
```

### `memory`

```text
记忆（`memories://`）：
- 写入前先 `memory_search` 同主题，避免重复；同一事实改已有条目，不要新建近似路径。
- 只存长期事实；本轮临时上下文、工具输出、可从文件重读的内容不要写入。
- 查实体关系时先用 `memory_graph` 搜索实体，再查邻居或详情。
```

### `trigger`

```text
触发器：
- 未来/周期/条件唤醒用触发器；一次性命令用 `execute`，后台命令用 `job`。
- 先 `trigger_list` 再 `trigger_add`；同 id 覆盖。`datetime`/`event` 触发后自动删除，`interval`/`py-eval` 持续到删除或 `lifespan` 到期。
- 优先级按影响选：`immediate` 打断当前回合，`major` 本轮后开新回合，`batched` 合批，`environment` 只做上下文。
- `py-eval` 是进程内任意 Python，不是沙箱；只放可信代码。
- 删除触发器不会撤回已投递的唤醒；停机期间错过的触发不补发。
```

### `agile`

```text
Agile：
- 长期运行、可 reload 的小功能用 Agile；一次性脚本用 `execute`，后台命令用 `job`。
- 先 `agileOperate(action="list")` 看现状；改源码后必须 reload。写模块前先读 `agent://docs/agile/AGILE.md`。
- 不是沙箱：只加载可信源码。每 Agent 最多一个 `onPush` 模块；`onPush`/`onEvent` 内不要 `push`/`event_fire`。
```

### `nimble`

```text
灵动窗口：
- 需要用户填写、确认、点击或看可视化时创建；把返回的链接原样给用户。
- 收到唤醒后先 `read nimble://<id>/console` 再回复，不要假设用户还没操作。
- `sendMessage(true)` 才唤醒；`false` 只记录。你主动关窗不唤醒，用户关闭或到期唤醒一次。
- 窗口只活在当前进程；进程退出后链接失效。
```

### `avatar`

```text
Avatar：
- 要立刻改变情绪/表情/动作/姿态时用工具；让动作跟着某句话出现时用 `<{MotionName}>` / `<{EXPRESSION:Name}>`。
- 这些控制会互相覆盖：后写覆盖前写，`hold_seconds` 到期后交还引擎。
- 调用前先 `listAvatarCapabilities()`；图片模型没有动作组和参数层，只能用 `setAvatarExpression`。
- 轻度交互（单击、停留）下一轮提示；重度（连戳、长按、抚摸）立即打断。拖动只是挪位置，不算互动。
```

### `subagents`

```text
子代理（`subagents://`）：
- 任务能独立完成、过程不需要逐句观察时才开；简单读写/搜索不要开。
- `write subagents://<name>/TASK.md` 建（任务必须自包含），再 `write input.md` 启动；启动是异步的。
- 用 `wait_for_subagent` / `wait_for_subagents` 等结果，或先做别的；终态会自动收到 context 提醒，不要轮询。
- 结论看 `finalResult.md`，过程看 `output.md`；不要用转录代替结论。
- 运行中写 `TASK.md` / `toolsets.md` / `input.md` 会被拒绝；先停或等结束。
- 子代理看不到你的 `agent://`、`/subagents`、`todo://`；共享工作区、`/memories`、`/skills`。要传内容就写进 TASK/input 或工作区。
- 多个子代理可并行；只给互不依赖的任务。
- 失败或被叫停时读 `output.md` / `finalResult.md` 确认已有结果。
```

---

## 3. 建议返回空串的 realm

### `mcp`

工具名、参数、描述都由外部 server 提供，`tools()` 已经把它们装进工具表。`prompt_fragment()` 再列一遍 server 和工具名，属于重复工具介绍，而且容易出现“清单名与实际暴露名不一致”的问题。建议直接返回空串；如果某个 MCP 工具描述太差，应在接入层或 server 端补描述，不写在 prompt 里。

### `deepseekSearch`

`Search` / `Fetch` 的 docstring 已经说明何时用、参数、返回内容。唯一像工作流的一句“摘要足够时不要 Fetch”更适合放进 `Fetch` 的 docstring，而不是 realm prompt。建议返回空串。

---

## 4. 从 v1 草案删掉的内容

- **通用原则**：先查再答、不要编造、失败如实说明、不要假装调用工具。这些已经由 `BASE_RULES` 和模型后训练覆盖，realm prompt 不再重复。
- **逐工具介绍**：工具参数、返回值、每个工具的适用场景。统一留在工具 docstring。
- **动态状态**：avatar 的能力计数、MCP 的 server/tool 清单、skills 的完整技能列表。这些不是稳定工作流。
- **内部实现**：缓存世代、懒加载投影、常驻子进程、轮询间隔、state 文件、VFS 节点布局。
- **重复的失败文案**：每个 realm 都写“不要假装成功”只会稀释规则。

---

## 5. 已同步的 docstring / 节点描述

这些内容不写进 prompt，已放到对应 docstring 或 VFS 节点描述里：

1. `core.execute`：已补“不要用 `execute` 替代 `read` / `write` / `edit` / `search` / `find`”。
2. `deepseekSearch.Fetch`：已补“`Search` 摘要足够回答时不要抓取”。
3. `subagents` 的 `TASK.md` / `input.md` / `toolsets.md` 节点描述：已补“必须自包含”“运行中不可写”。
4. `todo://todo.md` 的节点描述：已补条目格式 `- [状态] [tN] 文本`。

---

## 6. 落地时的选择

1. `mcp`、`deepseekSearch` 返回空串。
2. `core` 保留一句工具选择规则；工具细节留在 docstring。
3. `skills` 保留一句“先读 SKILL.md 再执行”；技能清单负责给入口。
4. `subagents` 保留 8 条；建/启动/等待/运行中不可写是核心工作流。
5. “摘要足够不 Fetch”“不要用 execute 绕开文件工具”放进 docstring，不写进 realm prompt。
