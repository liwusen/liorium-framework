# Agent 池（森林）与 `liorium-gateway`

> **状态：2026-11-18 设计冻结并已实现（`liorium-pool` / `liorium-gateway` /
> `liorium-frontend-wechat`）。** frontend 契约见 [frontend.md](frontend.md)；
> 本文只管“多条会话怎么装配、怎么启停、微信通道怎么落地”。

## 1. 一句话

池是**森林**：每条会话一个独立的根 Agent + 一到多个前端；装配来自 `pool.json`，
生命周期由 `liorium.pool` 独占，`liorium-gateway` 只是一个命令行外壳。

## 2. 模型

| 概念 | 定义 |
|---|---|
| 会话（conversation） | 不透明键，由通道定义；微信单聊 = `from_user_id` |
| route | 一条“会话 → 人格 profile + 变量”的映射，来自 `pool.json` |
| 会话单元 | `(build, agent, frontends[])`；`build` 是 `ProfileBuild`（共享 `ProviderRegistry`，每会话一个 `ChatModelPool`——思考强度/温度属于 profile） |
| 森林 | 会话单元之间**没有**父子关系；子代理树只在单元内部存在 |
| 1:1:1 | 微信：一个用户 ↔ 一个前端实例 ↔ 一个 Agent；同一会话可挂更多前端（默认不挂） |

**没有自动淘汰。** 空闲关闭人格 Agent 没有收益（checkpoint 与 realm 状态都持久化，
重开要重连 realm、重开会话），只会制造抖动；`max_sessions` 只做硬保护。

## 3. `pool.json`

```jsonc
// ~/.liorium/pool.json（发现顺序：--pool > ./.liorium/pool.json > ~/.liorium/pool.json）
{
  "version": 1,
  "routes": [
    { "conversation": "wxid_alice", "profile": "personas/alice.json",
      "vars": { "inbox": "agents/alice", "display_name": "小爱" } },
    { "conversation": "wxid_bob", "profile": "personas/alice.json",
      "vars": { "inbox": "agents/alice-b", "display_name": "小爱B" } }
  ],
  "limits": { "max_sessions": 8, "start_timeout": 30 },
  "index": { "password": "change-me" }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `version` | 是 | 目前只支持 `1` |
| `routes[].conversation` | 是 | 不透明键；重复 ⇒ 加载失败 |
| `routes[].profile` | 是 | 相对 `pool.json` 所在目录解析；也可绝对路径 |
| `routes[].vars` | 否 | 传给 `AgentProfile.load(vars=...)`；不得包含 `conversation` |
| `limits.max_sessions` | 否 | 默认 `8`；加载期路由数超限 ⇒ 失败，`add()` 超限 ⇒ 抛错 |
| `limits.start_timeout` | 否 | 默认 `30` 秒；单会话 `agent.start() + frontends.start()` 的时限 |
| `index.password` | 否 | Gateway 主索引密码；空字符串关闭主索引。`reload()` 后生效，旧会话失效 |

profile 文件本身不认识“池”：它只是今天的 `profile.json` 加了一个 `frontends` 列表
（见 [frontend.md](frontend.md) §4），路径用 `${inbox}` 等变量区分会话。

## 4. 加载与校验（全部在加载期完成）

`AgentPool.load(path)` 依次做：

1. 读 `pool.json`；未知键 ⇒ 失败（`extra="forbid"` 风格，同 profile schema）。
2. 对每条 route：`AgentProfile.load(route.profile, vars={**route.vars, "conversation": key})`
   —— 变量覆盖环境、未定义报错、`frontends` 条目在此时完成 `source` 导入 + `Config` 校验。
3. 校验 `spec.inbox_dir` 两两不同（同一份 persona 服务多会话时防止状态串台）。
4. 校验 `conversation` 不重复、不为空；路由数 ≤ `max_sessions`。
5. **不启动任何东西、不调用任何工厂**（工厂可能读 token/开连接）。

`--check` 跑的就是第 1-4 步，退出码即结果。

## 5. `AgentPool` API

```python
class AgentPool:
    @classmethod
    def load(cls, path: str | Path, *, env=None) -> "AgentPool"

    async def start(self) -> StartReport          # 逐 route 启动，失败隔离
    async def stop(self) -> None                  # 反序：frontend.stop → agent.close → build.close
    async def add(self, route: PoolRoute) -> None # 运行期新增；与单条启动同一条代码路径
    async def remove(self, conversation: str) -> None
    async def reload(self) -> ReloadReport        # 重读 pool.json 做差量
    def status(self) -> PoolStatus
    def conversations(self) -> tuple[str, ...]
