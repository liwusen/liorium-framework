# Live 页面与 FaustBot 交互对齐（Chat-Composer / 快捷控制栏 / 气泡 / 对外 API）

> 状态：**已实现（2026-11-26）**，实现记录见 §15。目标读者：实现者。
> 参照实现：`D:/dev/faustbot/faust/frontend`（`app.js` 4410 行 + `libs/*`，Electron 透明窗口）。
> 本计划只改 Liorium 的 live 页面与其后端接口；不引入 Electron、不引入配置中心/直播控制台。

## 0. 目标

1. **逐像素复刻** FaustBot 的三件套：Chat-Composer（`#textChatBar`）、单浮动结果气泡（`#asrBubble`）、快捷控制栏（`#modelQuickController`），外加状态栏（`#statusDock`）与模型拖动。
2. 这三件套背后的一切动作都可以通过**对外 REST API** 触发（外部脚本/Stream Deck/OBS），浏览器按键与外部调用走同一条实现。
3. 支持**斜杠命令**（服务端注册表 + 补全）。
4. 同一 Gateway 上多个 Agent 各挂一个 avatar 前端时**互不干扰**：路由、浏览器存储、音色、VAD 租约全部按会话隔离。

### 非目标

- Electron 专有键：收进托盘、配置中心、直播控制台、VRM 渲染。
- UI 布局编辑模式（widget 布景台）与位置落盘到后端。
- 历史消息列表（Faust 没有；气泡只显示当前回合）。
- 视觉小说（VNG）、子代理面板、HIL 审批、灵动窗口、日志面板。
- 移动端适配（只保证 ≥1024px 桌面浏览器）。
- 把新 npm 包发到 registry（与既有三个包一致：产物进 wheel）。

## 1. 现状与差异

| 面 | FaustBot | Liorium 现状 | 处置 |
|---|---|---|---|
| Composer | `#textChatBar`：多行自适应（6 行封顶）、附件 chip（路径制）、提示三态、上下文 pill、圆形发送键、`/` 补全 | `<input>` + 一排开关按钮 | 重写（新包 `liorium-chat-ui`） |
| 消息 | 单浮动气泡，整体替换，`data-source` 三色 | 右侧 `MessageList` 聊天流 | 重写为单气泡 |
| 快捷栏 | 8 键 widget，可拖、可配置 x 偏移 | 无 | 3 键（+模型/PTT 条件键），可拖 |
| 对外 API | 无（只有后端→前端单向下发） | 无 | 新增 quick/commands/attachments/usage |
| 模型切换 | `/config` 配置中心 | 底部 `<select>` | `/model` + 快捷栏「模型」键 |
| 语音 | ASR 开关 + VAD 切句 + PTT 模式 | 麦克风/按住说话/打断/语音回复开关 | ASR 开关 + PTT（`ptt_mode`）+ 停止 |
| 背景 | 透明（桌面） | 暗色玻璃 | 亮色渐变 + `AvatarConfig.background` |

## 2. 包划分

### 2.1 新增 `packages/liorium-chat-ui`（`liorium-chat-ui@0.1.0`）

**Vue 3 组件库**（`peerDependencies: { vue: "^3.5" }`，`dependencies: { liorium-msg-render: "*" }`）。纯展示 + 事件，**不碰网络**（端点、transport、speech 控制器由宿主注入）。样式用全局 `style.css`（非 scoped），刻意保留 Faust 的 ID（`#textChatBar` 等）以保证计算样式可逐项对照；因此每个页面只挂一份实例——这与"一个页面一个 avatar"一致。

```
src/
  index.ts              # 导出组件、类型、style.css
  Composer.vue          # #textChatBar
  QuickBar.vue          # #modelQuickController
  ResultBubble.vue      # #asrBubble
  StatusDock.vue        # #statusDock
  SlashAutocomplete.vue # 补全下拉（含键盘语义）
  tokens.css            # --faust-* 令牌（照抄 Faust :root）
  style.css             # 三件套 + 状态栏样式（照抄 Faust 数值）
  drag.ts               # pointer 拖动工具（气泡/快捷栏/模型共用）
  position.ts           # 坐标约束（clamp）与 localStorage 读写
  format.ts             # 上下文 pill 数字格式化（12.3K / 128K）
```

公开 API（`<script setup lang="ts">` + `defineProps`/`defineEmits`）：

