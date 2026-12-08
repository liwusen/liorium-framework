# Agent Monitor（realm + frontend，2026-12-06）

> 参考：`../faust/backend/default_plugins/dev-debugger`（Configer 页内的工具列表 / invoke）、
> `../faust/frontend/configer`（Vue 3 + 侧栏 + 卡片 + CodeMirror 的视觉基线）。
> 本文件记录已确认的设计决策；实现与本文冲突时，两边同时改。

## 1. 目标与边界

目标：在 Gateway 上为**单个 Agent** 提供一个开发期只读监视 + 受控操作的本地 Web 控制台。

包含：

- 只读事件流：`start / delta / reasoning_delta / tool_start / tool_result / compact_* /
  done / round_aborted / interrupted / error / input / realm` 全 14 类帧，实时 WS 推送，
  有界回放，回合视图 + 原始帧视图。
- 工具调用：列出当前 Agent 的原始工具集与 schema，按 name + args 调用，后台 job 轮询结果；
  `execute` 可调用：`HarnessPort.invoke_tool(..., allow_execute=True)` 只给受信 realm 打开；桥回调仍拒绝递归。
- VFS 文件管理器：目录树、面包屑、文本/图片/二进制预览、文本编辑、新建文件/目录、
  删除（含递归）、glob 查找、下载。**不做重命名**（VFS 没有该原语）。
- Harness 信息：Overview、Realms、Tools、Usage、Mounts、CacheEpoch。
- 输入队列：四个 bucket 的深度、待处理条目、合批窗口与 deadline。
- System Prompt：完整 prompt + 按 prompt 文件 / realm 片段 / 内置段拆分的侧色带视图。
- Realm / Frontend 二级详情：Realm 的配置、工具、挂载、钩子；Frontend 的类型、配置、
  `describe()` 运行时详情与 HTTP 挂载。

不包含：

- 多 Agent / Gateway 全森林切换（本版只盯一个 Agent；每个会话一个 Monitor 实例）。
- 独立 `liorium-monitor` CLI（只在 Gateway 内运行）。
- 聊天输入 / 向 Agent 投递消息（事件流只读；写操作仅 VFS 与工具调用）。
- 会话历史（只读 current system prompt；不做历史消息浏览）。
- VFS 重命名、二进制上传、跨 Agent 搜索、持久化历史、RBAC / 多用户。
- 修改核心 `RealmManager.send_lock` 语义。

## 2. 已确认决策

| # | 决策 | 结果 |
|---|---|---|
| 1 | 监视范围 | 单 Agent |
| 2 | 运行形态 | Gateway 下运行；`MonitorRealm` 提供接口，`MonitorFrontend` 注册 HTTP 并托管网页 |
| 3 | 事件通路 | Frontend 直订 `handle.events()`，本地有界环形缓冲；WS 补发 + 实时 |
| 4 | VFS 操作 | Agent 能做的全部操作（读/写/编辑/新建目录/删除/递归删除/find）；不重命名 |
| 5 | 鉴权 | 强制 token；cookie / Bearer / query；Origin 默认同源 |
| 6 | Harness 范围 | 完整面板，不新增核心库端口 |
| 7 | 页面布局 | 左侧栏多面板，Configer 风格 |
| 8 | 消息渲染 | `liorium-msg-render` 的 `MessageEntry` + `entryKey/entryHash/patchEntryNode` |
| 9 | 命名 | 包 `liorium-monitor`，模块 `liorium.monitor`，realm/frontend id 都是 `monitor` |
| 10 | 接口形状 | 单一 `POST /api/rpc`，action 命名空间；WS 只推事件 |
| 11 | 写冲突 | 后写覆盖（last-write-wins） |
| 12 | 工具执行 | 后台 job：`tools.invoke` 只调度，`ctx.spawn` 执行，`tools.job` 查询 |
| 13 | 核心锁 | 不改 `send_lock`；realm handler 保持廉价 |
| 14 | 编辑器 | CodeMirror 6 |

## 3. 包与依赖

```mermaid
graph TD
  core["liorium-core"]
  vfs["liorium-vfs"]
  realmbase["liorium-realm-base"]
  frontend["liorium-frontend-base"]
  agent["liorium-agent"]
  monitor["liorium-monitor<br/>Realm + Frontend + web/"]
  web["npm liorium-monitor-web<br/>Vue 3 + Vite"]
  msg["npm liorium-msg-render"]
  cm["CodeMirror 6"]

  core --> vfs
  core --> realmbase
  core --> frontend
  agent --> realmbase
  agent --> frontend
  monitor --> core
  monitor --> vfs
  monitor --> realmbase
  monitor --> frontend
  monitor --> agent
  web --> msg
  web --> cm
```

| 包 | 类型 | 入口 | 依赖 |
|---|---|---|---|
| `liorium-monitor` | Python | `liorium.monitor` | `liorium-core`、`liorium-vfs`、`liorium-realm-base`、`liorium-frontend-base`、`liorium-agent`、`fastapi`、`pydantic` |
| `liorium-monitor-web` | npm workspace | `packages/liorium-monitor/web` | `vue`、`liorium-msg-render`、`@codemirror/*` |