```

```python
# 配置对象是 pydantic（frozen + extra="forbid"），字段与 pool.json 一一对应
class PoolRoute(BaseModel):   conversation: str; profile: str; vars: dict[str, str] = {}
class PoolLimits(BaseModel):  max_sessions: int = 8; start_timeout: float = 30.0
class PoolIndex(BaseModel):   password: str = ""

@dataclass(frozen=True)
class ConversationStatus:
    conversation: str
    agent_id: str
    running: bool                       # 是否有回合在跑
    frontends: tuple[FrontendStatus, ...]   # (id, state: starting|running|failed|stopped, error)
    realms: tuple[RealmStatus, ...]      # 失败项从 agent.status() 抄来
    error: str | None = None             # 会话级失败（启动/重载）；前端失败在 frontends 里

@dataclass(frozen=True)
class StartReport:
    started: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]   # (conversation, error)
```

`start()` 的失败隔离：某 route 的 `agent.start()` 失败 ⇒ 该会话不进入池（同 route 的其他
信息进 `failed`），其余 route 继续；某前端 `start()` 失败 ⇒ 会话保留，该前端标 `failed`。

## 6. 生命周期时序

```
pool.start()
  for route in routes:                      # 串行；森林之间无依赖，串行只为日志可读
      profile = AgentProfile.load(..., vars)
      build   = profile.build()             # 共享 ChatModelPool（一次 provider 加载）
      agent   = build.create_agent()
      await agent.start()
      for entry in profile.frontends:
          frontend = resolve(entry)(FrontendSpec(id, conversation, config))
          await frontend.start(ConversationHandle(agent, conversation))
      pool[conversation] = (build, agent, frontends)

pool.stop()                                 # 反序逐会话
  frontend.stop()  (all, 并发取消)
  await agent.close()
  await build.close()
