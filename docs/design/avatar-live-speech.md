# Live2D 语音交互：实现规格（2026-11-24）

本文是实现视角的**契约**：每个模块对外暴露什么、热路径上有什么不变量、哪些测试钉住它。
决策依据与范围边界见 [`../plans/2026-11-24-avatar-live-speech.md`](../plans/2026-11-24-avatar-live-speech.md)，
两份冲突时以源码为准并同时改。

```
麦克风 → VAD → ASR → Agent → 流式文本 → TTS 分块 → 顺序播放 → 口型 + 表演覆盖
                                              agent > 交互脉冲 > 引擎
```

## 1. 包与依赖方向

| 包 | 入口 | 依赖（liorium 内部） | 关键约束 |
|---|---|---|---|
| `liorium.processor` | `liorium/processor` | 无 | 不依赖 `liorium.*`；无内置 Processor |
| `liorium.speech` | `liorium/speech` | `core`、`processor` | 不 import agent / realm_base / frontend |
| `liorium.avatar_interact` | `liorium/avatar_interact` | 上面两个 + `agent`/`realm_base`/`frontend`/`vfs`/`pool` | 反向禁止：speech 不知道 avatar |
| `liorium.frontend.http` | `liorium/frontend/http` | `frontend` 契约层 | 顶层不 import fastapi（`mount_router` 内惰性） |

`tests/test_architecture.py` 的 `LIORIUM_ALLOWED` 冻结了这张表；新增 import 会让守卫变红。

## 2. Gateway：固定路由 + 动态挂载

根应用在启动期冻结，只有一个分发器：

```
GET  /healthz          {"status":"ok"}
GET  /gateway/status   pool.status() 的 JSON 形态
GET  /gateway/mounts   [{prefix, owner, retired}]
ANY  /f/*              DynamicDispatcher → 子应用
```

`HttpMountRegistry`（进程单例，`get_registry()`）：

- `mount_app(prefix, app, owner=…)` / `mount_router(prefix, router, owner=…)`：启动子应用
  lifespan（`sub.router.lifespan_context(sub)`）后提交进表；失败回滚。
- `unmount(mount)` / `unmount_owner(owner)` / `close_all()`：标记 retired → `lookup()`
  立刻不再命中 → 等在途计数归零（`drain_timeout` 默认 5s，超时记 warning）→ 退出 lifespan
  （只一次）→ 删表项。
- `snapshot()` 返回 `MappingProxyType`；请求热路径零锁。
- `lookup(path)`：**最长前缀 + 段边界**匹配（`/avatar/a` 命中 `/avatar/a/api/models`，
  不命中 `/avatar/ab`）。
- 跨线程：`bind_loop(loop)` 登记 uvicorn 的 loop 后，其它线程用
  `run_coroutine_threadsafe` 投递；未登记时抛 `RuntimeError`，消息指路 `bind_loop`。
- 前缀规则：`/` 开头、非空、无尾斜杠、无 `..` 段；同前缀同时只允许一个挂载（冲突消息带
  占位者 owner）。

分发器改写：`path` 去掉前缀（空则 `/`），`root_path` 追加前缀；未命中返回
`404 {"detail": "not found"}`。

reload 语义（`AgentPool._reconcile_frontends` 先停旧再起新）：旧前端 `on_stop` 主动关
WS → `unmount_owner` 排空 → 新前端 `mount_router`。同前缀有极短的 404 窗口，其它前缀无感；
根监听不重启。测试：`packages/liorium-frontend-base/tests/test_http_mounts.py`、
`packages/liorium-gateway/tests/test_http_host.py`。

## 3. `liorium.processor`

