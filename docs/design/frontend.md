# Frontend：轻量、非侵入、可组合的对话前端

> **状态：2026-11-18 设计冻结并已实现（`liorium-frontend-base`）。** 本文是 frontend 扩展点的
> 权威设计稿；实现与本文同提交，签名以源码为准，冲突时两边同时改。
> 池（森林装配、`pool.json`、`liorium-gateway`）见 [pool.md](pool.md)。

## 1. 一句话

frontend 是**挂在一条会话上的附件**：它把某个外部通道的收发、渲染、节奏翻译成
`Inbound` / `Outbound`，**不拥有 Agent、不拥有池、不改 spec**；多个前端可以同时挂在
同一个 Agent 上，也可以和宿主自己 `agent.stream()` 的直连监听并存。

## 2. 目标与非目标

**目标**

- 轻量：一个前端 ≈ 一个 `start(handle)` + 一个 `stop()`；不需要懂 graph / worker / hub。
- 非侵入：`LioriumAgent` 不加任何 frontend 字段或方法；前端拿到的只有窄句柄。
- 多实例：N 个前端可同时加载，彼此隔离；同一会话可挂 N 个（默认配置 1:1）。
- 组合：每个前端可以只负责一件事（心理：只收 `create_game` realm 帧的 HTML 渲染器、
  只发通知的推送器、只处理文本的聊天前端），由订阅过滤器表达职责，而不是靠“收到再丢”。
- 直通：原始事件流是一等能力（`handle.events()`），桥只是可选的糖。

**非目标（v1）**

- 不做跨进程/跨语言前端（要就新增一种宿主实现，见 §12）。
- 不做“开口节奏”（合批、闸门、什么时候该回）——那属于前端，在 `push()` / `deliver()` 之前，
  沿用 [event-stream.md](event-stream.md) 附录 B 的约定。
- 不做能力声明元数据（`capabilities`）；职责用过滤条件表达。
- 不做富媒体出站（按钮、卡片、小程序）；图片/文件用 `Attachment` 单独表达。

## 3. 不变量

1. **前端不拥有 Agent**：不构造、不 `start()/close()`、不 `apply()`、不改 spec / profile。
2. **池拥有森林**：一个会话 = 一个 Agent + N 个前端；装配与生命周期在 `liorium.pool`（[pool.md](pool.md)）。
3. **句柄是视图不是独占**：同一会话的多个前端各持一个 `ConversationHandle`，互不影响；
   每个前端自己开自己的订阅。
4. **前端坏了只影响自己**：前端 task 抛错 ⇒ 池标记该前端 `failed`，Agent 照跑。
5. **事件流不回放、不阻塞**：`events()` 就是 `agent.stream()`（`event-stream.md` §6），
   订阅时刻起算；前端慢不拖慢 Agent。
6. **`conversation` 是不透明键**：前端定义且稳定（微信单聊 = `from_user_id`，群聊 = 群 ID），
   框架只当键用。
7. **realm 帧原样透传**：`realm/name/data` 一字不改；桥不许合并、改写、截断 realm 帧。

## 4. 配置：`frontends` 条目

frontend 条目写在哪份 profile 里，由用户决定（本文只定义条目）；微信场景是“人格 profile
自己声明 frontends，`pool.json` 负责把会话路由到这份 profile”，见 [pool.md](pool.md) §3。

```jsonc
{
  "version": 1,
  "id": "alice",
  "inbox": "${inbox}",
  "prompt": ["AGENT.md"],
  "realms": [ /* 与现状一致 */ ],
  "frontends": [
    { "id": "wx",
      "source": "liorium.frontend_wechat:WechatFrontend",   // 类或工厂
      "config": { "account": "bot1", "peer": "${conversation}" } },
    { "id": "game",
      "source": "my_game:GameFrontend",
      "config": { "realm": "create_game" } }
  ]
}
```

| 字段 | 必填 | 含义 |
|---|---|---|
| `id` | 是 | 会话内唯一；与类/工厂声明的 `id` 不一致 ⇒ 加载失败（同 realm） |
| `source` | 是 | `pkg.mod:Class` / `pkg.mod:factory` / `./file.py:Class`；解析规则与 realm 完全一致（`profile/loader.py`） |
| `config` | 否 | 有 `Config`（pydantic）就校验并补默认值；没有就原样透传 dict |