约束：

- `MonitorRealm` 不注册任何 Agent 工具、不返回 VFS 挂载、不写 `prompt_fragment()`；
  Monitor 不能改变 Agent 的能力面。
- `MonitorFrontend` 不 import `liorium.pool` / `liorium.gateway`；只依赖 frontend 契约。
- `instance_scope="agent"`：`ctx.vfs` 是该 Agent 自己的 VFS；不能用 `tree`。
- 前端不 import `liorium-avatar-interact`；事件 reducer 复制/适配
  `avatar-interact/web/src/entries.ts`（纯函数，无运行时依赖）。

## 4. 运行时架构

```mermaid
sequenceDiagram
  participant Pool
  participant Agent
  participant Realm as MonitorRealm
  participant FE as MonitorFrontend
  participant Browser
  participant VFS

  Pool->>Agent: start()
  Agent->>Realm: start(ctx)
  Pool->>FE: start(ConversationHandle)
  FE->>Agent: handle.status() 确认 monitor realm running
  FE->>FE: mount_router(prefix, router)
  FE->>Agent: handle.events() 订阅
  FE-->>FE: 环形缓冲 2000 帧
  Browser->>FE: GET /?token=...
  FE-->>Browser: index.html + cookie
  Browser->>FE: WS /ws
  FE-->>Browser: hello(seq, events)
  Agent-->>FE: 事件帧
  FE-->>Browser: event 帧
  Browser->>FE: POST /api/rpc {action:"vfs.list",params:{path:"/"}}
  FE->>Agent: send_to_realm("monitor","vfs.list",params)
  Agent->>Realm: on_message()
  Realm->>VFS: list(path)
  VFS-->>Realm: nodes
  Realm-->>Agent: JSON
  Agent-->>FE: result
  FE-->>Browser: {"ok":true,"result":...}
```

关键事实：

- `ConversationHandle.events()` 是 `agent.stream()` 直通，不回放、多订阅独立队列。
- `send_to_realm()` 对同一 realm 串行；`MonitorRealm.on_message()` 只做校验 / 即时 VFS 操作 /
  调度 job，不 `await` 长工具。
- `ctx.spawn` 的任务在 realm stop 时由 `RealmTaskScope.cancel_all()` 取消。
- Gateway 启动期已 `bind_loop`；`get_registry().mount_router()` 可用。

## 5. `MonitorRealm`

### 5.1 类形状

```python
class MonitorRealm(BaseRealm):
    id = "monitor"
    instance_scope = "agent"
    state_scope = "agent"
    Config = MonitorRealmConfig

    # 不实现 tools() / mounts() / prompt_fragment()
    # on_start: 初始化 job 表；on_stop: 清空 job 表（任务由 ctx.tasks 统一取消）
    async def on_message(self, message: RealmMessage) -> Any: ...
```

配置（`Config` 由 profile 校验；`BaseRealm.__init__` 把它放进 `self.config`）：

```python
class MonitorRealmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_jobs: int = 200                    # job 表保留条数（含已完成）
    max_concurrent_jobs: int = 8           # running 态上限
    job_result_max_chars: int = 2_000_000  # 超长结果截断并标记
    max_read_bytes: int = 8 * 1024 * 1024  # vfs.read 上限
    max_write_bytes: int = 8 * 1024 * 1024 # vfs.write 上限
```

### 5.2 action 表

所有 action 由 `liorium.monitor.protocol.ACTIONS` 统一声明；frontend 与 realm 共用同一份
allowlist。未知 action ⇒ `RealmError("unknown action: ...")`。

| action | params | result |
|---|---|---|
| `harness.info` | `{}` | `harness.info()` + `inbox_dir` / `conversation` |
| `harness.status` | `{}` | `harness.status()`（`AgentStatus` 的 JSON 形态） |
| `harness.usage` | `{}` | `await harness.usage()` |
| `harness.realms` | `{}` | `{realms: RealmStatus[]}` |
| `tools.list` | `{}` | `{tools: [{name, description, schema, invokable}]}` |
| `tools.invoke` | `{name: str, args: object}` | `{job_id: str}` |
| `tools.job` | `{id: str}` | `{job: Job}` |
| `tools.jobs` | `{limit?: int}` | `{jobs: Job[]}`（最近优先） |
| `vfs.mounts` | `{}` | `{mounts: [{prefix, readonly, description, owner_id}]}` |
| `vfs.list` | `{path?: str}` | `{path: str, nodes: Node[]}` |
| `vfs.stat` | `{path: str}` | `{node: Node}` |
| `vfs.read` | `{path: str}` | `ReadResult` |
| `vfs.write` | `{path: str, text: str}` | `{path: str, bytes: int, ack?: str}` |
| `vfs.mkdir` | `{path: str}` | `{path: str}` |
| `vfs.remove` | `{path: str, recursive?: bool}` | `{ok: bool, message: str}` |
| `vfs.find` | `{pattern: str, root?: str}` | `{paths: string[]}` |