```python
class Processor:
    NAME: ClassVar[str]
    DATA_DIR: ClassVar[str | Path | None] = None   # 覆盖 <data_root>/processors/<NAME>
    SETUP_VERSION = "1"
    SETUP_TIMEOUT = 1800.0; START_TIMEOUT = 300.0; STOP_TIMEOUT = 15.0
    INVOKE_TIMEOUT: float | None = None
    LOG_BUFFER = 500
    def setup(ctx) -> None / def start(ctx) / def invoke(ctx, data) / def stop(ctx)
    def setup_fingerprint(config: dict) -> str
```

- 注册：`register_processor(cls, name=None, *, owner=…)`；调用：
  `invoke_processor(name, data, requirer=…, config=…)`（借 lease → 等就绪 → invoke → 归还）
  或自己 `require(...)` 做长生命周期调用。
- 数据目录默认 `$LIORIUM_HOME/data/processors/<NAME>`；环境变量
  `LIORIUM_PROCESSOR_DATA` / `_PRUNE_INTERVAL` / `_IDLE_TIMEOUT` / `_WORKER_CWD`。
- worker 由 `sys.executable <package>/worker.py` 拉起，源码布局与安装布局都能 import。
- 错误层级：`ProcessorNotFoundError` / `Start` / `NotReady` / `Timeout` / `Crashed(exit_code)`
  / `ConfigMismatch` / `Invoke(error_type, traceback)` / `Lease` / `Frame`。
- **没有任何内置 Processor**；`handle("VAD")` 在未注册时抛 `ProcessorNotFoundError`。

## 4. `liorium.speech`

配置文件 `~/.liorium/speech.json`（0600，`config_path()` 可被 `LIORIUM_SPEECH_CONFIG`
覆盖），字段与默认值见 `config.py`；密钥在 `masked_view()` / CLI 输出里打码。

| 能力 | provider | 运行位置 |
|---|---|---|
| TTS | `gpt-sovits`（外部服务）、`edge`、`openai` 兼容、`mimo`、`deepseek`、`faustbot_cloud` | 主进程 |
| ASR | `funasr` / `whisper`（Processor `ASR`，子进程内直接加载模型）、`openai`、`mimo`、`deepseek`、`faustbot_cloud` | 主进程 / 子进程 |
| VAD | 不在这里：`liorium.avatar_interact.vad.VadProcessor`（`NAME="VAD"`） | 子进程 |

```python
from liorium.speech import load_config, synthesize, transcribe

cfg = load_config()
audio, mime = await synthesize("你好", config=cfg)
transcript = await transcribe(audio, filename="a.wav", mime="audio/wav", config=cfg)
```

错误：`SpeechConfigError` / `SpeechNetworkError` / `SpeechRateLimitError`（429 重试耗尽）
/ `SpeechUnavailableError`（可选依赖未装或服务未跑），统一继承 `SpeechError`。

GPT-SoVITS：`service.py` 管进程（端口已监听则复用；只杀自己拉起的），`installer.py`
负责下载/解压/校验/升级（备份 + 回滚 + zip-slip 防护 + 取消），`cli.py` 暴露
`gpt-sovits status|install|upgrade|verify|remove` 与 `tts start|stop|status`。
非 Windows 上 `install` 明确报错。

启动命令固定为 `runtime/python.exe api.py -p <port> -d <device> [--bind_addr 127.0.0.1]`；
**V5 安装必须再带 `-s <s2Gv5{sovits,dev}.pth> -g <s1v3.ckpt>`**——`api.py` 不给权重会回落到
包内默认权重（服务能起来，但底模/音色不对）。旧版安装保持包内默认。
参考音每次合成前用 `POST /change_refer` 设置（相对路径按 `speech.json` 所在目录解析）。

CLI：`liorium-speech config show|set`、`doctor [--json]`；退出码 0 成功 / 1 配置错误 /
2 运行时失败 / 3 内部异常。

## 5. `liorium.avatar_interact.realm`

`AvatarRealm`：`id="avatar"`、`state_scope="agent"`、`instance_scope="agent"`。