**schema 归属**：`FrontendEntry` / `FrontendSpec` / `resolve_frontend_entries()` 在
`liorium-frontend-base`（`liorium.frontend`）；`liorium.profile` 依赖它（loader 调解析函数）。
这是刻意的依赖方向：`liorium.frontend` **不** import `liorium.profile`，避免环。

**运行期形状**：

```python
@dataclass(frozen=True)
class FrontendSpec:
    id: str
    conversation: str          # 由池从路由注入；不写进配置文件
    config: Mapping[str, Any]  # 已由 Config 校验/补默认（若有）
```

## 5. 运行时契约

```python
class Frontend(Protocol):
    id: str
    Config: type[pydantic.BaseModel] | None      # 可选（工厂函数也可挂属性）
    requires: Sequence[str] = ()                  # 可选；frontend 之间的依赖（不参与排序，v1 不启用）
    async def start(self, handle: ConversationHandle) -> None
    async def stop(self) -> None
```

可选的骨架（不强制）：``liorium.frontend.FrontendBase`` 负责 ``state`` / ``error`` 与受管后台
任务——``spawn(coro)`` 会把异常记进 ``error`` 并把状态标成 ``failed``，池的 ``status()``
直接读这两个字段。

前端可以在 ``start()`` 里调用 ``add_index_link(title, url)``，把带自己 token 的页面地址登记到
Gateway 主索引；``FrontendBase`` / 池在停止和启动失败时清理。主索引按 ``conversation``
分组，密码来自 ``pool.json`` 的 ``index.password``；空密码关闭入口。

```python
class ConversationHandle:
    conversation: str

    # ① 原始通道：零转换，14 类帧全给（含 input / realm），语义 = agent.stream()
    def events(self, *, ids: Sequence[str] | None = None) -> AsyncIterator[Event]

    # ② 便捷通道：带来源的信封 + 订阅期过滤（可不用）
    def outbound(
        self,
        *,
        sources: Sequence[Literal["turn", "realm"]] | None = None,
        kinds: Sequence[str] = ("reply", "error", "notice"),
        realms: Sequence[str] | None = None,
        streaming: bool = False,
        max_chars: int = 0,
        steps: bool = False,
    ) -> AsyncIterator[Outbound]

    # ③ 入站 / 直达 realm / 控制
    async def deliver(self, inbound: Inbound, *, origin: str | None = None) -> str
    async def send_to_realm(self, realm_id: str, name: str,
                            data: Mapping[str, Any] | None = None) -> Any
    async def interrupt(self, reason: str = "user") -> bool
    async def reset_dialog(self) -> None
    async def compact(self) -> bool
    async def usage(self) -> UsageSnapshot
    async def reset_usage(self) -> None
    async def read_text(self, path: str) -> str
    async def list_vfs(self, path: str = "/") -> tuple[str, ...]
    def tool_names(self) -> tuple[str, ...]
    @property
    def workspace(self) -> Path
    @property
    def model(self) -> str
    def status(self) -> AgentStatus
```

实现方式（不许发明第二套）：

| 方法 | 实现 |
|---|---|
| `events(ids=…)` | `self._agent.stream(ids=ids)`，**不加任何中间层** |
| `deliver()` | 所有附件都写磁盘 `<inbox_dir>/uploads/<message_id>/<name>`；图片额外以 `agent://uploads/<message_id>/<name>` 传入 `agent.push(..., images=[...])`，由 `mm_bridge` 在请求期还原成图片块，文本里也留同一路径的指针；**非图片**（文件/音频/视频）文本里给绝对磁盘路径。Agent 启动时把 `uploads/` 投影到 VFS 的 `/uploads`，因此进程重启后图片仍可读。返回该 id。`message_id` 就是事件流关联键（`input` 帧 / `start.inputs`） |
| `send_to_realm()` | `agent.send_to_realm(realm_id, name, data)`（`agent.py:726` 的既有语义：不进历史/事件流，同 realm 串行） |
| `interrupt()` / `status()` | 直接转发 `agent.interrupt()` / `agent.status()` |
| `reset_dialog()` / `compact()` | 转发 `agent.reset_dialog()` / `agent.compact_now()`（后者是 2026-11-19 新增的手动压缩入口，与自动压缩共用 `CompactMiddleware.force_compact`） |
| `workspace` | `agent.spec.effective_workspace_root`（只读路径；通道前端做 `outbox/` 之类文件约定时用） |
| `usage()` / `reset_usage()` | 转发 `agent.usage()` / `agent.reset_usage()`：当前上下文（checkpoint 里最近一次 API 上报）+ 持久累计（`inbox_dir/usage.json`，跨压缩/重启） |
| `read_text()` / `list_vfs()` | 直接转发 `agent.vfs.read_text()` / `agent.vfs.list()`；供前端只读展示 `todo://` / `subagents://` / `/skills` |
| `tool_names()` / `model` | `agent.tools` 的工具名（装配顺序）/ `agent.spec.model`；不暴露运行时对象 |