`Node`：

```json
{
  "name": "todo.md",
  "path": "/todo/todo.md",
  "is_directory": false,
  "is_symbolic": false,
  "is_lazy": false,
  "is_mount_point": false,
  "writable": true,
  "removable": true,
  "readonly": false,
  "description": "",
  "meta": {},
  "content_kind": "text",
  "size": 123
}
```

`content_kind` / `size` 只在 `node.content` 是具体内容时给出；provider / lazy 节点不为了
列表去触发 IO，二者为 `null`。

`ReadResult`：

```json
{"kind":"text","text":"...","size":123,"truncated":false}
{"kind":"image","mime":"image/png","base64":"...","size":123}
{"kind":"binary","mime":"application/octet-stream","base64":"...","size":123}
{"kind":"image","mime":"image/png","size":123,"too_large":true}
```

- `vfs.read` 上限来自 **realm 配置** `max_read_bytes`（默认 8 MiB）。
- 文本超限返回截断文本 + `truncated: true`，页面禁用编辑。
- 图片/二进制超限只返回元数据 + `too_large: true`，不返回 base64。

`Job`：

```json
{
  "id": "a1b2c3d4",
  "name": "read",
  "args": {"path": "AGENT.md"},
  "state": "running",
  "started_at": 1765000000000,
  "finished_at": null,
  "result": null,
  "error": null
}
```

- `state`：`running` / `done` / `error` / `cancelled`。
- `tools.invoke` 校验：name 非空、args 为对象、工具存在、不是 `execute`、
  `running < max_concurrent_jobs`；否则直接 RPC 错误。
- 执行：`ctx.spawn(self._run_job(job))`；`_run_job` 调 `ctx.harness.invoke_tool()`，
  结果经 `jsonable` 后写入 job；异常写 `error`（`类型: 消息`），不抛出到事件循环。
- 结果超过 `job_result_max_chars` 时截断并写 `result_truncated: true` / `result_size`。
- job 表超过 `max_jobs` 时淘汰最旧的已完成 job；running 不淘汰。
- `tools.jobs` 默认返回最近 50 条。

### 5.3 VFS 路径归一化

与 `ConversationHandle._vfs_path` 一致：

```python
def _vfs_path(raw: str) -> str:
    parsed = parse(raw)
    if not parsed.is_vfs:
        return normalize_vfs_path(parsed.path)
    if parsed.scheme == "agent":
        return normalize_vfs_path(parsed.path)
    return parsed.vfs_path()
```

- `todo://todo.md` → `/todo/todo.md`。
- `agent://AGENT.md` → `/AGENT.md`。
- 裸路径 / `/x` → 归一化绝对路径；`..` 越界由 `normalize_vfs_path` 报错。
- `vfs.list` 的子节点路径用 `posixpath.join(parent, name)`；根为 `/` 时得到 `/name`。

### 5.4 VFS 行为

| action | 实现 | 权限/错误 |
|---|---|---|
| `vfs.list` | `await ctx.vfs.list(path)` | 非目录 / 不存在 ⇒ VfsError |
| `vfs.stat` | `await ctx.vfs.stat(path)` | 不存在 ⇒ VfsError |
| `vfs.read` | `await ctx.vfs.read(path)`，按 `Text/Image/Binary` 序列化 | 目录 ⇒ VfsError |
| `vfs.write` | `await ctx.vfs.write(path, Text(text))` | 只读 / 无 handler ⇒ VFS 自己拒绝 |
| `vfs.mkdir` | `await ctx.vfs.mkdir(path)` | 只读 / 冲突 ⇒ VFS 自己拒绝 |
| `vfs.remove` | `await ctx.vfs.remove(path, recursive)` | 根 / 挂载根 / 只读 / 不可删 ⇒ VFS 自己拒绝 |
| `vfs.find` | `await ctx.vfs.find(pattern, root)` | 空 pattern ⇒ 参数错误 |

- `vfs.write` 不做 hash 守卫；同一文件的并发编辑按最后写入覆盖（已确认）。
- 不暴露 `rename`。
- 不暴露 `vfs.edit(old,new)`；编辑器保存走全量 `write`。
- 删除确认只在 UI 层；服务端不额外弹窗。

## 6. `MonitorFrontend`

### 6.1 配置

```python
class MonitorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    http_prefix: str = "/monitor/${conversation}"
    public_url: str = ""
    token: str = ""
    realm_id: str = "monitor"
    allowed_origins: list[str] = []
    event_buffer: int = 2000          # 帧数上限
    event_buffer_bytes: int = 64 * 1024 * 1024  # 总字节上限
    client_queue: int = 256           # 每客户端队列
    max_body_bytes: int = 16 * 1024 * 1024      # /api/rpc 请求体上限
    rpc_timeout: float = 30.0
    job_poll_ms: int = 500
```

- `http_prefix` 必须 `/` 开头，替换 `${conversation}` 后 rstrip `/`；与 avatar 相同的
  pool 加载期唯一性校验。