```ts
// Composer.vue
props: {
  placeholder?: string              // 默认「输入内容，/ 调用指令」
  hint?: string                     // 默认「Enter 发送 · Shift+Enter 换行」
  tone?: 'normal'|'busy'|'error'    // 提示三态（busy 蓝 / error 红，4s 由宿主置回 normal）
  sending?: boolean                 // 发送键脉冲 + disabled
  usage?: { used?: number; window?: number } | null   // pill；null → 隐藏
  maxAttachments?: number           // 默认 10，超出提示
}
emits: {
  submit: [{ text: string; attachments: AttachmentChip[] }]
  'pick-files': []                  // 宿主打开 <input type=file>
  'add-files': [File[]]             // 拖放/粘贴得到的文件
  'remove-attachment': [id: string]
  'query-commands': [q: string]     // 输入以 / 开头时 300ms 去抖后触发
  'upload-progress': [id: string, ratio: number]
}

// QuickBar.vue
props: { items: QuickItem[]; active: Record<string, boolean>; position: {x:number;y:number} }
emits: { activate: [name: string], 'drag-end': [{x,y}], 'reset-position': [] }

// ResultBubble.vue
props: { source: 'user'|'ai'|'error'; entries: MessageEntry[]; visible: boolean;
         position: {x:number;y:number} }
emits: { hide: [], 'drag-end': [{x,y}], 'reset-position': [], 'entry-toggle': [id:string, open:boolean] }

// StatusDock.vue
props: { chat: 'offline'|'online'|'streaming'; asr: 'off'|'listening'|'recording';
         tts: 'idle'|'speaking'|'error'; vadRatio?: number|null }
```

`AttachmentChip = { id, name, kind, mime, size, status: 'uploading'|'ready'|'failed' }`。
`QuickItem = { name, label, icon, title?, disabled?, holdable? }`（`holdable` 仅 PTT 键）。

组件内部仍用命令式 DOM 完成 Faust 的三件"必须命令式"的事：textarea autogrow、气泡条目 diff/补丁（`patchEntryNode`）、滚动跟随（rAF）；Vue 只负责 props → DOM 与事件转发。90% 的渲染逻辑落在 `liorium-msg-render` 的纯函数里，单测直接用 jsdom + `@vue/test-utils`。

### 2.2 `liorium-avatar-render` 增补

- `enableModelDrag({ persistKey })`：模型包围盒命中 → 拖动 → 约束（至少 60% 在画布内）；拖动期间暂停 `mouse-tracking`；松手写位置。
- `setModelScale(scale)` / `getModelScale()`：0.1–2.0；`Ctrl+wheel` 由页面绑定后调用。
- `resetModelPosition()`：双击复位到居中。
- 位置/缩放持久化由页面传入 `persistKey`（`liorium.avatar.<conv>.stage.pos` / `.stage.scale`），库本身不读 localStorage。
- 命中测试必须使用**缩放后**的包围盒（`interaction` 分级同源）。

### 2.3 `liorium-msg-render` 瘦身

删除 `MessageList.vue`、`MessageBubble.vue` 与 `tests/` 中对应断言（17 项里的列表部分）；保留并导出 `renderEntryHtml` / `patchEntryNode`（从 `bubble-utils.js` 移植）、`renderMarkdown`、`hydrateMermaid`、类型。包的 README 改为"条目渲染内核"。

### 2.4 `liorium-avatar-interact/web`

`App.vue` 保留编排职责（仍是 Vue SFC）：持有 `WebSocketTransport` / `createAvatarStage` / `createSpeechController`，把状态以 props 传给 `<Composer/>`、`<QuickBar/>`、`<ResultBubble/>`、`<StatusDock/>`，并实现 4 个 HTTP 调用（`/api/attachments`、`/api/commands`、`/api/usage`、`/api/quick`）与 localStorage 读写。
`package.json` 增加 `liorium-chat-ui: "*"`。

`liorium-chat-ui` 的构建配置：`vite build`（`@vitejs/plugin-vue`）+ `vue-tsc --noEmit` 类型检查；`devDependencies` 含 `@vue/test-utils`、`jsdom`、`vue-tsc`（与 live 页面一致）。

## 3. 视觉规范（照抄清单）

`tokens.css` 原样复制 Faust `styles.css:19-29` 的 `:root`（`--faust-panel` … `--faust-shadow`）+ `body::before/::after` 两个径向光斑。