`deliver()` 是 `async`，但**只等附件上传与入队**（毫秒级），**不等回合结束**（A1 的语义
没变）；回复从 `outbound()` / `events()` 自己消费。长轮询前端因此不会被长回合卡住。

斜杠命令是**各前端自己的约定**，不属于 `ConversationHandle` 契约；微信前端的清单与
行为见 `packages/liorium-frontend-wechat/README.md`。

### 5.1 `Inbound`

```python
@dataclass(frozen=True)
class Inbound:
    conversation: str
    message_id: str                 # 通道侧唯一键；push 用它做关联键
    sender: str                     # 通道侧发送者标识
    text: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)      # 结构化输入（游戏点击、按钮回调…）
    attachments: tuple[Attachment, ...] = ()
    meta: Mapping[str, Any] = field(default_factory=dict)      # 通道私有信息（原样记录，框架不解释）
```

- `text` 走回合（`push`）；`data` 有内容且前端想直达 realm 时，用 `send_to_realm()`。
- 同一个 `message_id` 再次 `deliver()` 命中 Inbox 的“同 id 原位替换”（`event-stream.md` §4），
  这是框架提供的唯一去重语义——通道级去重（游标、`message_id` LRU）仍然是前端的责任。

### 5.2 `Outbound`

```python
@dataclass(frozen=True)
class Outbound:
    conversation: str
    id: str                          # turn 帧 = turn_id；realm 帧 = 桥分配的稳定序号
    source: Literal["turn", "realm"]
    kind: Literal["reply", "delta", "progress", "notice", "error", "realm"]
    text: str                        # turn：累积/分片后的文本；realm：data["text"] 若为 str，否则 ""
    data: Mapping[str, Any]          # realm 帧 = data 原样；turn 帧 = {}
    realm: str | None                # realm 帧才有
    name: str | None                 # realm 事件名（"game.created"）
    attachments: tuple[Attachment, ...] = ()
```

| `kind` | 来源帧 | 语义 |
|---|---|---|
| `reply` | `delta*` → 终态 | `streaming=False` 时一回合**至少一条**（`max_chars=0` 恰好一条；分片仍是 `reply`，按序发送） |
| `delta` | `delta` | `streaming=True` 时的增量文本，`id=turn_id` |
| `progress` | `tool_start` / `tool_result` / `compact_start` / `compact_done` | 仅 `steps=True` 才产 |
| `notice` | `round_aborted` / `interrupted` | 人话通知（“本轮被打断”） |
| `error` | `error` | 回合失败；`text` 为错误原文 |
| `realm` | `realm` | 逐帧透传，`data/realm/name` 原样 |

**终态恰好一次**：桥按 `done | interrupted | error` 关回合；每回合最多一条终态产物
（`reply` / `error` / `notice`），同回合后续到达的同类帧丢弃。`streaming=True` 时 `delta`
已经流过，终态**不再重发全文**；`round_aborted` / `interrupted` 无论是否流式都产出 `notice`。

**订阅期过滤**：

```python
handle.outbound(realms=("create_game",))          # 只收这一族 realm 帧
handle.outbound(kinds=("reply", "error"))         # 只要人话
handle.outbound(sources=("realm",))               # 不要回合内容
```

过滤在桥的消费循环里做（一次 `if`），不是“先全收再丢”。**默认 `kinds` 不含 `realm`**：
聊天前端不需要显式排除 realm 数据。

### 5.3 `Attachment`

```python
@dataclass(frozen=True)
class Attachment:
    kind: Literal["image", "file", "audio", "video"]
    name: str | None = None
    mime: str | None = None
    data: bytes | None = None       # 二选一：内联字节 或 本地路径
    path: Path | None = None
    meta: Mapping[str, Any] = {}
```