```

前端与 Agent 的绑定只发生在 `start(handle)` 那一次；之后前端**只握句柄**，
所以 profile 的模型/prompt/realm 改动不会让前端重启。

## 7. `reload()` 的差量语义

| 变化 | 行为 |
|---|---|
| 新 route | 走单条启动路径，加入池 |
| 删除 route | 前端 `stop` → `agent.close` → `build.close`，移出池 |
| 同一 route 的 profile 文件内容变了 | 重新 `load + build`；先把 Agent 的 `model_factory`/`compact_model_factory` 换到新 build 的池，再 `apply(派生 spec, force=True)`（`agent.py:802`）；成功后关旧池。身份字段（`id`/`inbox_dir`）不变；前端不重启 |
| `frontends` 条目增/删/改 | 仅对该会话：`stop` 被删/被改的旧前端，`start` 新增/改后的前端；Agent 不动 |
| `vars` 变了 | 视为“profile 文件内容变了”处理（重新 load），但 `inbox_dir` 变化会被 `apply()` 的不可变性拒绝 ⇒ 该会话进 `failed`，其余继续 |

`ReloadReport{applied: tuple[str,...], failed: tuple[(conversation, error),...]}`。

## 8. 微信通道：官方 iLink Bot API

**结论：自己写薄客户端（`httpx`），不引入第三方 SDK 作运行时依赖。** 依据是官方
`Tencent/OpenClaw-Weixin` 的协议文档（`docs/protocol_zh_CN.md`）；`nightsailer/wechat-clawbot`
是行为参照（MIT），不作为依赖。

### 8.1 硬约束

- **一个微信号只能创建 1 个 Bot，且与该微信 1:1 绑定**；多人不能共享同一个 Bot。
  因此“多用户”= Bot 主人微信里的多个联系人，与 §2 的固定路由表完全吻合。
- 腾讯只是管道，可随时终止或改协议；`channel_version` 有版本白名单语义（见 8.2）。

### 8.2 传输与鉴权

| 项 | 值 |
|---|---|
| API base | `https://ilinkai.weixin.qq.com`（登录成功后以 `confirmed.baseurl` 为准；`scaned_but_redirect` 时改到 `redirect_host`） |
| CDN base | `https://novac2c.cdn.weixin.qq.com/c2c`（响应给了 `full_url` 就优先用它） |
| 请求头 | `Content-Type: application/json`、`AuthorizationType: ilink_bot_token`、`Authorization: Bearer <bot_token>`、`X-WECHAT-UIN: base64(十进制随机 uint32)`、`iLink-App-Id: bot`、`iLink-App-ClientVersion: 0x00MMNNPP 的十进制字符串` |
| `base_info` | 所有鉴权 POST 带 `{channel_version, bot_agent}`；`channel_version` **前三位必须是插件版本（当前 3.x.x）**，宿主版本只能放后缀（`3.0.1/liorium-<ver>`），否则后台记 `0.0.0` |
| 错误 | HTTP 非 2xx 抛；业务 `ret/errcode` 分接口处理：`getupdates` 的 `-14` ⇒ 暂停 1 小时再重登（本实现直接标 `needs_relogin`） |

### 8.3 端点

| 端点 | 方法 | 用途 / 关键字段 |
|---|---|---|
| `/ilink/bot/get_bot_qrcode?bot_type=3` | POST | body `{local_token_list: []}`（可选 `bot_spam_ticket`）→ `{qrcode, qrcode_img_content}` |
| `/ilink/bot/get_qrcode_status?qrcode=…` | GET | 长轮询 35s；`status ∈ {wait, scaned, confirmed, expired, need_verifycode, verify_code_blocked, scaned_but_redirect, binded_redirect}`；`confirmed` 返回 `bot_token / ilink_bot_id / baseurl / ilink_user_id`；PIN 用下一次轮询的 `verify_code` |
| `/ilink/bot/getupdates` | POST | `{get_updates_buf, base_info}` → `{ret, msgs, get_updates_buf, longpolling_timeout_ms}`；游标非空才更新 |
| `/ilink/bot/sendmessage` | POST | `{msg:{to_user_id, client_id, message_type:2, message_state:2, context_token, item_list:[{type:1,text_item:{text}}]}, base_info}`；**回带入站 `context_token`** |
| `/ilink/bot/getconfig` | POST | `{ilink_user_id, context_token?}` → `{typing_ticket}` |
| `/ilink/bot/sendtyping` | POST | `{ilink_user_id, typing_ticket, status:1/2}` |
| `/ilink/bot/getuploadurl` | POST | `{filekey, media_type(1图/2视频/3文件/4语音), rawsize, rawfilemd5, filesize, no_need_thumb, aeskey}` → `{upload_full_url?/upload_param, thumb_upload_param?}` |
| `/ilink/bot/msg/notifystart`、`notifystop` | POST | 通道启停通知；失败只告警 |

媒体：AES-128-ECB + PKCS#7；上传后从响应头 `x-encrypted-param` 取下载参数；下载优先
`full_url`，图片优先用 `image_item.aeskey`（十六进制）否则 `media.aes_key`（base64）。

### 8.4 入站消息模型