| 元素 | 关键数值（Faust 原值，E2E 断言依据） |
|---|---|
| `#textChatBar` | `position:fixed; left:50%; bottom:28px; max-width:min(54vw,620px); min-width:320px; padding:12px 14px 10px; border-radius:20px; background:var(--faust-panel-strong)` |
| `#textChatInput` | `font-size:14px; line-height:24px; padding:4px 2px; border-radius:8px`；6 行封顶（`6*24+8`） |
| `#textChatBarFooter` | `gap:8px; min-height:34px` |
| `#textChatAttachBtn` / `#textChatSendBtn` | `34×34`，`border-radius:50%` |
| `.composer-chip` | `border-radius:999px; padding:2px 10px; font-size:12px; max-width:220px` |
| `#contextMeter` | `height:26px; padding:0 10px; border-radius:999px; font-size:11px` |
| `#modelQuickController` | `min-width:104px; padding:8px; gap:5px; border-radius:12px`；键 `min-height:42px`、`.qc-label 11px`、`.qc-icon 24px` |
| `#asrBubble` | `width:350px; padding:12px 34px 12px 14px; border-radius:16px; max-height:min(60vh,560px); z-index:2000` |
| 气泡配色 | `ai`: `linear-gradient(180deg, rgba(255,255,255,.96), rgba(238,242,247,.92))` / 文字 `#111827`；`user`: 蓝渐变 `rgba(37,99,235,.94)` / `#eff6ff`；`error`: 红渐变 / `#fff5f5` |
| `.result-bubble-main` | 正文 `20px`（`asrText` 默认），`.md-block` 段落间距见 Faust `styles.css:805-900` |
| `.thinking-card` | 折叠卡片，`<details>` + `summary` 箭头/分隔线/状态字（照抄一手感） |
| `#statusDock` | 底部左侧横排，`font-size:11px`，VAD `progress` 条 |

## 4. 后端变更（`liorium-avatar-interact`）

### 4.1 `AvatarConfig` 新字段（`extra="forbid"` 保持）

```python
background: str = ""            # CSS 颜色/渐变/url()；空 = 默认亮色渐变
ptt_mode: bool = False          # 与 Faust PTT_MODE 同义
tts_refer_wav: str = ""         # 参考音覆盖（相对路径按 profile 目录？否：按 cwd，与 speech.json 一致）
tts_prompt_text: str = ""
tts_prompt_language: str = ""
attachments_max_files: int = 10
attachments_max_bytes: int = 25 * 1024 * 1024
attachments_ttl_seconds: int = 600
```

`resolve_speech_config()` 扩展：在 provider 覆盖之后再按上述三字段覆盖 `tts.gpt_sovits.*`（空串不覆盖）。语音覆盖按 frontend 实例缓存。

### 4.2 新增 REST（都挂在 `{prefix}` 下，鉴权 `_authorize_http`）

| 方法/路径 | 语义 | 返回 |
|---|---|---|
| `POST /api/quick/{action}` | 广播 `avatar.command` 给该会话所有页面，等首个 `avatar.command_result`（3s）；无人 ack → 409 | `{"ok":true,"action":"stop","acked":1}` / `{"ok":false,"reason":"no_client"}` |
| `GET /api/commands?q=` | 斜杠补全项 | `{"items":[{name,usage,detail,insert_text,kind:"command"|"skill"}]}` |
| `GET /api/usage` | `handle.usage()` 快照 | `{model,context_tokens,context_window,compact_threshold,context_ratio,context_stale,totals}` |
| `POST /api/attachments` | multipart 上传（`file` 字段可多个） | `{"items":[{id,name,kind,mime,size}]}` |
| `POST /api/message` | 直接投递文本/附件（`/skill:` 与外部脚本用） | `{"ok":true,"message_id":...}`；空消息 400，附件缺失 410 |
| `GET /api/status` | Agent 状态 + 工具名 + 用量 | `{agent,tools,usage}` |
| `POST /api/session/clear` / `compact` | `/clear` / `/compact` 的等价 REST | `{"ok":true}` / `{"ok":bool}` |

错误码：401 无 token；403 Origin 不匹配；404 未知 action；409 无客户端 ack / 超限；410 附件过期；413 超过 `attachments_max_bytes`。

（补记：初稿只列了四个端点；为满足「每条斜杠命令都有等价 REST」，实现又加了
`message` / `status` / `session/clear` / `session/compact` 四个。）

### 4.3 quick action 集合

| action | 参数 | 执行方 | 等价斜杠命令 |
|---|---|---|---|
| `asr.toggle` / `asr.on` / `asr.off` | — | 页面（麦克风） | `/asr …` |
| `stop` | — | 页面（停播 + 中断） | `/stop` |
| `motion.random` | — | 页面 | — |
| `ptt.down` / `ptt.up` | — | 页面（仅 `ptt_mode`） | — |
| `model.set` | `{name}` | 页面（写 localStorage） | `/model` |
| `emotion.set` | `{name,intensity?}` | 页面 | `/emotion` |
| `expression.set` | `{name,hold_seconds?}` | 页面 | `/expression` |
| `motion.play` | `{name,hold_seconds?}` | 页面 | `/motion` |
| `facs.set` | `{facs,hold_seconds?}` | 页面 | `/facs` |
| `say` | `{text}` | 页面（气泡 + TTS） | `/say` |
| `md` | `{content}` | 页面（只追加条目） | `/md` |