图片入站由通道前端解密后随 `Inbound.attachments` 交给 `deliver()`：内容落到 Agent 的
`<inbox_dir>/uploads/<message_id>/<name>`（磁盘是真相源），同时以 `agent://uploads/...`
引用传给 `push(images=...)`；`mm_bridge` 在请求期把引用还原成图片块，回合文本里也留
`[附件] agent://uploads/...` 指针供模型显式 `read`。Agent 启动时把 `uploads/` 投影到
VFS 的 `/uploads`，所以同一路径跨进程重启仍可读。**非图片**（文件 / 音频 / 视频）同样落
`<inbox_dir>/uploads/...`，但不进图片引用，文本里给绝对磁盘路径。出站附件 v1 只由通道
前端自己决定怎么发，桥原样透传。

## 6. 组合示例：只渲染小游戏的前端

```python
class GameFrontend:
    id = "game"
    async def start(self, handle):
        self._task = asyncio.create_task(self._pump(handle))

    async def _pump(self, handle):
        async for msg in handle.outbound(realms=("create_game",)):
            await self._ws.send(render_html(msg.data["scene"]))   # 只关心 data

    async def stop(self):
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
```

它不处理入站（用户点按另由一个 `inbound → handle.send_to_realm("create_game", "game.click", …)`
的处理器做），也不看回合内容——**这两点都由订阅过滤器表达**，不靠自觉。

同一个会话可以再挂一个微信前端只发 `kinds=("reply",)`，两者互不干扰（同一 `stream()` 的
两个订阅者，各自收全量）。

## 7. 工厂模式

`source` 指向可调用对象即可：

```python
# wechat 包的工厂：每会话一个新前端，共享客户端在模块缓存里
def make_wechat_frontend(spec: FrontendSpec) -> WechatFrontend:
    cfg = WechatConfig.model_validate(spec.config)
    client = get_client(cfg.account)            # 模块级 cache + refcount
    return WechatFrontend(spec.conversation, client, cfg)

make_wechat_frontend.id = "wechat"
make_wechat_frontend.Config = WechatConfig
```

| 点 | 规则 |
|---|---|
| 签名 | `factory(spec) -> 实例`：realm 收 `RealmSpec`（现状 `manager.py:46,208`），frontend 收 `FrontendSpec`（含 `conversation`） |
| 调用时机 | **只在启动期调用**；加载期绝不调用（工厂可能读 token、开连接） |
| 配置校验 | 类看 `Config` 属性；函数可选挂同名属性。没有 `Config` ⇒ 原样透传 dict，不做校验 |
| `id` / `requires` | 类/函数上的可选属性；有就加载期校验（`id` 必须与条目一致），没有不校验。实例返回后池仍检查实例 `id` |
| 实例唯一 | **必须每个 conversation 返回新实例**；池检查 `id()` 不与同会话其他前端重复，撞了报错 |
| 共享资源 | 放在实例内部：模块级 `dict[account] -> client` + 引用计数；框架**不提供**缓存原语 |
| 依赖注入 | 工厂只能拿到 `spec`（配置）——拿不到 Agent、池、profile；要 talking 用句柄 |

realm 侧同步补齐同一套语义（函数 `source` + 可选 `Config`/`id`/`requires` + 启动期调用），
现有类写法零改动。

## 8. 变量、路径与校验

复用 profile 已有的 `${VAR}` 展开（`profile/loader.py:57-71`：键不动、只展开字符串值、
未定义变量报错、`$$` 转义、`~` 展开）。**不发明新语法**。

```jsonc
// pool.json 的路由
{ "conversation": "wxid_alice", "profile": "personas/alice.json",
  "vars": { "inbox": "agents/alice", "display_name": "小爱" } }
```

| 规则 | 决策 |
|---|---|
| 自动注入 | 池加载 profile 时注入 `conversation`（原始键）；`vars` 里的同名键 ⇒ 报错，不许覆盖 |
| 优先级 | `vars` ∪ 自动注入 **覆盖** `os.environ` / `.env`；其余变量仍从环境取 |
| 未定义 | 加载期 `ProfileSchemaError`（现有行为，不静默留空） |
| 目录唯一 | 池在加载完全部 route 后校验各 `spec.inbox_dir` 两两不同；撞了整体加载失败。**不做**按会话自动派生目录 |
| 标准入口 | `AgentProfile.load(path, vars={...})`；`from_dict(..., vars={...})`。CLI 直接跑单 Agent 时注入 `{"conversation": "local"}`，同一份 persona 文件两种模式都能加载 |

因此“同一人格文件服务多个会话”的写法是：profile 里 `"inbox": "${inbox}"`，每条路由给不同
`inbox`；`"id"` 若要区分，用 `"${conversation}"` 或直接靠路由的 `inbox` 唯一性校验兜住。