- `token` 为空 ⇒ `secrets.token_urlsafe(24)`，启动时打日志（含页面 URL）。
- `public_url` 若配置则用于日志/页面链接；否则用 `LIORIUM_GATEWAY_PORT` 拼
  `http://127.0.0.1:<port>`，再拼 `get_registry().url_path(prefix)`。

### 6.2 生命周期

`on_start(handle)`：

1. 解析配置；`self.token = cfg.token or secrets.token_urlsafe(24)`。
2. `status = handle.status()`；确认 `realm_id` 存在且 `state == "running"`，否则
   `raise RuntimeError("monitor realm 未运行: ...")`。frontend 会被池标成 `failed`。
3. `await get_registry().mount_router(cfg.http_prefix, build_router(self), owner=...)`。
4. `self.spawn(self._pump_events(handle))`。
5. 打日志：页面 URL（带 token）。

`on_stop()`：

1. 给所有 WS 客户端发 `{"type":"closed","reason":"monitor stopped"}`，close(1001)。
2. 清空 client 集合与队列。
3. `await get_registry().unmount_owner(owner)`；异常只记日志（停机尽力而为）。

### 6.3 事件泵与环形缓冲

- `_pump_events`：`async for event in handle.events(): self._append(event)`。
- `_append`：
  - `seq += 1`；`ts = now_ms()`；`event = event.to_dict()`。
  - 写入 `deque(maxlen=cfg.event_buffer)`；同时累计 JSON 字节数，超过
    `event_buffer_bytes` 时从左侧淘汰。
  - 广播 `{"type":"event","seq":n,"ts":ms,"event":{...}}`。
- 新 WS 连接先发 `hello`：

```json
{"type":"hello","seq":12,"conversation":"alice","agent_id":"alice",
 "job_poll_ms":500,
 "events":[{"seq":1,"ts":1765000000000,"event":{"type":"start","turn_id":"..."}}]}
```

- 每个客户端一个 `asyncio.Queue(maxsize=cfg.client_queue)`；满了丢最旧并记日志。
- 客户端只发 `{"type":"ping"}`；服务端回 `{"type":"pong","ts":ms}`。其他入站消息忽略。
- `seq` 只在当前 frontend 实例内单调；页面重连拿到的 `hello.seq` 与缓冲一致。

### 6.4 HTTP 路由（挂在 `http_prefix` 下）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/` | token | 返回 `web/index.html`，成功后写 cookie |
| GET | `/assets/{path:path}` | 无 | 静态资源；路径逃逸拒绝 |
| POST | `/api/rpc` | token + Origin | `{action, params}` → `{ok, result}` / `{ok, error}` |
| WS | `/ws` | token + Origin | 事件流 |
| GET | `/api/health` | token | `{ok:true, agent_id, realm_id}`（前端启动自检） |

- `GET /`：`FileResponse(index.html)`；`Set-Cookie: liorium_monitor_token=<token>;
  Path=<get_registry().url_path(prefix)>; HttpOnly; SameSite=Lax`；https 时加 `Secure`。
  cookie 必须按挂载前缀收窄，不能是 `/`：同一 Gateway 上多个会话的 Monitor token
  不同，`Path=/` 会互相覆盖。
- `POST /api/rpc`：
  - 校验 action 在 `ACTIONS` 中；`params` 必须是对象。
  - `await asyncio.wait_for(handle.send_to_realm(realm_id, action, params), timeout=rpc_timeout)`。
  - 成功 `{"ok": true, "result": result}`；失败 `{"ok": false, "error": {"type": 类名,
    "message": str}}`，HTTP 200（鉴权失败仍是 401/403）。
- 静态资源路径用 `_safe_relative` 的等价实现：拒绝 `..`、绝对路径、盘符、NUL、符号链接越界。
- 不在服务端做 CORS；默认同源。

### 6.5 鉴权与 Origin

与 `AvatarFrontend` 同款：

- token 候选：cookie `liorium_monitor_token`、`Authorization: Bearer <token>`、
  `?token=`；任一路 `secrets.compare_digest` 匹配即可。
- Origin：`allowed_origins` 非空 ⇒ 白名单（大小写不敏感、忽略尾斜杠）；
  为空 ⇒ `Origin` 的 `host:port` 必须等于请求 `Host`；没有 Origin 放行。
- 失败：HTTP 401（token）/ 403（Origin）；WS 先发 `{"type":"notice","text":"unauthorized"}`
  再 close(1008)。
- `POST /api/rpc` 先检查 `Content-Length` / 实际 body 长度 ≤ `max_body_bytes`，超出 413。

## 7. 前端（Vue 3）

### 7.1 工程