表驱动实现：`app.py` 里 `QUICK_ACTIONS: dict[str, ActionSpec]`，`/api/quick`、WS `command`、`/api/commands` 三处共用；未知 action 404 并列出可用项。参数校验与 `realm.py` 的工具校验复用同一函数（名称存在性由页面按 capabilities 判定，服务端只校验类型）。

**广播与回执**：`AvatarFrontend` 维护 `pending_acks: dict[str, asyncio.Future]`。广播时给 `avatar.command` 帧补 `id`，注册 Future（3s 超时），等**首个** `avatar.command_result` 解析；重复/迟到的 ack 只记 debug。多页面同会话时首个 acks 即返回，其它页面的结果忽略（`acked` 计数仅用于日志）。

### 4.4 WS 协议 v1 增量

- 客户端新增：`{"type":"command","id":"c1","name":"compact","args":""}`、`user_message.attachment_ids: string[]`。
- 服务端新增：`{"type":"command_result","id":"c1","ok":true,"detail":"…"}`；`state.avatar` 增加 `ptt_mode`、`background`、`usage_max_files`、`usage_max_bytes`。
- 未知类型/字段一律忽略（现有 `asServerFrame` 行为）。

### 4.5 附件生命周期

1. `POST /api/attachments` → 写 `<home>/tmp/attachments/<conv>/<uuid>__<safe_name>`；`kind` 按 mime/扩展名判（image/audio/video/file）。
2. 返回 `id`（uuid）与元数据；页面只在 chip 上显示 `name`。
3. 发送时 `user_message.attachment_ids` → 服务端读文件 → `Attachment(kind,name,mime,data=bytes)` → `handle.deliver(Inbound(...))`。**正文不改**：`deliver` 自己会追加 `[附件] <uri>` 提示（`handle.py:106-108`），图片落 Agent VFS `/uploads/<message_id>/<name>`，其它类型落 `<inbox>/uploads/<message_id>/<name>` 并给绝对路径。页面若再拼 `[附件] 名字` 就是重复，禁止。
4. 投递成功即删文件；失败保留到 TTL。
5. 后台清理任务（`AvatarFrontend.spawn`，每 60s）删除过期文件与空目录；`on_stop` 清空该会话临时区。
6. 安全：文件名去路径分隔符与 `..`；只存文件不执行；图片不渲染到页面（chip 只显示图标）。

### 4.6 PTT 状态机

```
idle --ptt.down--> holding(开麦/旁路 VAD 切句) --ptt.up--> 判定
判定: vadFrames>0 且 hits/frames < 0.1 → 丢弃 + 状态「(已忽略)」；否则提交 ASR 段
holding 超过 120s → 强制 up（同 Faust failsafe）
ptt_mode=false → ptt.down/up 返回 {"ok":false,"reason":"ptt_disabled"}
```

由 `liorium-speech-web` 的 `pushToTalk()` 执行采集与判定（已实现同款语义），页面只负责触发与状态展示。

## 5. 斜杠命令

服务端注册表 `COMMANDS`（名称、usage、detail、是否接受参数、可补全项来源）：

| 命令 | 语义 |
|---|---|
| `/help` | 气泡列出全部命令（含等价 REST） |
| `/clear` | `handle.reset_dialog()` |
| `/compact` | `handle.compact()` |
| `/session` | 气泡显示 `/api/usage` 摘要 |
| `/status` | 气泡显示 Agent 状态 + 工具名（`handle.tool_names()`） |
| `/stop` | 等同 `quick/stop` |
| `/asr on\|off\|toggle` | 等同 `quick/asr.*` |
| `/model <名>` | 补全项来自 `/api/models`，标出当前；等同 `quick/model.set` |
| `/motion <名>` / `/expression <名>` / `/emotion <名>` | 等同对应 quick action |
| `/facs <json>` | 等同 `quick/facs.set` |
| `/say <文本>` | 气泡 + TTS |
| `/md <内容>` | 追加 Markdown 条目 |
| `/skill:<slug>` | 原样作为消息文本投递 + 系统提示（Faust 行为），补全项来自 `handle.list_vfs("/skills")`（persona 未挂 `skills` realm 时为空列表，不报错） |

补全键盘语义：`↑/↓` 移动、`Tab`/`Enter` 接受、`Esc` 关闭；`Enter` 在无高亮时发送。输入以 `/` 开头即查询 `GET /api/commands?q=`（300ms 去抖）。