## 9. 生命周期

前端由**池**持有与启停（前端自己不碰 Agent）：

```
start:  agent.start()  →  frontend.start(handle)      # 每个条目一个 task
stop :  frontend.stop() →  agent.close() → build.close()   # 严格反序
```

| 情况 | 行为 |
|---|---|
| `frontend.start()` 抛错 | 该前端标 `failed`（错误进 `pool.status()`），Agent 与其他前端照跑；不重试 |
| 前端 task 运行期抛错 | 同上；不自动重启（v1），日志 error |
| `agent.start()` 抛错 | 该 route 整体失败；池继续启其他 route（见 [pool.md](pool.md) §6） |
| profile 热重载 | 前端**不重启**（只握句柄，Agent 身份不变）；条目增/删/改才对该会话 `stop/start` 对应前端 |
| 池关闭 | 先停前端再关 Agent，反序遍历；前端 `stop()` 必须幂等、可被取消 |

## 10. 与 Core 的边界（不改这些）

| 不改 | 依据 |
|---|---|
| 14 类事件帧与冻结字段 | `tests/test_event_contract.py`、`docs/API.md:35` |
| `push()` / `stream()` / `inject()` / `send_to_realm()` 语义 | `event-stream.md` §3、`agent.py:631-764` |
| `LioriumAgent` 的公共面 | 本文新增的一切都在 `liorium.frontend` / `liorium.pool` |
| Inbox 的去重语义（同 id 原位替换） | `event-stream.md` §4；通道级去重仍在前端 |

## 11. 测试与验收

| 范围 | 关注点 |
|---|---|
| `liorium-frontend-base` | 条目解析（类/工厂、`Config` 校验/透传、`id` 不一致报错）；`events()` 与 `stream()` 逐帧等价；`outbound` 过滤（sources/kinds/realms）；realm 帧逐帧透传且 `data` 不被改写；turn 累积/分片/`max_chars`；`streaming=True` 的 `delta`；终态恰好一次；同会话两前端各收全量；`deliver()` 用 `message_id` 作关联键；`send_to_realm` 直通 |
| `liorium-profile` | `load(vars=)` 覆盖环境、注入 `conversation`、缺变量报错、`frontends` 校验在加载期完成 |
| 跨包 | 假前端 + 假模型：`create_game` realm 的 `emit` 只被订阅该 realm 的前端收到；未被订阅的帧不影响任何人 |

## 12. 后续（v2 候选，不进 v1）

- 跨进程/跨语言前端：需要新冻结一套线协议（JSON 帧 + 版本 + 重连），把 `ConversationHandle`
  换成 WS 客户端；`Frontend` 协议本身不变。
- 能力声明（`consumes`/`produces`）与静态校验：等真的出现“两个前端抢同一条回复”的运维事故再说。
- 富媒体出站（按钮、卡片）：先在通道前端内部实现，稳定后再进 `Outbound`。

## 13. 决策记录

| # | 决策 | 理由 |
|---|---|---|
| F1 | 同进程 Python 插件（已实现） | `push()` 同步、`stream()` 是进程内迭代器，跨进程要重做一套线协议 |
| F2 | 前端不拥有 Agent，池持有 | 多前端共享一个 Agent 时不重复建图/建池 |
| F3 | 原始事件 `events()` 一等 | “简单粗暴”的监听不该被桥绑架 |
| F4 | `Outbound` 带 `source/realm/name/data` + 订阅过滤 | 局部职责前端（只收某 realm）必须能表达 |
| F5 | realm 帧逐帧透传，turn 帧累积/分片 | realm 的 `emit` 就是“一件事一帧” |
| F6 | 不做 `capabilities` | 过滤条件已足够表达；少一套无人维护的元数据 |
| F7 | 工厂只在启动期调用；实例必须新 | 加载期不能开连接；共享资源靠模块缓存 |
| F8 | 变量复用 `${}` 且覆盖环境 | 少一种语法；环境同名不得改路由语义 |
| F9 | 目录不做自动派生，冲突加载期报错 | 与仓库“显式 + 加载期校验”一致 |
| F10 | 句柄允许多前端共享（视图非独占） | 支持“通道 + 渲染器”组合；重复回复是配置责任 |
| F11 | schema 放 `liorium-frontend-base` | `profile` 依赖它一次，换取单一真相 |