```
packages/liorium-monitor/web/
  index.html
  package.json
  vite.config.ts          # base: './'，outDir: 'dist'
  tsconfig.json
  vitest.config.ts
  src/
    main.ts
    App.vue
    runtime.ts            # base URL / token / api() / ws()
    rpc.ts                # POST /api/rpc
    styles/
      tokens.css          # 与 Faust configer 同源的 :root 变量
      base.css            # shell / sidebar / topbar / card / table / button
      monitor.css         # 时间线 / VFS / 工具 / JSON
    events/
      reducer.ts          # 事件 → MessageEntry[]（适配 avatar entries.ts）
      buffer.ts           # 环形缓冲、过滤、回合游标
    stores/               # 轻量 composables（不引入 Pinia）
      harness.ts
      events.ts
      vfs.ts
      tools.ts
    components/
      shell/AppShell.vue
      shell/SidebarNav.vue
      shell/TopBar.vue
      ui/EntryList.vue    # liorium-msg-render 增量渲染
      ui/JsonView.vue
      ui/CodeEditor.vue   # CodeMirror 6
      ui/ConfirmDialog.vue
      ui/StatusBadge.vue
      ui/EmptyState.vue
    panels/
      OverviewPanel.vue
      EventsPanel.vue
      ToolsPanel.vue
      VfsPanel.vue
      RealmsPanel.vue
      UsagePanel.vue
  tests/
    reducer.spec.ts
    runtime.spec.ts
    vfs-path.spec.ts
```

- 不引入 vue-router；`activePanel` 是 App 状态。
- 不引入 Pinia；`reactive()` / `ref()` 的 composable 足够。
- 构建产物 `web/dist` 由 CI 复制到
  `packages/liorium-monitor/src/liorium/monitor/web/`，随 wheel 分发。

### 7.2 视觉基线

- 复用 Faust `config-window.css` 的 token：`--bg #f6f9fd`、`--panel #f7fafe`、
  `--border #d9e2ed`、`--fg #17212f`、`--muted #5e6e85`、`--accent #d63a3e`、
  `--blue #3a63d8`、`--radius-*`、`--font-ui` / `--font-mono`。
- Shell：`grid-template-columns: 260px minmax(0, 1fr)`；左侧品牌 + 导航；顶栏放
  Agent id、连接状态、刷新、主题不变（浅色）。
- 卡片：白底、1px 边框、12–14px 圆角、`--shadow-soft`。
- 极端密度：事件/日志/JSON 用 `--font-mono`；工具 schema 与结果用 12px。
- 不复制 Configer 的模块卡片；只复用 token、shell、按钮/表格/输入控件样式。
- 中文界面（与 Faust 一致）。

### 7.3 Events 面板

顶部工具条：

- 视图切换：`回合` / `原始帧`（默认回合）。
- 类型过滤：14 类复选框 + 全选/清空；realm 名称过滤；文本搜索（payload JSON 包含）。
- 跟随开关（默认开）；暂停/继续（暂停时缓冲继续，视图不滚动）。
- 清空视图（只清页面，不清后端缓冲）。
- 连接状态：`connecting / live / closed`。

回合视图：

- 用 `liorium-msg-render` 的 `MessageEntry`：
  - `delta` → `type:'md'`，按到达顺序分段追加；被 reasoning/tool 隔开就新起一段。
  - `reasoning_delta` → `type:'reasoning'`，同样分段。
  - `tool_start` → `type:'tool'`，`meta.status='running'`；`tool_result` 按 `call_id`
    回填，缺失时按同名 running 回填。`output` 可能是 dict（Liorium 的
    `tool_value_to_text` 会原样返回 dict），必须 `JSON.stringify(output, null, 2)`，
    不能 `String(dict)`。
  - `compact_*` → `type:'compact'`。
  - `interrupted` / `error` → 终态：落定 pending、清空 `turnId`，追加 system/error 条目。
  - `round_aborted` → **非终态**（只切模型轮）：只追加一条 system notice，**不能清空
    `turnId`**，后续 delta / tool 仍属于本回合。`avatar entries.ts` 在这里把
    `round_aborted` 当终态处理，适配时必须修正。
  - `input` → system 文本条目（`input <id> <state>`）。
  - `realm` → system 文本条目（`realm <realm> · <name>`）；完整 `data` 在原始帧/详情里看。
  - `start` → 记录 `turnId`；`done` → 清除并落定 pending。
- `EntryList.vue` 复用 `renderEntriesHtml / renderEntryHtml / patchEntryNode /
  entryKey / entryHash`；保留 `<details>` 展开状态；`hydrateMermaid` 可选（默认不接
  mermaid，避免新增依赖）。
- 自动滚动：仅当距底部 ≤24px 时跟随；用户滚动即取消；程序化滚动有 120ms grace
  （与 `ResultBubble` 相同）。

原始帧视图：

- 每行：序号、时间、类型、关键字段（`turn_id` / `tool_name` / `realm` / `state`）。
- 点击展开 JSON；`content-visibility: auto` 控制长列表开销。
- 默认只渲染最近 500 帧，提供“显示全部”（上限 2000）。

详情抽屉：

- 选中帧的完整 JSON、复制按钮、按 `turn_id` 过滤。

### 7.4 VFS 面板

布局：左树（可折叠、懒加载 `vfs.list`）+ 右内容区（面包屑 + 工具栏 + 编辑器/预览）。