## 6. 多 Agent 隔离

1. **路由**：前缀仍由 `http_prefix`（默认 `/avatar/${conversation}`）派生；pool 已禁止重复 conversation。
2. **静态校验**：`liorium-gateway --check`（以及 `--pool` 启动期）检查每个 `avatar` 前端解析后的前缀唯一，重复则报错并指出两个 persona；同时校验前缀字符集 `[A-Za-z0-9._@-]`（微信 jid 含 `@` 合法）。
3. **浏览器存储**：一律 `liorium.avatar.<conv>.<key>`（`model` / `stage.pos` / `stage.scale` / `bubble` / `quickbar`）。
4. **音色**：`tts_refer_wav` / `tts_prompt_text` / `tts_prompt_language` 每 persona；端点与密钥共享 `speech.json`。
5. **VAD**：共享单个 `VAD` Processor，按 `requirer=avatar:<conv>` 租约引用计数；页面断开即释放。
6. **TTS**：同端口并发只在日志 `warning`（不排队、不报错）；需要独立实例时用每 persona 的 `tts.gpt_sovits.port`（配置已存在）。
7. **进程模型**：`HTTP_WORKERS=1` 不变（多 worker 会让挂载表/租约/TTS 单例失效）。

## 7. 前端交互细节

### 7.1 Composer

- 自适应：`textarea` 高度 `min(scrollHeight, 6*24+8)`；超出滚动。
- 附件：`+` 键 `pickAttachments` → 浏览器 `<input type=file multiple>`；`paste`（图片/文件）、`dragover/drop` 同走 `POST /api/attachments`；chip 显示图标+文件名+`×`；上限 10 个，超出提示「附件最多 10 个」。
- 提示三态：默认 `Enter 发送 · Shift+Enter 换行`；发送中「发送中…」（蓝）；网络错误「网络错误」（红，4s 自动还原）。
- 发送键：空输入/发送中 `disabled`；发送中脉冲；`input` 事件即时同步。
- 上下文 pill：`12.3K / 128K`；`context_stale` 或未上报 → `— / 128K`；窗口未知 → 只显示已用。
- 发送中再次发送：先 `interrupt`（Faust `agentIsProcessing` 分支），再投递。

### 7.2 QuickBar

- 默认 3 键：语音识别（`active` = listening/recording）、停止、随机动作。
- `ptt_mode=true` → 追加「按住说话」（pointerdown/up + `pointercancel` + 120s failsafe）。
- 「模型」键：第 4 键，点开小列表（`/api/models`），当前项打勾。
- 拖动：按住键间空白拖动整栏；位置 `liorium.avatar.<conv>.quickbar`；双击空白复位。
- 默认位置：模型左侧居中（`left: 模型左边 - 栏宽 - 24px`，clamp 到视口）。

### 7.3 ResultBubble

- 条目类型：`text` / `md` / `reasoning` / `compact` / `tool`（与 `liorium-msg-render` 同构）；`user` 态前缀 `用户：`。
- 增量：按 `entryKey` 复用节点、`entryHash` 跳过未变项、`patchEntryNode` 就地打补丁（保留 `<details open>`）。
- 可见性：有内容才显示；`×` 隐藏后仅下一轮 `start` 重新显示；`error` 态不自动隐藏。
- 滚动：距底 <24px 才跟随；用户上滚后停止跟随；指数骑近。
- mermaid：新插入的 `.md-block` 局部水合。
- 拖动 + 双击复位，位置 `liorium.avatar.<conv>.bubble`；默认贴模型右上（clamp，宽 350）。

### 7.4 StatusDock

`聊天：离线/已连接/生成中` · `语音识别：未启动/监听中/录音中/(已忽略)` · `TTS：未合成/播放中/失败` · `VAD xx%`（`vad.enabled=false` 时不渲染该项）。

## 8. 模型拖动与缩放

- 指针命中模型包围盒（缩放后）才启动拖动；`pointermove` 用 `requestAnimationFrame` 合帧更新。
- 约束：模型包围盒至少 60% 落在画布内（`clamp`）。
- 拖动期间暂停视线跟随，松手恢复；拖动不触发 `interaction` 分级上报。
- `Ctrl+wheel` 缩放 0.1–2.0（步进 0.05），写 `stage.scale`；双击模型 = 位置复位（缩放不动）。
- 舞台 resize 时按比例重新 clamp 已持久化坐标。

## 9. 测试计划

### 9.1 Python（`packages/liorium-avatar-interact/tests`）