六个工具（名字/参数/返回 JSON 与 FaustBot 一致）：`listAvatarCapabilities`、
`setAvatarEmotion(emotion, intensity=0.6)`、`setAvatarExpression(name, hold_seconds=3.0)`、
`playAvatarMotion(name, hold_seconds=None)`、`setAvatarParameters(facs, hold_seconds=3.0)`、
`clearAvatarPerformance(scope="all")`。

- 能力缓存：实例级；120s 过期；缺失/过期时 `ctx.emit("avatar.request_capabilities")`
  （5s 节流）；未知 FACS 键忽略并回显 `unknown_facs_keys`。
- 命令：`ctx.emit("avatar.command", {"command": "AVATAR_*", "payload": {...}})`。
- 交互：ring buffer 50、服务端时钟、TTL 120s、`_summarize` 合并同名（`…（×N）`）。
  - light（`tap` / `hover`）：`ctx.inject("（刚才用户与你互动：…）", source="avatar.interaction")`；
  - heavy（`multi_tap` / `long_press` / `stroke`）：有回合时先
    `ctx.interrupt("avatar_interaction")`，再 `ctx.push(..., bucket="major", origin="avatar")`。
- VFS（只读、不参与搜索）：`avatar://capabilities.json`、`avatar://interactions.json`；
- 使用说明：`agent://docs/avatar/README.md`。
- 宿主消息：`on_message` 认 `avatar.report_capabilities` / `avatar.interaction` /
  `avatar.get_state`；未知动作抛 `RealmError`。

## 6. `VadProcessor`

`NAME="VAD"`；silero-vad；512 samples @ 16 kHz，threshold 默认 0.5（`config["threshold"]`）。
`invoke({"audio": bytes})` → `{"probability": float, "is_speech": bool}`。模型缓存位于
Manager 传入的 `<ProcessorData>/VAD/setups/<fingerprint>/`（`ctx.data_dir`）；
`VadProcessor.DATA_DIR` / `LIORIUM_PROCESSOR_DATA` 可重定位 ProcessorData 根，
运行期 `threshold` 不参与 setup 指纹。缺 torch/torchaudio 时 `setup`/`start` 抛带
`pip install 'liorium[vad]'` 的可操作错误；WS 连接保持并回降级帧，30s 退避重试。

## 7. `AvatarFrontend`

配置（`extra="forbid"`）：`http_prefix="/avatar/${conversation}"`、`public_url`、`token`、
`models_dir`、`default_model`、`cubism_core_path`、`tts_provider`、`asr_provider`、
`vad={enabled,threshold}`、`max_message_bytes=65536`、`allowed_origins=[]`、
`background`、`ptt_mode`、`tts_refer_wav` / `tts_prompt_text` / `tts_prompt_language`、
`attachments_max_files=10`、`attachments_max_bytes=25MiB`、`attachments_ttl_seconds=600`。

`tts_provider` / `asr_provider` 非空时覆盖 `speech.json` 里的 provider 选择（首次用时解析并缓存，
只改"用哪个 provider"，端点/密钥仍来自同一份配置）；空串表示跟随 `speech.json`。
`tts_refer_wav` 等三个字段在 provider 覆盖之后再覆盖 `tts.gpt_sovits.*`（同样空串不覆盖），
用于一条 Gateway 上每个 Agent 各用一套音色。

生命周期：token → `register_vad_processor()` → `mount_router(prefix, router, owner="avatar:<conversation>")`
→ `spawn(事件泵)`（`handle.events()` → WS `turn` 帧）→ `spawn(realm 泵)`
（`handle.outbound(sources=("realm",), kinds=("realm",), realms=("avatar",))` → `avatar.command`
/ `avatar.request_capabilities` / `avatar.state`）。`on_stop`：通知客户端 → close → `unmount_owner`。