- 树节点图标：目录 / 文本 / 图片 / 二进制 / 挂载点 / provider（symbolic）/ 只读。
- 工具栏：刷新、新建文件、新建目录、删除、下载、在树中定位。
- 文本：CodeMirror 6（行号、Markdown/JSON 高亮、只读模式）；`Ctrl/Cmd+S` 保存；
  未保存时切走弹确认。
- 图片：`<img :src="data:...">`（base64）；显示 mime / size。
- 二进制：元数据 + 下载（base64 → Blob）。
- 新建文件：输入路径（相对当前目录）+ 空文本 → `vfs.write`。
- 新建目录：`vfs.mkdir`。
- 删除：确认框；目录显示“递归删除”复选框（默认不勾）；结果用 `ok/message` 展示。
- 查找：glob + root → `vfs.find`，结果列表点击定位。
- 只读/不可删：按 `Node` 标志禁用按钮，但服务端仍是权威。
- 大文本：`truncated: true` 时只读并提示；不允许保存截断内容。
- 不提供重命名。

### 7.5 Tools 面板

- 列表：只显示工具名，可搜索；详情在右侧显示 description。
- 选中工具：schema（只读 JSON）、args 编辑器（CodeMirror JSON，按 schema 生成初始
  模板：properties 的默认值 / `""` / `0` / `false` / `[]` / `{}`）。
- `execute`：与其他工具一致可调用；`tools.invoke` 传入 `allow_execute=True`，桥内回调仍拒绝递归。
- 调用：`tools.invoke` → `job_id`；每 `job_poll_ms` 调 `tools.job` 直到终态。
- 结果区标题为“调用结果”，默认只显示最近一次；参数、状态、时间、`<pre>` + 复制；
  多次调用可勾选“显示历史”。
- 不把 Monitor 发起的工具调用写进 Agent 事件流（避免污染只读监视）。

### 7.6 Harness 面板

- Overview：`agent_id`、`thread_id`、`turn_id`、`model`、`api_format`、
  `workspace_root`、`inbox_dir`、`conversation`、`running`、`started/closed`、
  `queue_depth`、`pending_by_bucket`、`messages`、`pending_context`、
  `context_window`、`compact_threshold`、`context_stale`、`spec_fingerprint`。
- CacheEpoch：`value`、`tool_schema_fp`、`prompt_fp`、`reason`。
- Realms：id、state、error、shared、tools、mounts、context_due、
  context_injections。
- Tools：与 Tools 面板同源；Overview 里只显示数量与名字。
- Usage：`UsageTotals` 全字段表格 + 上下文占用进度条；`context_reported=false`
  显示“未上报”；`context_stale=true` 显示“压缩后待重报”。
- Mounts：`vfs.mounts` 的 prefix / readonly / description / owner_id。
- 刷新：Overview / Realms / Usage 手动刷新；可选 5s 自动刷新（默认关）。

### 7.7 Inbox / System Prompt / 二级详情（2026-12-06 追加）

- **Inbox**：`harness.queues` 返回 IMMEDIATE / MAJOR / BATCHED / ENVIRONMENT 四桶计数、
  `agent.queues.list()` 的全部 pending 条目、`queue_max`、`env_interval`、合批窗口；
  前端显示每条的 `age_seconds` / `deadline_in_seconds`，点击行查看完整文本与 extra。
- **System Prompt**：`SystemPrompt` 新增 `parts`（不影响 `sections` 指纹），每段包含
  `source/label/kind/text`；前端按 `source` 稳定映射侧色带颜色，展示完整文本。
- **Realm 详情**：`harness.realm{id}` 读取 `RealmManager.record()`，返回遮罩后的 config、
  工具、挂载、hooks、prompt fragment 与 context 计数；Realms 行点击进入二级页。
- **Frontend 详情**：`liorium.frontend.catalog` 记录存活实例（池/`FrontendBase` 登记），
  MonitorFrontend 直接处理 `harness.frontends` / `harness.frontend`，返回遮罩后的 config、
  `describe()`、HTTP 挂载；Frontends 行点击进入二级页。
- **compact 修复**：`_TurnEmitter` 在无回合绑定时回落到 EventHub，WeChat `/compact`
  维护任务产生的 `compact_*` 不再被静默丢弃。

## 8. 装配

### 8.1 profile 片段

```jsonc
{
  "version": 1,
  "id": "alice",
  "inbox": "agents/${conversation}",
  "prompt": ["AGENT.md"],
  "realms": [
    { "id": "core", "source": "liorium.core_tool_realm:CoreToolRealm" },
    { "id": "monitor", "source": "liorium.monitor:MonitorRealm" }
  ],
  "frontends": [
    {
      "id": "monitor",
      "source": "liorium.monitor:MonitorFrontend",
      "config": {
        "http_prefix": "/monitor/${conversation}",
        "realm_id": "monitor",
        "token": ""
      }
    }
  ]
}
```

- `token: ""` ⇒ 启动时随机生成并打日志；共享环境请用 `${MONITOR_TOKEN}`（profile 会
  展开环境变量）。