- `/api/quick/{action}`：三条路径（有客户端 ack / 超时无 ack / 未知 action）；Bearer 与 `?token=`；401/403。
- `/api/commands`：空查询返回全量；`/sk` 过滤出 `/skill:` 与技能项；`/model 2D` 返回模型项。
- `/api/usage`：`context_stale=true` 时 `context_ratio=None`；无 handle 时 503。
- 附件：上传→返回元数据→`user_message` 带 ids→`deliver` 收到 `Attachment`（fake handle 断言）+ 投递后临时文件删除；正文**不含**页面拼的 `[附件]`（由 `deliver` 追加 `[附件] <uri>`）；超限 413；伪造文件名 `../../x` 被清洗；TTL 清理删除文件。
- PTT：`ptt_mode=false` → 409/`ptt_disabled`；`true` → 广播 `ptt.down` 并等 ack。
- 前缀校验：两个 persona 同 `http_prefix` → `--check` 非 0 且报错含两个名字。
- 语音覆盖：`tts_refer_wav` 覆盖后 `resolve_speech_config()` 生效；空串不覆盖。

### 9.2 npm 单测（jsdom + `@vue/test-utils`）

- `liorium-chat-ui`：autogrow（6 行封顶）、chip 增删/去重、提示三态与 4s 还原、发送键三态、pill 格式化（含 `—`）、补全过滤与键盘语义、拖动 clamp、气泡 diff（补丁 vs 重建）、`data-source` 切换、`×` 后仅在 `start` 重现。
- `liorium-avatar-render`：`enableModelDrag` 命中（缩放后）、clamp、暂停/恢复视线、`resetModelPosition`、`setModelScale` 边界。
- `liorium-msg-render`：保留的条目渲染断言全部通过；列表组件相关测试删除。

### 9.3 E2E（`liorium-avatar-interact/web/e2e`，`PW_CHANNEL=msedge`）

行为：附件上传 chip → 发送 → Agent 侧收到的正文含 `[附件] <uri>`（由 `deliver` 追加）；`/` 补全 → `Tab` 采纳 → `Enter` 发送；三键各触发一次 WS `avatar.command`；PTT 按住 1s 松手 → `/asr` 请求；拖动模型 → 位置写入 localStorage；`Ctrl+wheel` → 缩放变化；双击 → 复位；`×` 隐藏 → 下一轮重现。

样式（computed style 断言）：`#textChatBar` `border-radius:20px`、`max-width` 生效、背景为 `rgba(255,255,255,0.94)`；`#asrBubble` 宽度 350px 且 `ai` 态背景渐变含 `rgba(255, 255, 255, 0.96)`；`#modelQuickController` 键高 ≥42px、label 字号 11px；`#contextMeter` 高 26px；`body` 背景非透明。

截图归档：`test-results/parity/*.png`（气泡三态、composer 空/发送中/错误、快捷栏含/不含 PTT、模型拖动后），供人工比对，不做像素 diff。

## 10. 文档与 CI

- `docs/API.md`：§15 增加 quick/commands/usage/attachments 与 PTT；§17 增加协议增量。
- `docs/design/avatar-live-speech.md`：单气泡模型、PTT 状态机、附件生命周期、多 Agent 隔离。
- `README.md` / `docs/GUIDE.md`：页面形态与命令表；`lioriumTest/README.md` 更新（`ptt_mode`、背景）。
- `packages/liorium-chat-ui/README.md`：组件 API 与"如何接到自己的宿主"。
- CI：根 `package.json` workspaces 与 `clean` 脚本加入新包；`web` job 的 typecheck/test/build 自动覆盖；wheel 仍只打包 live 页面的 `web/dist`。

## 11. 迁移与清理

删除：`web/src/App.vue` 的列表/开关布局、`web/src/style.css` 暗色主题、`MessageList.vue`、`MessageBubble.vue` 及其测试、页面里的 `收起消息`/`刷新`/`语音回复`/模型 `<select>`。
保留：`entries.ts` 归约逻辑（改为喂给单气泡）、`protocol.ts`（补类型）、`runtime.ts`、`liorium-speech-web`、`liorium-avatar-render` 主体。

## 12. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 附件走 HTTP 与 WS 时序错位（点发送时上传未完成） | 发送键在上传完成前 disabled；chip 显示上传中态 |
| `Ctrl+wheel` 与浏览器缩放冲突 | 仅在指针位于舞台内且带 `ctrlKey` 时 `preventDefault`；触控板双指捏合同样映射为缩放 |
| 单气泡丢失可回看性 | 明确非目标；`/session` 可看用量，历史在 Agent 记忆 |
| TTS 并发排队导致延迟 | 日志 warn；可给 persona 配独立 `tts.port` |
| Faust CSS 依赖 `--faust-*` 与 ui-icons sprite | `tokens.css` + 图标改为内联 SVG（与 Faust `ui-icons.css` 同形状） |
| 前缀静态校验漏掉运行时动态前端 | `--check` 覆盖静态配置；运行时挂载仍由 registry 抛错兜底 |