| 路由 | 认证 | 说明 |
|---|---|---|
| `GET /` | `?token=` 或 cookie | 成功时 `Set-Cookie: liorium_avatar_token`；缺构建产物时返回构建指引 |
| `GET /assets/*` | cookie | 页面静态资源 |
| `GET /models/*` | token | `resolve()` 后必须在 `models_dir` 内（拒绝 `..`/绝对路径/符号链接越界） |
| `GET /api/models` | token | `*.model3.json` 相对路径 + `default` |
| `POST /api/quick/{action}` | token | 广播 `avatar.command`（带 `id`）等首个 `avatar.command_result`（3s）；无客户端/超时 409，未知 action 404，PTT 未开启 409 `ptt_disabled` |
| `GET /api/commands?q=` | token | 斜杠补全项（命令 + 技能 + 模型）；技能来自 `handle.list_vfs("/skills")` |
| `GET /api/usage` | token | `UsageSnapshot` + `context_ratio`；无会话 503 |
| `POST /api/attachments` | token | multipart `file`（可多个）→ 暂存 `<tmp>/attachments/<conv>/<uuid>__<name>` |
| `POST /api/message` | token | `{text, attachment_ids?, message_id?}` → 与 WS `user_message` 同一条投递路径 |
| `GET /api/status` | token | `{agent, tools, usage}` |
| `POST /api/session/clear` / `POST /api/session/compact` | token | 服务端会话命令（对应 `/clear` / `/compact`） |
| `GET /api/cubism-core` | token | 配置了本地 Core 才 200（`application/javascript`），否则 404 |
| `GET /healthz` | 无 | `{"status":"ok"}` |
| `WS /ws` | token/Origin | 协议 v1 |
| `POST /tts` | token | `{text, lang}` → 音频 bytes（provider 的 mime）；`SpeechError` → 502 |
| `POST /asr` | token | multipart `file` → `{status, text}` |
| `WS /vad` | token | 每连接借一个 VAD lease；帧必须 2048 bytes（float32×512），否则 close 1003 |

认证矩阵：token 来自 cookie / `Authorization: Bearer` / `?token=`，`compare_digest` 比较；
`allowed_origins` 非空按其白名单，为空只接受同源；无 `Origin`（非浏览器）放行。

页面地址 = `public_url`（配置了就用它）或
`http(s)://<host>:<port>` + `registry.public_root`（gateway 是 `/f`）+ `http_prefix` + `/?token=…`。
`public_root` 由宿主在 mount 时设置；少了它会把地址打到根应用（`/avatar/...` 而不是
`/f/avatar/...`）。挂载根没有尾斜杠时，分发器用 307 补上（否则页面的相对资源会解析到上一层）。

## 8. 协议 v1

每个连接首帧必须 `{"type":"hello","version":1,"client":"web"}`，否则 close 1002。

客户端 → 服务端：`user_message{id,text,attachment_ids?}`、`command{id,name,args}`、`interrupt`、
`reset_dialog`、`avatar.capabilities{capabilities}`、`avatar.interaction{interaction}`、
`avatar.command_result{id,ok,detail}`。

服务端 → 客户端：`state{agent,models,avatar{cubism_core_url,ptt_mode,background,attachments_*}}`、
`turn{event}`（原样携带 14 类 Liorium 事件）、`avatar.command{id?,command,payload}`、
`avatar.request_capabilities`、`avatar.state`、`command_result{id,ok,detail}`、`notice{text}`。
文本帧超过 `max_message_bytes` → close 1009。

WS `command` 的执行在页面侧（服务端不能阻塞收帧循环等回执）：服务端广播带 `id` 的
`avatar.command` 并登记 `ws_acks`，页面执行后回 `avatar.command_result`，服务端再用**原请求 id**
补发 `command_result`。REST `/api/quick` 用 `pending_acks` + 3s `wait_for`，首个 ack 生效。

## 9. 浏览器端四个 npm 库