- 页面地址：`http://127.0.0.1:<port>/f/monitor/<conversation>/?token=<token>`。
- `monitor` 不默认启用；必须显式写进 profile。realm 缺失时 frontend 启动失败，
  pool 状态里可见错误。

### 8.2 构建接入

- `pyproject.toml`：
  - 新增 workspace 成员 `packages/liorium-monitor`；
  - `[tool.uv.sources]` 增加 `liorium-monitor = { workspace = true }`；
  - `packages/liorium-monitor/pyproject.toml` 自己的 `[tool.uv.sources]` 为
    `liorium-core` / `liorium-vfs` / `liorium-realm-base` / `liorium-frontend-base` /
    `liorium-agent` 声明 workspace 来源；`dependencies` 与之一致；
  - `[dependency-groups].dev` 增加 `liorium-monitor`；
  - 根项目 `force-include` 增加
    `"packages/liorium-monitor/src/liorium/monitor" = "liorium/monitor"`；
  - sdist `include` 已覆盖 `packages/*/src/liorium/**/*`，无需额外项；
  - 顶层 `description` 的包数量/列表更新。
- 根 `package.json`：
  - `workspaces` 增加 `packages/liorium-monitor/web`；
  - `clean` 列表增加该目录；
  - `build` / `test` / `typecheck` 用 `-ws` 自动覆盖。
- `packages/liorium-monitor/pyproject.toml`：
  - `[project.scripts]` 不新增（仅 Gateway 内运行）；
  - `[tool.hatch.build.targets.sdist] include = ["/src", "/web/dist"]`。
- CI（`.github/workflows/ci.yml`）：
  - 新增 web build job 或扩展现有 job：`npm run build -w liorium-monitor-web`，
    复制 `web/dist` → `src/liorium/monitor/web/`；
  - wheel 检查 `scripts/check_wheel.py` 的 `EXPECTED_PACKAGE_DATA` 增加
    `liorium/monitor/web/index.html`。
- `tests/test_architecture.py`：
  - `LIORIUM_ALLOWED["liorium-monitor"] = {"liorium.core", "liorium.vfs",
    "liorium.realm_base", "liorium.frontend", "liorium.agent", "liorium.monitor"}`；
  - 不使用裸 `asyncio.create_task`（用 `ctx.spawn` / `FrontendBase.spawn`），无需改白名单。

## 9. 测试与验收

### 9.1 Python

`packages/liorium-monitor/tests/test_monitor_realm.py`：

- 假 `RealmContext`（vfs / harness / spawn）或最小 Agent 装配。
- `harness.info/status/usage/realms` 返回可 JSON 化结构。
- `tools.list` 包含 `execute` 且 `invokable=true`。
- `tools.invoke` 立即返回 job_id；轮询 `tools.job` 到 done；`execute` 拒绝；
  未知工具拒绝；并发上限拒绝。
- `tools.invoke` 结果超长截断标记。
- VFS：list / stat / read（text/image/binary/too_large/truncated）/ write / mkdir /
  remove（非空目录 recursive=false 返回 false）/ find / 路径 `todo://` 归一化。
- 未知 action、非对象 params 报错。
- realm stop 后 running job 被取消（`ctx.tasks.cancel_all`）。

`packages/liorium-monitor/tests/test_monitor_frontend.py`：

- token：无 token 401；cookie / Bearer / query 通过；错误 token 401。
- Origin：同源通过；跨源 403；`allowed_origins` 白名单通过。
- `GET /` 设置 cookie；`/assets` 路径逃逸 404。
- `POST /api/rpc` 映射到 `send_to_realm`（假 handle）；未知 action 拒绝。
- WS：无 token close 1008；连接后收到 `hello`（含缓冲）；新事件收到 `event` 帧；
  慢客户端丢最旧。
- realm 缺失 ⇒ frontend start 失败。
- stop 关闭 WS 并卸载挂载。

### 9.2 前端

`packages/liorium-monitor/web/tests/`：

- `reducer.spec.ts`：14 类帧的回合视图；delta/reasoning/tool/compact 分段；
  tool_result 按 call_id 回填；done 落定 pending；interrupted/error 终态；realm/input
  条目；原始帧缓冲过滤。
- `runtime.spec.ts`：`?token=` / sessionStorage / 相对 API/WS URL。
- `vfs-path.spec.ts`（若前端有路径拼接）：根/子目录/编码正确。
- `typecheck` + `build` 通过；不新增 e2e（Gateway 集成由 Python 测试覆盖）。

### 9.3 手工验收

1. 启动 gateway；日志出现带 token 的 monitor URL。
2. 打开页面：Overview 显示 agent/model/realms；Events 显示后续回合。
3. 触发一个真实回合（微信/avatar/CLI 另一前端），Events 回合视图按序出现正文、
   reasoning、工具卡、终态；切原始帧能看到 JSON。