## 13. 默认取值（未逐条确认，按此实现）

1. TTS 常开（删「语音回复」开关）；静音用「停止」。
2. 补全键盘语义与 300ms 去抖如上；`/` 后无匹配项则显示「无匹配命令」一行。
3. 发送中再发送 = 先 `interrupt` 再投递。
4. 状态栏四项；VAD 项在 `vad.enabled=false` 时隐藏。
5. 气泡 `×` 后仅 `start` 重现；`error` 态不自动隐藏。
6. `/say` = 气泡 + 朗读；`/md` = 仅追加条目。
7. `/model` 补全标出当前模型；切换持久化到 localStorage。
8. `ptt_mode` 默认 `false`；测试环境设 `true`。
9. `liorium-chat-ui@0.1.0`，MIT，`files:[dist,README.md]`，不发 registry。
10. 只保证 ≥1024px 桌面浏览器。
11. 删除列表组件与其测试；旧控件全部移除。
12. 附件默认 10 个 / 25MB / TTL 600s，可在 `AvatarConfig` 覆盖。
13. 快捷栏默认位于模型左侧居中；气泡默认模型右上；均可拖、双击复位。
14. 快捷动作参数校验复用 realm 工具校验函数；名称合法性由页面按 capabilities 判定（服务端不缓存模型能力）。

## 14. 验收（DoD）

- [x] `liorium-chat-ui` 单测/类型检查/构建全绿，产物进入 `avatar_interact/web`。
  （30 个 vitest + `vue-tsc` + `vite build`；live 页面 build 后再拷进 Python 包）
- [x] 三件套视觉与 Faust 数值一致（§3 表逐项断言通过）。
  （E2E「样式与 Faust 数值一致」断言 `20px / 620px / rgba(255,255,255,0.94) / 350px / 16px /
  42px / 11px / 26px` 与 `ai` 渐变）
- [x] 附件端到端：浏览器选择图片 → chip → 发送 → Agent 收到 `[附件]` 与文件。
  （Python `test_attachment_upload_and_deliver` 断言 `Attachment.data` 与投递后删文件；
  真实浏览器验证上传→chip→发送→回合完成）
- [x] `/` 补全 + 全部命令可用；每条命令有等价 REST 且共用实现。
  （`commands.py` / `quick.py` 同一张表驱动 `/api/commands`、WS `command`、`/api/quick`）
- [x] quick API：Bearer 鉴权、无客户端 409、ack 回传正确。
  （`test_quick_*`：401 / 404 / 409 `no_client` / 409 `timeout` / 200 + `acked`）
- [x] PTT：`ptt_mode` 开关、静音拒绝、120s 兜底、`ptt.down/up` 外部可驱动。
  （页面 120s failsafe + 静音忽略态；`ptt_mode=false` 409 `ptt_disabled`；speech-web 的
  PTT 静音判定有既有单测）
- [x] 多 Agent：两个 avatar 同池启动，各自前缀/存储/音色独立；`--check` 能拦住同名前缀。
  （lioriumTest 的 alice/bob 同池实跑：两条挂载、两份 localStorage 命名空间、各自 quick ack；
  `test_duplicate_http_prefix_fails_at_load` 覆盖同前缀报错）
- [x] 模型拖动/缩放/双击复位在真实浏览器验证（截图归档）。
  （真实 Yumi：拖动写 `stage.pos`、`Ctrl+滚轮` 写 `stage.scale=1.05`；截图
  `D:/tmp/live2d-chat-ui.png`；E2E 另归档 `test-results/parity/*.png`）
- [x] `pytest` 全量 + `npm test` + `npm run typecheck` + E2E 全绿；文档更新完毕；旧列表组件与控件删除。

## 15. 实现记录（2026-11-26）

- 新包 `packages/liorium-chat-ui`（Vue 3 组件库，32 tests）；`liorium-msg-render` 去掉列表组件、
  改为条目渲染内核（19 tests）；`liorium-avatar-render` 增拖动/缩放（66 tests）。
- 后端：`commands.py` / `quick.py` / `attachments.py`；`AvatarConfig` 九个新字段；
  `/api/quick` `/api/commands` `/api/usage` `/api/attachments`；WS `command` / `command_result`；
  `AvatarFrontend.pending_acks` / `ws_acks` / 附件清理；pool 前缀唯一性校验。