`WeixinMessage{seq, message_id, from_user_id, to_user_id, session_id, group_id, message_type(1用户/2Bot), message_state(0新/1生成中/2完成), item_list, context_token, create_time_ms}`；
`item_list[].type` = `1文本 / 2图片 / 3语音 / 4文件 / 5视频 / 11工具调用 / 12工具结果`；
语音的 `voice_item.text` 可能是转写文本；媒体在 `media{encrypt_query_param, aes_key, encrypt_type, full_url}`。

### 8.5 v1 范围（逐条定）

| 项 | 行为 |
|---|---|
| 入站过滤 | 只处理 `message_type==1` 且 `message_state!=1`（生成中）；**不按 `ilink_user_id` 过滤**（1:1 里它就是主人，过滤会吞掉主人消息）；被丢的帧都打 debug 原因 |
| 文本 | `item_list[type=1]` 拼接 → `Inbound.text` |
| 语音 | 有 `voice_item.text` 就按文本；没有则下载解密 → `Attachment(kind="audio")`（`encode_type` 决定后缀） |
| 图片 | 下载解密（AES-128-ECB）→ `Attachment(kind="image")`，随 `Inbound` 交给 Agent（`mm_bridge`） |
| 文件 | 下载解密 → `Attachment(kind="file")`；保留 `file_name` / `len`，MIME 按文件名推断 |
| 视频 | 下载解密 → `Attachment(kind="video")`；保留 `video_size` 元数据 |
| 附件落地 | `deliver()`：所有附件写磁盘 `<inbox_dir>/uploads/...`；图片以 `agent://uploads/...` 传给 `push(images=...)`（`mm_bridge` 用），文本里给同一路径；文件/音频/视频只给绝对磁盘路径。Agent 启动时把 `uploads/` 投影到 VFS `/uploads`，跨重启可读 |
| 下载失败 | 单个 item 失败只回 `notice`（缺 `cryptography` 时同样降级），其余 item 继续 |
| 群聊 | `group_id` 非空 ⇒ 丢弃 + debug 日志（官方类型有字段，插件不保证支持） |
| 未知发送者 | 不在路由表 ⇒ 丢弃 + debug 日志，**不回任何消息** |
| 首启积压 | 无游标时只保存游标、丢弃积压；`replay_backlog: true` 关闭该行为 |
| 游标 | `~/.liorium/wechat/<account>/cursor.json` 原子写（临时文件 + `os.replace`）；内存按 `message_id` LRU 去重 |
| typing | 回合开始 `status:1`，`done/error` 发 `2`；每 15s 续 `1`；`typing_ticket` 按 peer 缓存 |
| 出站文本 | `outbound(kinds=("reply","error","notice"), streaming=False, max_chars=2000)`；`steps` 默认隐藏；分片各带独立 `client_id`、同一 `context_token` |
| 出站媒体 | `Outbound.attachments` 逐个上传：`getuploadurl` → AES-128-ECB → CDN → `sendmessage`；图片/视频/文件各用对应 item，语音按文件发 |
| outbox | 回合 `done` 后扫描工作区 `<workspace>/<config.outbox>/`（默认 `outbox/`），逐个发送并删除；失败的文件按 `(mtime,size)` 记下，变化后才重试 |
| 斜杠命令 | `/help` `/status` `/clear` `/compact` `/stop` 由前端本地处理，不进模型；未知 `/x` 回帮助 |
| 重试 | `sendmessage` / `getuploadurl` 非零 `ret` ⇒ 3 次指数退避；CDN 上传 4xx 立即失败、其余最多 3 次 |
| `-14` / token 失效 | 停止轮询，前端标 `needs_relogin`；每 300s 重读凭证文件，`bot_token` 变了自动恢复；不自动弹二维码 |
| 生命周期 | 启动 `notifystart`、停止 `notifystop`，幂等 |

### 8.6 凭证与命令

```
~/.liorium/wechat/<account>.json         # 0600: bot_token / ilink_bot_id / baseurl / ilink_user_id / saved_at
~/.liorium/wechat/<account>/cursor.json  # get_updates_buf
```

`<account>` 是本地别名（默认 `default`），与 `ilink_bot_id` 无关。**独立 console script**：