| 包 | 入口 | 说明 |
|---|---|---|
| `liorium-avatar-render` | `.`（自包含 pixi/soullink）与 `./peer`（全部 external） | `AvatarStage` / `createAvatarStage` / `Live2DAdapter` / `WebSocketTransport` / `createPerformanceLayer`；舞台带模型包围盒、拖动（60% 可见约束 + 持久化）、`Ctrl+滚轮` 缩放 0.1–2.0、双击复位 |
| `liorium-chat-ui` | `.` + `./style.css` | Vue 3：`Composer` / `QuickBar` / `ResultBubble` / `StatusDock` / `SlashAutocomplete`；Faust 同款 ID 与数值，纯展示 + 事件，不碰网络 |
| `liorium-speech-web` | `.` | `TtsSplitter`、`createTtsQueue`、`createMicCapture`、`createAudioPlayer`、`createSpeechController`、`useSpeech` |
| `liorium-msg-render` | `.` + `./style.css` | 条目渲染内核：`renderEntryHtml` / `renderEntriesHtml` / `patchEntryNode` / `entryKey` / `entryHash`；无 Vue 组件 |

`liorium-avatar-render` 的构建期补丁：`pixi-live2d-display@0.5.0-beta` 的
`Cubism4InternalModel.updateWebGLContext` 里两行 `_clippingManager` 赋值必须被
`if (this.renderer._clippingManager)` 包住；模式不匹配直接构建失败（不允许静默丢补丁）。

Cubism Core 与模型不随包分发；Core 默认官方 CDN，`cubism_core_path` 可服务本地文件。

profile：优先 `<模型目录>/soullink.profile.json`（`@soullink-emotion/profile-generator` 的
约定文件名，FaustBot 模型目录里就是这个），兼容早期的 `<model>.soullink-profile.json`；
都没有时用 `deriveFallbackProfile` + 标准映射（能力上报里 `profile_source=fallback`）。

## 10. 默认 live 页面

`packages/liorium-avatar-interact/web/`（Vite + Vue 3），构建产物复制到
`src/liorium/avatar_interact/web/` 作为 Python 包数据。组合方式：

1. `WebSocketTransport(<prefix>/ws?token=…)` 一条连接；舞台**不订阅** transport，
   所有 `avatar.command` 由页面执行并回 `command_result`（页面向 WS 发
   `avatar.capabilities` / `avatar.interaction`）；
2. `createSpeechController` 用相对端点（`tts` / `asr` / `vad`），麦克风 →
   VAD → ASR → `user_message`（`onUserText`）；
3. 回合 `delta` 先过 `speech.feed()`（剥动作 token、分块合成），可见文本进**单个浮动气泡**；
   `done|interrupted|error` 调 `endTurn()`；
4. `onChunkStart({motions})` → 舞台动作/表情 cue；`onAnalyser` → 舞台口型；
5. 「停止」= `speech.abort()` + WS `interrupt`；快捷栏按键走 `POST /api/quick/<action>`
   （服务端广播回来再执行），PTT 键走本地即时路径（HTTP 往返会晚开麦）。

布局（Faust 的 widget 绑定）：**输入栏**锚在模型宽 50% / 高 53% 的腰部中心
（`translate(-50%,-50%)`，随模型拖动/缩放重排，但自身不缩放），以 100px 默认高度的
**底边**为锚，多行/附件长高时只向上生长（`ResizeObserver` 触发重排）；**快捷栏**锚在
宽 40% / 高 45%，中心锚点、随模型缩放（0.72–1.2），隐藏时透明度 0 并左移 10px，只在
悬停模型/快捷栏（或拖动模型、按住 PTT）时显示，并与输入栏做几何避让；**气泡**锚在模型
顶部中心上方 108px，按实测宽度水平居中，垂直触顶夹取；**状态栏**固定在右上角，四项
「语音识别 / 聊天 / TTS / VAD」带图标；VAD 显示实时概率，关闭/不可用时显示「关闭/不可用」
而不是伪装 0%。模型拖动/`Ctrl+滚轮` 后三件套在下一帧重排（`onDragMove` + `layoutFloating`）。
拖动输入栏/快捷栏/气泡产生的是**相对模型的偏移**，持久化到
`liorium.avatar.<conv>.{quickbar,bubble}.offset`。