4. Tools：调用 `read` 读 `AGENT.md`，job 状态 running→done；`execute` 可调用。
5. VFS：浏览 `/`、`todo://`、`memory://`；编辑一个可写文本并保存；新建目录/文件；
   删除空文件；删除非空目录需勾递归；只读挂载写操作被拒绝。
6. 错误令牌 401；跨源 403；停止 gateway/前端后 WS 收到 closed。

## 10. 实施顺序

1. `liorium.monitor` 包骨架 + `protocol.py`（actions / 配置模型 / JSON 化助手）。
2. `MonitorRealm`：harness actions + VFS actions + job 表 + 单测。
3. `MonitorFrontend`：mount / auth / RPC / WS / 环形缓冲 + 单测。
4. 根 pyproject / workspace / CI / wheel 检查接入。
5. Vue 工程：shell + tokens + runtime/rpc + Events 面板（msg-render reducer）。
6. Tools 面板 + job 轮询。
7. VFS 面板 + CodeMirror。
8. Harness 面板 + 手工验收。
9. 文档：本计划转“已实现”时更新 `docs/ARCHITECTURE.md`、根 README、包 README、
   `docs/API.md`（action 表 / 配置 / URL）。

## 11. 按默认值取值的项（本版不阻塞）

| 项 | 默认 | 理由 |
|---|---|---|
| 事件缓冲 | 2000 帧 / 64 MiB | 开发期足够；超出淘汰最旧 |
| 客户端队列 | 256 帧 | 与 avatar 一致；慢客户端丢最旧 |
| 工具 job 轮询 | 500ms | 简单、不污染 Agent 事件流；长工具不堵锁 |
| 并发 job | 8 | 防止误点打爆；服务端强制 |
| job 结果 | 2M 字符截断 | 防止单条结果吃光内存 |
| 读取上限 | 8 MiB | 文本可截断预览；二进制/图片超限只给元数据 |
| 写入上限 | 8 MiB | 防止大 body；MVP 不做流式上传 |
| 原始帧视图 | 保留 | debugger 价值；默认回合视图 |
| Events 默认视图 | 回合 | 可读性优先 |
| 页面语言 | 中文 | 与 Faust Configer 一致 |
| 聊天输入 | 不做 | 需求是只读监视 + 工具/VFS 操作 |
| Pinia | 不引入 | 页面小；composable 足够 |
| Mermaid | 不接 | 不新增依赖；msg-render 保留占位 |
| Monitor 默认启用 | 否 | 开发工具，显式写进 profile |
| 独立 CLI | 不做 | 已确认 Gateway 形态 |
| 多 Monitor 前端 | 每会话一个 | `http_prefix` 唯一性由 pool 校验 |
| 自动刷新 Harness | 默认关，可开 5s | 避免无谓 RPC |
| VFS 重命名 | 不做 | VFS 无原语；不伪造 |
| 写冲突 | last-write-wins | 已确认；UI 提供手动刷新 |

## 12. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| `send_to_realm` 串行 | 长 RPC 堵其他 Monitor 请求 | 工具走 job；VFS/harness handler 廉价；RPC 30s 超时 |
| `vfs.find` / lazy `vfs.list` 可能较重 | 占住 realm 消息锁 | v1 直接执行并接受；VFS 通常很小；后续可改成 job |
| 事件帧过大 | 缓冲吃内存 / WS 卡顿 | 总字节上限 + 客户端队列丢最旧；不改变 Agent 侧发布 |
| 后写覆盖 | 覆盖 Agent 并发写入 | 已确认接受；UI 保存前可手动刷新；只读挂载由 VFS 拒绝 |
| 工具调用副作用 | 改状态 / 跑命令 | 仅 token 用户可调用；`execute` 拒绝；结果/错误可见 |
| Gateway 反代暴露 | 任意 VFS 写/工具调用 | 强制 token；Origin 同源；文档要求不要公开暴露 |
| 事件类型演进 | reducer 漏帧 | 未知帧进原始视图；回合视图忽略未知类型并计数 |
| `express`/静态路径逃逸 | 读到 web 目录外 | `_safe_relative` 等价实现；resolve 后必须在根内 |
| msg-render 依赖 | 构建体积 | 已有 npm 包；monitor 不重复打包 marked/DOMPurify |
| 包数据遗漏 | wheel 无页面 | CI 复制 + `check_wheel.py` 断言 |

## 13. 待确认假设

以下不影响架构，但实现前可被用户推翻：

1. 页面只挂在 Gateway；不提供独立 `liorium-monitor` 进程。
2. Monitor 不默认加入任何 profile；需要用户显式声明 realm + frontend。
3. 工具调用历史与 VFS 操作历史只存在前端内存 / realm job 表，不落盘。
4. 事件缓冲不持久化；页面刷新只回放当前 frontend 实例启动后的帧。
5. 图片/二进制只读（可下载），不支持上传/替换。
6. VFS 文本编辑保存为 `Text`，不保留原节点类型（图片/二进制节点被文本覆盖是允许的，
   与 Agent 的 `write` 工具一致）。
7. 不显示系统提示词与会话消息历史；需要时另开核心只读端口。