```bash
liorium-wechat login     --account bot1 [--base-url URL] [--force] [--no-qr]
liorium-wechat recognize --account bot1 [--timeout 120]   # 打印首条消息 wxid，不写游标
liorium-wechat status    --account bot1
liorium-wechat logout    --account bot1
```

`login` 用 `qrcode_img_content` 生成终端 ASCII 二维码（可选依赖 `qrcode`；失败或 `--no-qr`
则只打印 URL/内容）。

## 9. `liorium-gateway`

```bash
liorium-gateway [--pool PATH] [--log-level LEVEL] [--check]
```

| 项 | 行为 |
|---|---|
| 路径发现 | `--pool` > `./.liorium/pool.json` > `~/.liorium/pool.json`（复用 `profile_candidates()` 的规则） |
| `--check` | 只加载校验（`AgentPool.load`），不启动、不联网；退出码即结果 |
| 运行 | `AgentPool.load` → `start()` → 等信号 |
| 停机 | `SIGINT`/`SIGTERM` → `pool.stop()`；Windows 用 `SIGBREAK` + `KeyboardInterrupt` 兜底 |
| 退出码 | `0` 正常；`1` 配置/加载失败；`2` 启动期有 route 失败（部分可用） |
| HTTP | `GET /` 主索引（`index.password` 登录后按 conversation 展示前端登记页面）；`/healthz`、`/gateway/status`、`/gateway/mounts`；`/f/*` 前端分发器 |
| 管理面 | 没有 webhook；状态也可由嵌入方直接调 `pool.status()` |
| 日志 | `liorium.gateway` / `liorium.frontend.wechat` 命名空间；`bot_token`、`Authorization`、`context_token` 一律脱敏 |

`AgentPool.load()` 属于 `liorium.pool`，不属于 gateway：测试和别的宿主可以直接用池。

## 10. 包边界与依赖方向

| 包 | 模块 | 内容 | 依赖 |
|---|---|---|---|
| `liorium-frontend-base` | `liorium.frontend` | `Frontend` 协议、`FrontendEntry`/`FrontendSpec`、`ConversationHandle`、`Inbound`/`Outbound`/`Attachment`、桥、`resolve_frontend_entries()` | core, agent |
| `liorium-pool` | `liorium.pool` | `AgentPool`、`PoolRoute`、`PoolLimits`、`status()`、`add/remove/reload` | agent, profile, frontend, provider |
| `liorium-frontend-wechat` | `liorium.frontend_wechat` | iLink 客户端（按 account 模块级缓存 + refcount）、登录、游标、typing、媒体、`liorium-wechat` CLI | frontend, httpx |
| `liorium-gateway` | `liorium.gateway` | CLI：读 `pool.json`、起停池、信号、日志；`liorium-gateway` console script | pool |

配套改动（随实现提交）：

- 根 `pyproject.toml`：`force-include` 增加 4 个包的 `src/liorium/*`；`[dependency-groups].dev`
  增加 4 个成员包；`[project.scripts]` 增加 `liorium-gateway`、`liorium-wechat`。
- 根 README 的模块数 13 → 17，`docs/README.md` 索引加本文件与 [frontend.md](frontend.md)。
- `liorium-profile` 新增 `frontends` 字段与 `load(vars=...)`（依赖 `liorium-frontend-base`）。
- realm 侧补工厂模式（函数 `source` + 可选 `Config`/`id`/`requires`；启动期调用）。

## 11. 落地顺序

| 阶段 | 内容 | 出口 |
|---|---|---|
| P1 | `liorium-frontend-base` + `liorium-profile` 接入（`frontends`、`vars`、句柄、桥） | 单测绿；`load(vars=)` 行为符合 §4 |
| P2 | `liorium-pool` + `liorium-gateway --check` | `pool.json` 校验、启停隔离、`reload` 差量 |
| P3 | `liorium-frontend-wechat`：登录 + 文本 + 游标 + typing | 假服务端跑通文本往返；真机登录见 README 手工步骤 |
| P4 | 图片入站、分片出站、重试/脱敏 | v1 范围齐 |
| 文档 | `docs/API.md` / `EXTENDING.md` 增量、4 个 README、根 README、索引 | 与代码同提交 |