VAD → ASR 的判定与 Faust 相同：512 samples @16k 一帧；概率阈值 0.5（服务端 `is_speech`
优先，便于按 persona 调 threshold）；语音开始保留 8 帧 pre-roll（≈256ms）；连续静音
22 帧（≈704ms）+300ms 去抖后才上传；最短语音 8 帧（≈256ms）；PTT 旁路 VAD，松手即传，
仅在收到真实 VAD 帧且命中率 <10% 时忽略。**没有**用 RMS 能量阈值决定是否 ASR——Faust
的 `openai_asr_energy_threshold` 只是历史配置，前端未使用。VAD 不可用时两端都保持
WebSocket、逐帧回 `error` 降级帧并 30s 退避重试；Liorium 默认不再定时盲切
（`fallbackSegmentMs=0`，仅显式配置才启用）。

补全下拉以 textarea 的底部 +4px 定位（Faust 的 `rect.bottom + 4`），Teleport 到 `body`
避免被输入栏的 transform 当成定位容器；按实际高度上下翻转并夹在视口内，失焦 200ms 收起；
发送键与附件键的图标 path 与 Faust `index.html` 一致。状态文案也按 Faust：
`聊天未连接 / 已连接 / 生成中 / 就绪 / 错误 / 已中断`、`未启动 / 监听中 / 录音中 / 识别中 / (已忽略)`、
`未合成 / 播放中 / 合成中 / 失败`。

单气泡模型：`start` 清空并隐藏、`user_message` 显示 `用户：…`、`error` 切红色、
`×` 隐藏后下一轮首个思考/正文/工具到达时重现；条目由 `liorium-msg-render` 的
key/hash 增量补丁，`<details>` 展开状态保留。

条目按事件顺序分段：`delta` 只并入末尾的 md，`reasoning_delta` 只并入末尾的 thinking，
`tool_start` 永远追加新卡（`tool_result` 回填同 `call_id`）。因此模型实际产生的
「思考 → 工具 → 正文 → 再思考 → 正文」会原样交叉显示，不再把所有正文固定在首条。
`done` 统一清 pending。

气泡滚动复刻 Faust：距底 ≤24px 才算贴底并用 rAF 指数骑近（0.25/帧、最小 1px、0.5px
吸附）；程序化滚动后 120ms 内忽略 scroll 事件（否则跟随动画会被自己中止）；用户
滚轮/触控/按键立即取消跟随，上滚后新内容不再抢视口；展开/折叠卡片时抵消布局位移。
用户插话时清空当前回合身份：上一轮迟到的 delta/工具事件被丢弃，且任何 AI 事件都会把
气泡切回 `source="ai"`，不会混进蓝色用户气泡。

附件：`+` / 粘贴 / 拖放 → `POST /api/attachments` → chip（上传中/就绪/失败）→ 发送时
`user_message.attachment_ids`；服务端投递成功后删暂存文件。发送键在上传完成前 disabled。

多 Agent 隔离：`http_prefix` 在 `AgentPool.load` 阶段校验唯一（重复/非法字符直接失败）；
浏览器存储一律 `liorium.avatar.<conversation>.<key>`；音色按 persona 覆盖；
VAD 共享单个 Processor，按 `avatar:<conv>` 租约引用计数；`HTTP_WORKERS=1` 不变。

缺失模型时页面照常工作（消息、输入、TTS 都可用），只在舞台位置提示放置模型。
浏览器 E2E 用注入的假 WebSocket + 路由拦截覆盖协议、样式数值与降级（不依赖模型与 Core）。
