# Realm 实例作用域（`instance_scope`）

> 2026-11-08 初版；2026-11-18 改为「每个 Agent 一棵私有 VFS」。
> 解决的问题：子代理继承父 Agent 的 realm 装配之后，**同一份状态 / 同一条外部连接**
> 被两套实例同时拥有。

## 1. 模型

- `instance_scope` 管**实例数量**：`"agent"` = 每个 Agent（含子代理）一份；
  `"tree"` = 整棵 Agent 树一份。
- VFS 管**命名空间**：每个 Agent 自己的 `VirtualFileSystem`，`agent://` 就是它自己的根。
- tree 实例的 `mounts()` 会下发到**每棵** Agent 的 VFS：同一份数据、各自的挂载边；
  agent 实例的挂载只落在自己的树里。

| 资源 | 树内唯一？ | 说明 |
|---|---|---|
| `self.state`（JSON） | 否 | 每 Agent 一个 inbox |
| `VirtualFileSystem` | 否 | 每 Agent 一棵；显式传 `vfs=` 才共享 |
| 挂载边（prefix → VFS） | 否 | tree 实例一份数据、多条边；谁挂谁卸 |
| 外部连接与库（sqlite、MCP 子进程） | **是** | 只能 tree 级 |

## 2. 契约

```python
class BaseRealm:
    instance_scope: str = "agent"   # "agent" | "tree"
```

| 取值 | 含义 | 谁在用 |
|---|---|---|
| `"agent"`（默认） | 每个 Agent 一份实例；状态在**它自己的** `inbox/realm_state/<id>.json`；挂载只进自己的 VFS | `core`、`todo` |
| `"tree"` | 整棵树**一份实例**：一个状态文件、一条连接；挂载下发到每棵树 | `memory`、`skills`、`mcp`、`subagents` |

非法取值 ⇒ `RealmError`，该 realm 标 `failed`（原因进 `status().realms[*].error`）。

## 3. 五条强制规则

**A. tree 实例由子 Agent 借用，不重建。**
`RealmManager.assemble()` 遇到「树根已装配且 `instance_scope="tree"`」的同名 realm ⇒
直接放**同一个 `RealmRecord`**（同一实例、同一状态），不调工厂、不 start。

| 能力 | 所有者（树根） | 借用者（子 Agent） |
|---|---|---|
| `tools()` | 提供（共享对象） | **继承** |
| `mounts()` | 安装一次 | **逐棵安装自己的边**（`_mount_borrowed`） |
| `state` | 唯一写入方 | 不碰 |
| `prompt_fragment()` / `middleware()` | 生效 | 不重复生效 |
| `context_items()` 节奏 | 每条 run 递减一次 | 不递减 |
| `start/stop/restart/set_enabled/refresh` | 唯一开关方 | 抛 `RealmError` |

**B. tree 挂载必须是稳定实例。**
`mounts()` 在一个实例生命期内必须返回**同一个** VFS 对象；内容变化原地重建
（`SkillsRealm` 清空 `fs.root.children` 再 populate）。换对象会让已下发的树停在旧内容。

**C. tree 实例的 `ctx` 只有树级端口。**
`ctx` 绑的是根 Agent，所以 `ctx.vfs` / `ctx.host`（emit / push / interrupt / turn）/
`ctx.inject*` 一律抛 `RealmError`。要按调用者做事用 `current_caller()`
（`RealmCaller` 由 `TurnWorker` 每回合、`RealmManager.send()` 每条消息绑定）。

**D. 有子 Agent 借用时，tree 实例不能停 / 重启 / 开关。**
否则子树的挂载指向旧实例，工具却已换新。子 Agent `close()` 时拆掉自己的边，之后可动。
`stop_all()`（Agent 关闭）绕过该检查：关就关干净。

**E. 挂载冲突按 VFS 判。**
agent 级也可以返回挂载点 —— 每个 Agent 一棵 VFS，同 prefix 天然互不覆盖。
同一棵树内前缀冲突仍在 `mount_vfs` 报错，该 realm 标 `failed`。

## 4. 子代理装配

`SubagentRealm._ensure_agent()` 给子 Agent 的 `realms` = 父的 `realms` **减去 `subagents` 自己**：

- `tree` 级（memory / skills / mcp）：借用树根的同一实例；挂载逐棵下发；
- `agent` 级（core / todo）：在子代理自己的 inbox 下新建一份，天然隔离；
  `core` 读子代理自己的 `toolsets`，所以建子代理后写 `subagents://<name>/toolsets.md` 依旧生效；
- `subagents` 永不继承：否则子代理能再造兄弟，递归失控；`/subagents` 只出现在父的 VFS。

子代理**看不到**父的 `agent://` 节点与 `/subagents`；真实文件系统共享
（父子 `workspace_root` 相同），`/artifacts` 各自挂一份同一 `OutputStore` 投影。

## 5. 状态落在哪

```
<root inbox>/
├── realm_state/todo.json          # 父的 todo（agent 级）
├── realm_state/subagents.json     # 子代理名册（树级 realm，状态落在根 Agent 的 inbox）
├── memory/memory.sqlite           # 树级：子代理共用这一份
├── subagents/<name>/TASK.md       # 子代理的任务说明 / output.md / finalResult.md
└── subagents/<name>/realm_state/todo.json   # 子代理自己的 todo（agent 级）
```

`state_scope="conversation"` 仍按 `thread_id` 分桶，与 `instance_scope` 正交：
tree 级 + conversation 级 = 用**根 Agent 的**会话桶。

## 6. 什么时候该选哪个

- 持有全树唯一的资源（全局库、外部连接、单例服务）⇒ `"tree"`；
- 数据该按 Agent 隔离（每代理一份待办 / 每代理一份配置）⇒ `"agent"`；
- 与挂载无关：两边都能挂，区别只是「一份数据」还是「每 Agent 一份」。

## 7. 证据

`packages/liorium-agent/tests/test_realm_scope.py`：

- `agent` 级挂载只落在本 Agent 的 VFS；`status().mounts` 按 manager 记账；
- 非法 `instance_scope` ⇒ 启动即 `failed`；
- 子 Agent 借用树级实例：同一实例、只 start 一次、工具可见、`status().shared`、
  不重复 prompt 段、不消费周期上下文；
- 树级挂载在父子两棵树都可见；关闭子 Agent 只拆自己的边，不停止实例；
- 子 Agent 不能 `stop` / `restart` / `set_enabled` 借用来的 realm；有子 Agent 借用时根也不能；
- tree 实例的 `ctx` 拒绝 vfs / host / inject*；
- 回合与宿主消息都绑定 `current_caller()`；
- `agent` 级状态文件父子各一份；子 Agent 的 `core` 只挂自己的 `toolsets` 子集；
- 真实子代理链路：继承 `tree-x / core / todo`，`subagents` 被排除，`tree_root` 指向根。

子代理名册 / 正文跨进程恢复另见 [`subagent-state.md`](subagent-state.md)。