## 12. 测试矩阵

| 包 | 必测点 |
|---|---|
| `liorium-frontend-base` | 见 [frontend.md](frontend.md) §11 |
| `liorium-pool` | `pool.json`：重复 `conversation`、重复 `inbox_dir`、超 `max_sessions`、profile 不存在、变量未定义；启动隔离；`add/remove/reload` 对账表逐行；启停顺序；`status()` 形状；`PoolRoute` 不可变 |
| `liorium-frontend-wechat` | `httpx.MockTransport` 假服务端：登录状态机（含 `need_verifycode`、`expired` 刷新、`scaned_but_redirect`）；游标原子写与续传；`message_id` 去重；`-14` ⇒ `needs_relogin`；`sendmessage` 报文逐字段断言（`context_token`/`client_id`/`item_list`）；typing 起停；AES-128-ECB 固定夹具；未知发送者丢弃；首启积压丢弃；图片解密 → `Attachment` |
| `liorium-gateway` | `--check` 退出码；信号优雅停机（进程内，无网无端口） |
| 跨包 | 假模型 + 假前端：入站 → `Outbound` 回复；`create_game` 的 `emit` 只被订阅它的前端收到；同会话两前端各自收全量 |

真机微信登录只在 README 作为手工冒烟步骤，CI 不跑、不联网。

## 13. 风险

| 风险 | 应对 |
|---|---|
| 腾讯改协议/终止服务 | 客户端薄（7 端点）、协议常量集中；`channel_version` 做成配置默认值，上游升级只改一处 |
| `channel_version` 版本白名单 | 默认 `3.0.1/liorium-<version>`；启动时记录实际值，后台记 `0.0.0` 时日志告警 |
| `-14` 需重新扫码 | 标 `needs_relogin` + 凭证轮询；不自动弹二维码（人要扫） |
| 模块级客户端缓存跨池串 | 缓存键用 account 别名；测试用不同 account；`refcount` 到 0 时停轮询、关连接 |
| 微信媒体解密兼容 | 图片优先 `image_item.aeskey`，其次 `media.aes_key`；两种编码（16 字节 base64 / 32 位 hex 的 base64）都要接受 |
| Windows 信号 | `SIGBREAK` + `KeyboardInterrupt`；`stop()` 幂等 |

## 14. 决策记录

| # | 决策 | 理由 |
|---|---|---|
| P1 | 池是森林，会话间无父子 | 人格 Agent 各自是根；子代理树只在单元内部 |
| P2 | 固定路由表，未知发送者丢弃 | 人格化 Agent 只服务指定的人；不做动态发现 |
| P3 | `pool.json` 独立于 profile | 路由是森林层信息；人格 profile 可复用 |
| P4 | 不做自动淘汰 | 空闲重启只有抖动，没有收益 |
| P5 | `reload()` 差量、前端不重启 | 前端只握句柄；Agent 身份不可变 |
| P6 | `AgentPool.load()` 在 pool 模块 | 嵌入方/测试不经过 CLI |
| P7 | 无 HTTP 管理面 | 少一个端口就少一份鉴权与攻击面 |
| P8 | 自写 iLink 客户端 | 协议面小；避免第三方 SDK 的运行时耦合 |
| P9 | 登录独立 `liorium-wechat` | 一次性动作，不该混进常驻进程 |
| P10 | 首启丢弃积压 | 避免上线瞬间被历史消息轰炸；可配 `replay_backlog` |
| P11 | 媒体全量入站 + 出站媒体/outbox | 文本 / 图片 / 语音 / 文件 / 视频都落地；出站走 `getuploadurl` + CDN，非图片入站直接落盘 |