- 页面：单浮动气泡（`start` 清空上一轮）、Composer 附件/补全/提示三态、快捷栏（含 PTT/模型）、
  状态栏、模型拖动/`Ctrl+滚轮`/双击复位、会话级 localStorage。
- 验证：full pytest **1992 passed / 7 skipped / 3 deselected**；npm **173 tests**；
  E2E **15 passed**；真实 gateway（alice+bob）浏览器实跑无 console error。
- 用户反馈修复（同日）：① 补全下拉 Teleport 到 `body`，按实际高度翻转并夹在视口内
  （之前被输入栏的 transform 当成定位容器，跑到屏幕外）；输入即命中无参命令时 Enter
  直接发送。② 发送键/附件键 SVG 换成 Faust `index.html` 的 20×20 path。③ 三件套改为
  模型绑定：输入栏腰部中心（50%/53%）、快捷栏（40%/45%，悬停模型才显示并与输入栏避让）、
  气泡头顶（50%/-108px），`onDragMove`/缩放/resize 后下一帧重排；拖动面板存的是相对
  模型偏移（`*.offset`）。
- 二次对照 Faust（同日）：状态栏改为 ASR/聊天/TTS/VAD 顺序 + 13px 图标 + 原文案
  （`聊天未连接/已连接/生成中/就绪/错误/已中断`、`未启动/监听中/录音中/(已忽略)`、`未合成/播放中/合成中/失败`），
  VAD 常驻 0%；快捷栏改中心锚点 `translate(-50%±10px,-50%) scale()`（隐藏只淡出，仍可悬停唤出）、
  ASR 键按真实运行态显示「停止识别」；Composer 不再随模型缩放、按实测高度以底边为锚
  （ResizeObserver 向上生长）；补全下拉以 textarea 底部 +4 定位、CSS 逐项照抄、失焦 200ms 收起；
  气泡按实测宽度（含 padding/border）水平居中；图标 path 全部换为 `ui-icons.js` 原值。
- 仍有意保留的差异：无 Electron 的托盘/配置/直播/布局键，以「模型」与 PTT 键替代；补全
  Enter 对无参命令直接发送（Faust 需按两次）；气泡即时跟随并夹在视口内（Faust 0.2 插值、不夹取）；
  无子代理摘要与布景台编辑器。
- 显示顺序修复（同日）：`entries` 改为按事件顺序分段（md 只并入末尾 md、reasoning 只并入
  末尾 reasoning、tool_start 永远新卡），不再用一个固定 id 把全文吸到首条；气泡滚动补上
  Faust 的 120ms「程序化滚动 grace」，否则 rAF 骑近会被自己的 scroll 事件判成用户上滚而中止；
  展开/折叠卡片抵消布局位移；用户插话时清空回合身份并强制 AI 事件 `source="ai"`，上一轮迟到
  的工具事件不会混进蓝色气泡。E2E 新增「思考/工具/正文交叉」「平滑骑近 + 上滚不抢滚动」。
- VAD 修复（同日）：真实原因是测试环境 `vad.enabled=false` 且没装 torch —— 页面只是把
  `vadRatio=null` 画成 0%。现在：① `vad` extra 增加 `torch==2.7.1 + torchaudio==2.7.1`，
  `uv.lock` 固定 CPU index（torchaudio 是 silero hubconf 的隐藏依赖）；② test personas 打开
  VAD；③ 状态栏区分「实时概率 / 关闭 / 不可用」，不再假装 0%；④ 后端 VAD 不可用时保持
  WebSocket、逐帧回 `error` 降级帧并 30s 退避（Faust 同款），客户端不再关麦；
  ⑤ `fallbackSegmentMs` 默认 0，VAD 不可用不再定时盲切（Faust 一致，只用 PTT）；
  ⑥ 客户端以服务端 `is_speech` 为准（persona 可改 threshold）；⑦ 麦克风状态上报
  录音中/识别中。真机 fake-mic 验证：VAD 0→100%、状态 监听中→录音中→识别中、静音后
  只触发 1 次 ASR。
- 判定参数核对（与 Faust）：512@16k、threshold 0.5、pre-roll 8 帧、silence 22 帧 +
  300ms 去抖、min-speech 8 帧、PTT 命中率 0.1；Faust 的 `openai_asr_energy_threshold`
  是未使用配置，**不是** RMS 能量门控。
- 实现取舍：快捷栏按键走 `POST /api/quick/*`（与外部调用同一条路），PTT 按键走本地即时路径
  （HTTP 往返会晚开麦）；舞台不订阅 transport，所有 `avatar.command` 由页面执行并回执。
