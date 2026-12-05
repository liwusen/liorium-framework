# Live2D 语音交互迁移到 Liorium（2026-11-24）

> 来源：faust 的 `backend/default_plugins/avatar-performance`、`frontend/libs/soullink/*`、
> `frontend/libs/{audio-playback,tts-splitter,model-motion,asr-bubble,bubble-utils}.js`、
> `backend/asr_api_v2.py`、`backend/download_tts.py`、`backend/faust_backend/processors/*`、
> `backend/faust_backend/services/*`、`backend/faust_backend/speech/*`。
> 本文件记录已确认的设计决策；实现以源码为准，冲突时两边同时改。

## 1. 目标与边界

目标：在 Liorium 上复刻 FaustBot 的 Live2D 对话体验：

```
麦克风 → VAD → ASR → Liorium Agent → 流式文本
      → TtsSplitter 分块 → 并发 TTS → 顺序播放
      → 口型 + 表演覆盖（agent > 交互脉冲 > 引擎）
```

包含：

- avatar performance：六个 agent 工具、能力上报、交互分级、原生表情/动作、FACS 参数层、
  `<{Motion}>` / `<{EXPRESSION:Name}>` 文本 token。
- Live2D 渲染与 soullink 表演引擎：呼吸、眨眼、idle、口型、情绪 VAD、原生动画仲裁。
- VAD、FunASR/Whisper、GPT-SoVITS、Edge/OpenAI/MiMo/FaustBot Cloud 的 TTS/ASR。
- 默认 live Web 页面：聊天气泡、文字输入、麦克风、PTT、打断、TTS、模型切换。

不包含：

- Electron 桌面壳（窗口拖拽、点击穿透、缩放持久化、配置器、系统托盘）。
- VRM / 图片 avatar 的具体实现（只保留 `AvatarAdapter` 接口）。
- OCR / OmniJev / Minecraft / funasr+torch 安装器。
- Nimble 的改造（Nimble 继续用自己的 aiohttp hub，不接 gateway Router）。
- 云端服务本身的实现（只做客户端协议）。

## 2. 包与依赖图

```mermaid
graph TD
  core["liorium-core"]
  proc["liorium-processor<br/>processor 框架，无内置"]
  speech["liorium-speech<br/>TTS/ASR 统一接口 + GPT-SoVITS 管理"]
  avatar["liorium-avatar-interact<br/>Realm + Frontend + VAD"]
  agent["liorium-agent / realm-base / frontend-base / vfs"]

  core --> proc
  core --> speech
  proc --> speech
  speech --> avatar
  agent --> avatar

  render["npm liorium-avatar-render"]
  speechweb["npm liorium-speech-web"]
  msg["npm liorium-msg-render"]
  web["web/ 默认 live 页面"]
  render --> web
  speechweb --> web
  msg --> web
```

| 包 | 类型 | 模块/入口 | 依赖 | 发布 |
|---|---|---|---|---|
| `liorium-processor` | Python | `liorium.processor` | 标准库 + `psutil` | 随根 wheel |
| `liorium-speech` | Python | `liorium.speech` | `liorium-core`、`liorium-processor`、`py7zr`/HTTP/音频库 | 随根 wheel |
| `liorium-avatar-interact` | Python | `liorium.avatar_interact` | `liorium-speech`、agent/realm/frontend/vfs、`fastapi`、`torch`、`numpy` | 随根 wheel |
| `liorium-avatar-render` | npm | ESM + `peer` 子路径 | Vue peer；自包含 PIXI/soullink | npm |
| `liorium-speech-web` | npm | ESM + Vue composable | Vue peer | npm |
| `liorium-msg-render` | npm | ESM + Vue 组件 | Vue peer；marked/DOMPurify | npm |

依赖方向硬约束：

- `liorium-speech` **不** import `liorium.agent` / `liorium.realm_base` / `liorium.frontend`。
- `liorium-avatar-interact` 依赖 `liorium-speech`；反向禁止。
- `liorium-processor` 不 import 任何 `liorium.*`（保持可单独使用）；`liorium-speech` 可以用它。
- npm 三库互不依赖；`web/` 组合三库。

## 3. Gateway FastAPI Router 扩展（方案 A1）

### 3.1 结论

Gateway 变成 FastAPI/uvicorn 宿主。根应用启动期冻结，只装固定路由 + 一个常驻 ASGI 分发器；
前端把自己的 `APIRouter` 包成独立 FastAPI 子应用，注册到 process-level mount registry。
reload 只换表项，不重启监听；旧子应用在途请求排空后关闭 lifespan。

不是 monkey-patch FastAPI，也不运行期改 `app.router.routes`。依赖的是标准 ASGI 可调用契约
和 Starlette `Mount`。

### 3.2 新 API：`liorium.frontend.http`

放在 `liorium-frontend-base`，不 import FastAPI/gateway（`mount_router` 内部惰性 import）：

```python
ASGIApp = Callable[[dict, Callable, Callable], Awaitable[None]]

@dataclass(frozen=True)
class HttpMount:
    prefix: str
    app: ASGIApp
    owner: str

class HttpMountRegistry:
    async def mount_app(self, prefix: str, app: ASGIApp, *, owner: str) -> HttpMount: ...
    async def mount_router(self, prefix: str, router: Any, *, owner: str) -> HttpMount: ...
    async def unmount(self, mount: HttpMount) -> None: ...
    async def unmount_owner(self, owner: str) -> None: ...
    def snapshot(self) -> Mapping[str, HttpMount]: ...  # 热路径只读
```

规则：

- `prefix` 必须 `/` 开头、无尾斜杠、无 `..`；同一前缀同一时刻只能一个挂载。
- `owner` 建议 `f"{frontend.id}:{conversation}"`；`unmount_owner` 清掉该前端全部挂载。
- 写入用一把短锁做 copy-on-write；请求只读当前不可变快照，热路径无锁。
- `mount_app` 是 `async`：启动子应用 lifespan、等待 ready。若从别的线程调用，用
  `run_coroutine_threadsafe` 投到 gateway loop；禁止直接在非 loop 线程创建 lifespan 任务。
- 子应用 lifespan 由挂载器显式驱动：`sub.router.lifespan_context(sub)`；不依赖根 app lifespan。

### 3.3 分发器

```python
class DynamicDispatcher:
    async def __call__(self, scope, receive, send):
        mount = registry.lookup(scope["path"])
        if mount is None:
            return await self._not_found(scope, receive, send)
        await mount.enter()          # 在途计数 +1，纯同步
        try:
            scope = rewrite(scope, mount.prefix)  # path/root_path 改写
            await mount.app(scope, receive, send)
        finally:
            await mount.exit()       # 计数 -1；retired 且为 0 时触发 drain
```

根应用：

```python
app = FastAPI(lifespan=gateway_lifespan)
app.add_api_route("/healthz", ...)
app.add_api_route("/gateway/status", ...)
app.add_api_route("/gateway/mounts", ...)
app.mount("/f", DynamicDispatcher(registry))
```

`gateway_lifespan`：`await pool.start()` → yield → `await host.stop()` → `await pool.stop()`。
前端在 `pool.start()` 的 `on_start` 里注册路由；此时根 app 已在服务，分发器查表即可。

### 3.4 reload 语义

`AgentPool._reconcile_frontends` 当前「先停旧、再起新」：

1. 旧前端 `on_stop` → `unmount_owner`：标记 retired，等在途请求归零，退出子应用 lifespan。
   前端 `on_stop` 先主动关闭自己的 WS/长连接；registry 再给一个 drain 上限（默认 5s），
   超时就取消剩余任务并记 warning，避免一个挂死的 WS 拖住 reload。
2. 新前端 `on_start` → 注册新子应用。

同前缀有极短 404 窗口；其它前缀完全无感，根监听不重启。若未来要零窗口，再加
`replace=True` 并调整 pool 对账顺序（本次不做）。

### 3.5 Gateway CLI 与依赖

- `liorium-gateway` 新增 `--host`、`--port`、`--no-http`；`--check` 保持不启动。
- `workers` 固定 1：pool/Agent/registry 都是进程内单例，多 worker 会重复起森林。
- 依赖：`fastapi`、`uvicorn` 进入 gateway 必需依赖（用户已确认 required）；根 wheel 同步加入
  基础依赖，保证 `pip install liorium` 后 gateway 带 HTTP。
- Nimble：不改。它的 aiohttp 端口与 token 继续独立运行；`/f` 分发器不会碰它。

### 3.6 验收

- 两个前端同时挂载，路由互不串；未注册前缀 404。
- 动态挂载/卸载不重启 uvicorn；HTTP 与 WebSocket 都走分发器。
- 卸载时等待在途请求；子应用 lifespan shutdown 只跑一次。
- 跨线程注册报错信息明确，线程安全测试通过。
- Nimble 的测试与行为不变。

## 4. Python：`liorium-processor`

### 4.1 内容

从 faust `backend/faust_backend/processors/` 原样迁移：

- `base.py`（`Processor`、`ProcessorContext`、setup marker、data dir）
- `manager.py`（`ProcessorManager`、`ProcessorHandle`、`ProcessorLease`、prune）
- `worker.py`（子进程入口、握手、setup/start/invoke/stop）
- `protocol.py`（TCP + pickle 帧）
- `registry.py`、`plugin_api.py`、`errors.py`
- `__init__.py` 的惰性导出

**不包含任何内置 Processor**：不复制 `builtin/vad.py`、`builtin/ocr.py`、`builtin/omnijev.py`，
`manager.py` 也不再 import `builtin`。

### 4.2 适配

- 去掉 `faust_backend.core.config` / `core.log` / `core.frontend.api`：
  - 新增 `liorium.processor.settings`：`data_root`（默认 `$LIORIUM_HOME/data`）、
    `prune_interval`、`idle_timeout`；环境变量 `LIORIUM_PROCESSOR_DATA`、
    `LIORIUM_PROCESSOR_PRUNE_INTERVAL`、`LIORIUM_PROCESSOR_IDLE_TIMEOUT`。
  - 日志用标准库 `logging.getLogger("liorium.processor.*")`；不依赖 `liorium-core`。
  - `_main_loop_hint` 删除；`bind_loop()` 未登记时退回「首次调用者所在 loop」。
- worker 启动用 `sys.executable <package>/worker.py`；`cwd` 用 `settings.worker_cwd`（默认
  `Path.cwd()`）。worker 自己把包根加入 `sys.path`，兼容源码运行与安装后运行。
- `register_processor` / `register_plugin_processors` 保留；外部包在 import 时显式注册。
- 许可证：从 GPL 改为 MIT（作者授权），文件头加迁移说明；仓库 `NOTICE` 记录来源与授权。

### 4.3 验收

- 移植 faust 的 processor 测试（去掉 OCR/OmniJev 分支）：生命周期、引用计数、lease、
  超时、崩溃、prune、日志、配置指纹、握手 token、非法帧。
- 空注册表启动正常；`handle("VAD")` 在未注册时抛 `ProcessorNotFoundError`。
- 子进程 worker 在源码与安装两种布局下都能 import。

## 5. Python：`liorium-speech`

### 5.1 独立性

不 import `liorium.agent` / `realm_base` / `frontend`。只依赖 `liorium-core`（日志/版本等）与
`liorium-processor`。

### 5.2 配置

`~/.liorium/speech.json`（0600），环境变量覆盖：

```jsonc
{
  "tts": {
    "provider": "gpt-sovits",
    "gpt_sovits": {
      "root": "~/.liorium/components/tts-hub/GPT-SoVITS-v5-...",
      "variant": "standard",
      "model": "v5turbo",
      "port": 5000,
      "device": "cuda",
      "refer_wav": "",
      "prompt_text": "",
      "prompt_language": "zh",
      "auto_start": true
    },
    "edge": { "voice": "zh-CN-XiaoxiaoNeural", "rate": "0%", "pitch": "0%" },
    "openai": { "base_url": "https://api.openai.com/v1", "api_key": "", "model": "gpt-4o-mini-tts", "voice": "alloy", "format": "mp3" },
    "mimo": { "api_key": "", "model": "mimo-v2.5-tts", "voice": "", "format": "wav", "refer_wav": "" },
    "faustbot_cloud": { "base_url": "", "service_key": "" }
  },
  "asr": {
    "provider": "funasr",
    "funasr": { "model": "FunAudioLLM/Fun-ASR-Nano-2512", "device": "auto" },
    "whisper": { "model": "small", "device": "auto", "language": "", "initial_prompt": "" },
    "openai": { "base_url": "https://api.openai.com/v1", "api_key": "", "model": "whisper-1" },
    "mimo": { "api_key": "", "model": "mimo-v2.5-asr", "language": "auto" },
    "faustbot_cloud": { "base_url": "", "service_key": "" }
  }
}
```

CLI：`liorium-speech config show|set`、`doctor`；密钥打码输出。

### 5.3 provider 接口

```python
class TTSProvider(Protocol):
    name: str
    async def synthesize(self, text: str, lang: str | None = None) -> AudioResult: ...

class ASRProvider(Protocol):
    name: str
    async def transcribe(self, audio: bytes, *, filename: str, mime: str) -> Transcript: ...
```

`AudioResult = (bytes, mime)`；`Transcript = {text, language?, raw?}`。统一错误类型
`SpeechError`，区分配置错误、网络错误、限流（429 重试）。

### 5.4 TTS

- **GPT-SoVITS**：外部服务，不是 Processor。
  - 安装发现：V5 / v5-incomplete / legacy；standard / nvidia50；V5 turbo/dev 权重。
  - 服务管理：端口已监听则复用；否则 `runtime\python.exe api.py -p <port> -d <device>
    --bind_addr 127.0.0.1`，等端口；记录 `owns_process`，`stop()` 只杀自己拉起的。
  - 参考音：启动参数或 `/change_refer`；合成前确保参考音已设置。
  - 合成：POST `/` JSON `{text, text_language}` → 音频 bytes。
- **Edge**：`edge_tts.Communicate`，临时文件收 mp3，429 退避重试。
- **OpenAI 兼容**：POST `/audio/speech`，Bearer key，返回音频。
- **MiMo**：`/chat/completions`，`audio.voice`（内置/克隆 data URI），base64 音频。
- **FaustBot Cloud**：参考音签名/上传缓存 + `/v1/tts`，服务密钥头。
- 所有 provider 在**主进程**调用；不注册 Processor。

### 5.5 ASR

- **FunASR / Whisper**：`ASR` Processor，在 worker 内直接加载模型，不启动 HTTP 服务器。
  - config：`{engine: "funasr"|"whisper", model, device, language, initial_prompt}`。
  - `setup`：构造模型触发下载/校验；`start`：从本地加载；`invoke`：
    `{audio: bytes, filename, mime}` → `{status:"success", text, engine}`。
  - 音频解码：`soundfile`；非 16k 用 `librosa` 重采样；单声道 float32。
  - FunASR：`AutoModel(model="FunAudioLLM/Fun-ASR-Nano-2512", vad_model="fsmn-vad", ...)`。
  - Whisper：`whisper.load_model(model, device=...)` + `transcribe`。
  - **不安装 funasr/torch**；缺依赖时 startup 报明确错误，附安装提示。
- **OpenAI / MiMo / FaustBot Cloud**：主进程直接 HTTP，不进 Processor。
- VAD 不在这里：VAD 属于 avatar-interact（见 §6.2）。

### 5.6 GPT-SoVITS 安装器（CLI）

`liorium-speech gpt-sovits ...`：

| 命令 | 行为 |
|---|---|
| `status` | 发现安装、版本、变体、可用 V5 权重、服务状态 |
| `install --variant standard|nvidia50` | 下载 7z → 解压到 `~/.liorium/components/tts-hub` → 修正布局 → 校验 V5 → 写配置 |
| `upgrade` | 下载 V5 增量 zip → 备份将覆盖文件 → 解压（路径越界防护）→ 校验 → 失败回滚 |
| `verify` | 校验 `api.py`、`models_v5.py`、V5 SoVITS/GPT 权重 |
| `remove` | 删除安装根（需 `--yes`；不删用户参考音） |

`tts start|stop|status` 管理 GPT-SoVITS 服务；`install` 成功自动写 `speech.json` 的 root/model。
所有下载/解压支持进度回调与取消；CLI 输出阶段/百分比/日志。

### 5.7 验收

- 安装器：假 7z/zip 夹具验证布局、V5 校验、增量备份/回滚、zip slip、取消。
- 发现器：多套安装排序（V5 > incomplete > legacy；Bundle 优先旧版）。
- provider：mock HTTP 验证请求体/头/响应解析；429 重试；错误映射。
- ASR Processor：假模型验证 invoke 形状、重采样、setup 指纹；缺依赖错误。
- CLI：退出码、`--json`、密钥打码、配置文件 0600。

## 6. Python：`liorium-avatar-interact`

### 6.1 `AvatarRealm`

- `id = "avatar"`，`state_scope = "agent"`，`instance_scope = "agent"`。
- 工具（名字/参数/返回 JSON 与 faust 一致）：
  - `listAvatarCapabilities()`
  - `setAvatarEmotion(emotion, intensity=0.6)`
  - `setAvatarExpression(name, hold_seconds=3.0)`
  - `playAvatarMotion(name, hold_seconds=None)`
  - `setAvatarParameters(facs, hold_seconds=3.0)`
  - `clearAvatarPerformance(scope="all")`
- 能力缓存：`_capabilities`、`_capabilities_at`、`_capabilities_requested_at`；120s 过期；
  请求重报节流 5s；未知 FACS 键忽略并回显。
- `on_message`：
  - `avatar.report_capabilities`
  - `avatar.interaction`
  - `avatar.get_state`
  - 未知动作抛 `RealmError`。
- 交互：ring buffer 50；TTL 120s；`_summarize` 合并重复；light（tap/hover）
  用 `ctx.inject("（刚才用户与你互动：…）", source="avatar.interaction")`；
  heavy（multi_tap/long_press/stroke）先 `ctx.interrupt("avatar_interaction")`（有回合时），
  再 `ctx.push(..., bucket="major", origin="avatar")`。
- 去掉 faust 的 `emotion-engine` 后端耦合：交互脉冲由前端本地执行；情绪漂移由前端
  soullink 引擎自行处理。
- VFS provider 节点（只读、不参与搜索）：
  - `avatar://capabilities.json`
  - `avatar://interactions.json`
  - `avatar://README.md`（简短说明）
- `prompt_fragment()`：六个工具、token 语法、交互分级、能力上报缺失提示。

### 6.2 VAD Processor

- `liorium.avatar_interact.processors.vad.VadProcessor`，NAME=`VAD`。
- 从 faust `builtin/vad.py` 迁移：silero-vad、512 samples/16k、threshold 0.5。
- `setup` 下载/校验 silero 缓存（torch hub）；`start` 本地加载；`invoke` 返回
  `{probability, is_speech}`。
- 数据目录默认 `$LIORIUM_HOME/data/processors/VAD`；可用 config 覆盖。
- 由 avatar-interact 在 frontend `on_start` 时注册；重复注册检测。

### 6.3 `AvatarFrontend`

- `FrontendBase` 子类；配置（pydantic，`extra="forbid"`）：

```jsonc
{
  "http_prefix": "/avatar/${conversation}",
  "public_url": "",
  "token": "",
  "models_dir": "~/.liorium/models/live2d",
  "default_model": "",
  "cubism_core_path": "",
  "tts_provider": "",
  "asr_provider": "",
  "vad": { "enabled": true, "threshold": 0.5 },
  "max_message_bytes": 65536,
  "allowed_origins": []
}
```

- `on_start`：
  1. 生成/读取 token（未配置则 `secrets.token_urlsafe(24)`）。
  2. 注册 VAD Processor（若启用）。
  3. 构造 FastAPI `APIRouter`，`await registry.mount_router(prefix, router, owner=...)`。
  4. 打开 `handle.events()` 常驻任务，把事件转发到 WS 客户端。
  5. 打开 `handle.outbound(sources=("realm",), kinds=("realm",), realms=("avatar",))`，
     转发 `avatar.command` / `avatar.request_capabilities` / `avatar.state`。
- `on_stop`：取消任务 → `unmount_owner` → 关闭 WS/客户端。
- 路由：

| 方法/路径 | 作用 |
|---|---|
| `GET /` | 默认 live 页面（`web/dist/index.html`） |
| `GET /assets/*` | 前端静态资源 |
| `GET /models/*` | 模型文件（路径安全；需 token） |
| `GET /api/models` | 扫描 `models_dir` 的 `*.model3.json` 列表 |
| `GET /healthz` | 健康检查 |
| `WS /ws` | 聊天事件 + avatar 命令/能力/交互 |
| `POST /tts` | `{text, lang}` → 音频 bytes |
| `POST /asr` | multipart 音频 → `{status, text}` |
| `WS /vad` | 二进制 float32[512] → `{probability, is_speech}` |

- 认证：
  - `GET /?token=...` 设置同源 cookie；WS/REST/模型请求用 cookie。
  - 非浏览器客户端可 `Authorization: Bearer <token>` 或 `?token=`。
  - token 不匹配 401/403；`allowed_origins` 为空时只接受同源。
- 模型服务：`resolve()` 后必须位于 `models_dir` 内；拒绝 `..`、绝对路径、符号链接越界。
- Cubism Core：配置 `cubism_core_path` 时服务本地文件；否则前端默认官方 CDN。
- 页面 URL：`public_url` 优先；否则 `http://127.0.0.1:<gateway_port><prefix>/?token=...`。
  日志输出；`/gateway/mounts` 也列出。
- 独立运行：`liorium-avatar --profile <profile> --host --port` 启动单 profile 的
  FastAPI/uvicorn，复用同一 router；不需要 gateway。

### 6.4 协议 v1

统一 JSON，字段 snake_case；每个客户端首帧 `hello`：

客户端 → 服务端：

```jsonc
{"type":"hello","version":1,"client":"web"}
{"type":"user_message","id":"...","text":"..."}
{"type":"interrupt"}
{"type":"reset_dialog"}
{"type":"avatar.capabilities","capabilities":{...}}
{"type":"avatar.interaction","interaction":{...}}
{"type":"avatar.command_result","id":"...","ok":true,"detail":""}
```

服务端 → 客户端：

```jsonc
{"type":"state","agent":{...},"models":[...],"avatar":{...}}
{"type":"turn","event":{"type":"start","turn_id":"...","origin":"user","inputs":["..."]}}
{"type":"turn","event":{"type":"delta","content":"..."}}
{"type":"turn","event":{"type":"tool_start","tool_name":"...","args":{},"call_id":"..."}}
{"type":"turn","event":{"type":"tool_result","output":"...","call_id":"..."}}
{"type":"turn","event":{"type":"done","turn_id":"..."}}
{"type":"turn","event":{"type":"interrupted","reason":"..."}}
{"type":"turn","event":{"type":"error","error":"..."}}
{"type":"avatar.command","command":"AVATAR_EMOTION","payload":{...}}
{"type":"avatar.request_capabilities"}
{"type":"avatar.state","capabilities":{...},"interactions":[...]}
{"type":"notice","text":"..."}
```

- `turn.event` 原样携带 Liorium 事件帧（14 类）；前端按 `type` 处理。
- `user_message` → `handle.deliver(Inbound(conversation, id, sender="web", text=...))`。
- `interrupt` → `handle.interrupt("user")`。
- 大消息上限 `max_message_bytes`；超过关闭连接并记日志。
- WS 断开：前端取消任务；页面自动重连（指数退避）。

### 6.5 验收

- 六工具 JSON 形状、夹取、错误、能力缓存过期/重报。
- 交互分级：light 注入、heavy 打断+push、ring buffer、TTL、合并。
- VAD processor：假模型 invoke；WS 帧→结果；断线释放 lease。
- 静态/模型路径越界、token、Origin、消息上限。
- 事件流→WS 转发；realm 命令→WS；多客户端同一会话。
- gateway 挂载与独立 uvicorn 两种模式。

## 7. npm：`liorium-avatar-render`

### 7.1 技术栈与构建

- Vue 3 + TypeScript + Vite。
- 默认自包含 ESM：`pixi.js@7`、打补丁的 `pixi-live2d-display@0.5.0-beta`、
  `@soullink-emotion/engine`、`@soullink-emotion/live2d-pixi` 全部打进包；`vue` 为 peer。
- 另出 `liorium-avatar-render/peer`：这些依赖 external，供已有实例的宿主使用。
- 构建期补丁：`pixi-live2d-display/cubism4` 的 `_clippingManager` 空值保护；模式不匹配
  直接构建失败（与 faust `scripts/build-live2d.js` 同策略）。
- 不打包 Cubism Core（专有许可）；默认 URL
  `https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js`，可 `cubismCoreUrl` 覆盖。

### 7.2 导出与接口

```ts
export { AvatarStage } from './vue';                 // Vue 组件
export { createAvatarStage } from './core';          // 框架无关控制器
export type { AvatarAdapter, AvatarCapabilities, AvatarCommand, AvatarTransport };
export { Live2DAdapter } from './adapters/live2d';
export { WebSocketTransport, createCustomTransport } from './transport';
export { createPerformanceLayer } from './performance'; // 覆盖仲裁
```

`AvatarAdapter`（保留未来 VRM/图片）：

```ts
interface AvatarAdapter {
  readonly kind: 'live2d' | 'vrm' | 'images' | 'unknown';
  mount(container: HTMLElement): Promise<void>;
  unmount(): void;
  loadModel(url: string, options?: { profileUrl?: string }): Promise<void>;
  setEmotion(name: string, intensity: number): boolean;
  setExpression(name: string, holdMs: number): boolean;
  playMotion(group: string, index: number, holdMs: number): boolean;
  setParameters(facs: Record<string, number>, holdMs: number): boolean;
  clear(scope: 'all' | 'facs' | 'native'): void;
  getCapabilities(): AvatarCapabilities;
  attachAudio(source: HTMLMediaElement | AudioNode | AnalyserNode | null): void;
  setSpeaking(active: boolean): void;
  setViewTransform(scale: number, offsetX: number, offsetY: number): void;
  dispose(): void;
}
```

- `AvatarTransport`：`send(message)`、`onMessage(handler)`、`close()`；默认
  `WebSocketTransport(url)`；宿主可注入自定义桥（Electron IPC、postMessage、测试桩）。
- 能力上报：模型加载成功后 `transport.send({type:"avatar.capabilities",...})`；
  收到 `avatar.request_capabilities` 时重报。
- 交互分级：移植 `performance.js`（阈值、tap 三级回退、stroke 判定、hover 驻留、
  覆盖槽、TTL、token 基础值 1e9）。
- 原生动画：移植 `inject.js` 的参数注入 + token 去重；没有注入通道时直连 adapter。
- 口型：`attachAudio` 接 `AnalyserNode` → soullink `AudioLevelAnalyzer`；无 analyser 时合成口型。
- TTS splitter **不在本包**：在 `liorium-speech-web`。本包只提供
  `playMotionByName` / `triggerExpression` 给动作 cue 调用。
- profile：优先加载模型旁的 `soullink.profile.json`（`@soullink-emotion/profile-generator`
  的约定文件名），兼容早期的 `<model>.soullink-profile.json`；都没有时用
  `deriveFallbackProfile` + 标准映射。可选 Node CLI `liorium-avatar-profile` 用
  `@soullink-emotion/profile-generator` 预生成；运行时不需要 Node。

### 7.3 Vue 组件

```vue
<AvatarStage
  :transport="transport"
  :model-url="modelUrl"
  :cubism-core-url="cubismCoreUrl"
  :profile-url="profileUrl"
  @capabilities="..."
  @interaction="..."
  @error="..."
/>
```

- 只依赖 Vue；不读全局 `window`（除浏览器能力检测）；SSR 安全（挂载后才创建 PIXI）。
- CSS 单独导出 `liorium-avatar-render/style.css`；容器自适应。
- 事件：`ready`、`capabilities`、`interaction`、`error`、`model-changed`。

### 7.4 验收

- Vitest：覆盖仲裁（agent > interaction > engine）、TTL、手势分级、能力快照、
  native token 去重、adapter 调用。
- Playwright：用本地 fixture 模型渲染；加载/切换/卸载；点击/抚摸产生交互；
  口型 analyser 驱动；无模型时明确错误。
- 包 smoke：ESM 默认构建与 `peer` 子路径在 Node 中可 import；Vue 不重复打包。

## 8. npm：`liorium-speech-web`

### 8.1 职责

浏览器语音交互，不含 Live2D/PIXI/消息渲染：

- `TtsSplitter`：移植 `tts-splitter.js`（token 权重、句子/逗号切分、偏移、
  `createChunker`、`demoSplit`）。
- 流式 TTS 队列：delta → 分块 → 并发 `POST /tts` → 按序播放；失败块跳过并提示；
  新回复/打断清空队列并停音频。
- 音频播放器：WebAudio `AnalyserNode`，输出给 avatar 的 `attachAudio`；
  事件 `onChunkStart(motions?)`、`onEnd`、`onError`。
- 麦克风：`getUserMedia` → resample 16k → 512 帧 → `WS /vad`；
  pre-roll、silence/min-speech 阈值、VAD 降级、PTT 旁路。
- ASR：语音段 WAV 编码 → `POST /asr` → `onUserText`。
- 打断：`abort()` 停麦克风/TTS/音频，发 `interrupt`。

### 8.2 API

```ts
export { createSpeechController, useSpeech } from './core';
export { TtsSplitter } from './splitter';
export { createTtsQueue } from './tts-queue';
export { createMicCapture } from './mic';
export { createAudioPlayer } from './audio';

const speech = createSpeechController({
  endpoints: { tts: '/tts', asr: '/asr', vad: '/vad' },
  lang: 'zh',
  chunkIdealTokens: 30,
  vad: { threshold: 0.5, silenceMs: 700, minSpeechMs: 250, prerollMs: 250 },
  onUserText(text) {},
  onAssistantDelta(text) {},
  onChunkStart({motions}) {},
  onAnalyser(analyser) {},
  onState(state) {},
});

// 流式回合：delta 逐段喂；终态必须 endTurn() 把 chunker 尾部 flush 出来。
speech.feed(delta);
await speech.endTurn();   // turn done / interrupted / error 都调用
speech.abort();           // 用户打断：停 TTS/音频/队列
```

- 不自带 Vue 组件；提供 `useSpeech()` composable 管理生命周期。
- 不直接连聊天 WS；由 `web/` 或宿主把 assistant delta 喂给 `speech.feed(text)`，
  在 `done` / `interrupted` / `error` 时调用 `endTurn()`（内部 `TtsSplitter.flush()`）。
- 动作用于 cue：调用方在 `onChunkStart` 里把 `motions` 交给 avatar-render。

### 8.3 验收

- TtsSplitter 金样：与 faust `tts-splitter.js` 同输入同输出（中英混排、长句、
  跨 delta token、无标点尾部）。
- 队列：并发乱序完成仍按序播放；失败块不阻塞后续；中断清空。
- 麦克风/VAD：假 AudioContext 与假 WS，帧长 512、采样率 16k、pre-roll/silence 正确。
- 音频：假 analyser 输出；`attachAudio` 回调只触发一次。

## 9. npm：`liorium-msg-render`

### 9.1 职责

聊天消息渲染，不含音频/PIXI/网络：

- 条目类型：`text`、`md`、`reasoning`、`tool`、`compact`、`error`。
- Markdown：`marked` + `DOMPurify`；代码块复制；可选 mermaid 水合。
- 增量渲染：`entryKey` / `entryHash`，只 patch 变化的节点；保留展开态。
- 滚动：贴底跟随、用户上滚不抢、展开/折叠锚点保持。
- 工具卡片：名称/参数摘要/输出折叠；compact 卡片成功/失败。
- 导出 `<MessageList>`、`<MessageBubble>`、纯函数 `renderEntryHtml`。

### 9.2 验收

- 每种条目快照；XSS 输入被 DOMPurify 清理；流式增量不重建整个列表；
  tool/compact 展开态在更新后保留；滚动行为单测。

## 10. `web/` 默认 live 页面

- 位置：`packages/liorium-avatar-interact/web/`；Vite + Vue3。
- 组合：
  - `liorium-avatar-render`：stage、表演、交互、口型。
  - `liorium-speech-web`：麦克风/VAD/ASR/TTS/分块/播放。
  - `liorium-msg-render`：消息列表/气泡/工具卡片。
- 页面布局：全屏 stage + 可收起消息面板 + 输入框 + 麦克风/PTT + 状态栏。
- 连接：`new WebSocket(<prefix>/ws)`；音频端点相对路径；模型列表来自 `/api/models`。
- 流程：
  1. `speech.start()` 打开麦克风/VAD。
  2. 用户语音 → ASR → `speech.onUserText` → WS `user_message`。
  3. WS `turn.delta` → `msg-render` 显示 + `speech.feed(delta)`。
  4. `speech.onChunkStart` → avatar `playMotionByName`（token cue）。
  5. `speech.onAnalyser` → avatar `attachAudio`。
  6. 新回复/用户打断 → `speech.abort()` + WS `interrupt`。
- 功能开关：麦克风、TTS、文本输入、消息面板、模型选择、PTT。
- 构建产物由 CI 复制到 `liorium/avatar_interact/web/` 作为包数据；开发期缺失时
  页面显示构建命令。

## 11. 配置示例

```jsonc
// profile.json
{
  "version": 1,
  "id": "alice",
  "inbox": "${inbox}",
  "model": "deepseek::chat",
  "realms": [
    { "id": "avatar", "source": "liorium.avatar_interact:AvatarRealm" }
  ],
  "frontends": [
    {
      "id": "avatar",
      "source": "liorium.avatar_interact:AvatarFrontend",
      "config": {
        "http_prefix": "/avatar/${conversation}",
        "models_dir": "~/.liorium/models/live2d",
        "default_model": "hiyori_pro_zh/hiyori_pro_t11.model3.json",
        "cubism_core_path": "",
        "tts_provider": "gpt-sovits",
        "asr_provider": "funasr"
      }
    }
  ]
}
```

```jsonc
// pool.json 路由
{ "conversation": "alice", "profile": "personas/alice.json", "vars": { "inbox": "agents/alice" } }
```

## 12. 构建与发布

- 根 `package.json` + npm workspaces：三个库 + `web/`。
- 根 `pyproject.toml`：
  - `force-include` 增加 `liorium/processor`、`liorium/speech`、`liorium/avatar_interact`。
  - workspace dev 组增加三个 Python 包。
  - 依赖/extras：`gateway` 必需 fastapi/uvicorn；`speech` 依赖 py7zr/httpx/音频库；
    `avatar` 依赖 fastapi/torch/numpy；`all` 视体积决定是否含 torch（默认不含，文档说明）。
  - console scripts：`liorium-speech`、`liorium-avatar`。
- CI：
  1. `npm ci && npm run build && npm test`（三库 + web）。
  2. 把 `web/dist` 复制到 `liorium/avatar_interact/web/`。
  3. `pytest`（Python 全量，标记 live 跳过）。
  4. 构建 wheel，检查包数据含 web dist、不含模型/Cubism Core。
- 开发期：`web/dist` 缺失时 Python 页面显示构建指引；`npm run dev` 用代理连 gateway。
- 不提交 `node_modules`、模型、Cubism Core、TTS 安装包。

## 13. 安全与许可

- `liorium-processor` 从 FaustBot 迁移，作者授权 GPL→MIT；保留 `NOTICE` 来源与授权说明。
- soullink 两个包 MIT；pixi/pixi-live2d-display MIT；Cubism Core 专有，不随包分发。
- 模型/Cubism Core 默认用户提供；官方 CDN 只作为默认 URL，可配置本地文件。
- `speech.json` 0600；日志与 CLI 输出密钥打码。
- avatar HTTP：token、Origin、路径越界、消息上限、WS 断开清理。
- Gateway 单 worker；文档明确多 worker 会重复起 Agent。

## 14. 测试与验收矩阵

| 层 | 测试 |
|---|---|
| `liorium-processor` | 移植 faust 生命周期/lease/超时/崩溃/prune/协议测试；无内置注册 |
| `liorium-speech` | 安装器夹具、发现/校验/回滚、provider mock、ASR processor、CLI |
| `liorium-avatar-interact` | 六工具、能力缓存、交互分级、VFS、VAD、HTTP/WS、token、路径 |
| gateway | 动态挂载/卸载、路径改写、WS、lifespan/drain、跨线程、Nimble 不变 |
| npm 三库 | Vitest 单测 + 类型检查 + 包 smoke |
| web/E2E | Playwright：文字回合、语音回合（假 ASR/TTS）、avatar 命令、打断、重连 |
| 手工 | 安装 GPT-SoVITS、启动 gateway、打开页面、说话、回复、口型、动作、刷新 |

完成定义：上述测试通过；`pip install` 后 gateway 可打开页面；GPT-SoVITS CLI 可安装并自动
启动；FunASR/VAD 可在无 HTTP 服务的情况下工作；Nimble 行为不变。

## 15. 实施阶段

1. **脚手架/打包**：三个 Python 包、三个 npm 包、根 workspace/pyproject、CI 骨架。
2. **`liorium-processor`**：迁移框架、settings、worker、测试；无内置。
3. **`liorium-speech`**：配置、provider 接口、云端 provider、ASR Processor、GPT-SoVITS
   管理器/安装器/CLI、测试。
4. **Gateway HTTP**：`liorium.frontend.http` registry、DynamicDispatcher、gateway app/CLI、
   测试；Nimble 回归。
5. **`liorium-avatar-interact`**：Realm 六工具/交互/VFS、VAD、Frontend 路由/WS/音频端点、
   独立 CLI、测试。
6. **npm 三库**：avatar-render、speech-web、msg-render；构建补丁、单测、包 smoke。
7. **web 应用**：组合三库、live 流程、E2E。
8. **文档/发布**：README、docs/design、CLI help、wheel/npm 发布检查。

## 16. 非阻塞默认值（已按此写草案）

- `liorium-processor` 模块名用单数 `liorium.processor`（与发行名一致）。
- `tts-splitter` 放在 `liorium-speech-web`（它属于 TTS 管线）；`avatar-render` 只提供动作 cue。
- `liorium-processor` 不依赖 `liorium-core`；`liorium-speech` 依赖它。
- ASR Processor 同时支持 FunASR/Whisper；funasr/torch 由用户环境提供，不做安装器。
- 云端 TTS/ASR 全部在主进程；GPT-SoVITS 是外部服务，主进程管理，不走 Processor。
- Avatar 工具严格六个；不新增 `speak`/`transcribe`。
- 默认页面随 Python 包发布（CI 构建）；npm 三库独立发布。
- 模型与 Cubism Core 不随包分发；Cubism Core 默认官方 CDN。
- Gateway 同前缀 reload 有极短 404 窗口；不做原子替换。
- Nimble 不接入 gateway Router。

## 17. 风险

| 风险 | 缓解 |
|---|---|
| FastAPI 分发器 + 子应用 lifespan 复杂 | 明确的 enter/exit 计数与 drain；测试覆盖 WS/HTTP/reload |
| Live2D Cubism CDN 不可用/许可 | `cubismCoreUrl` 可配本地文件；文档说明许可 |
| pixi-live2d-display 补丁随版本失效 | 构建期精确匹配，失败即报错 |
| FunASR/Whisper 模型下载大、内存高 | setup 显式下载、start 本地加载；错误信息可操作 |
| GPT-SoVITS 整合包大、Windows 限定 | 进度/取消/校验/回滚；非 Windows 明确报错 |
| TTS 并发/顺序/打断竞态 | 队列 session id + 顺序播放；E2E 覆盖 |
| 根 wheel 增加 fastapi/uvicorn/torch 体积 | 文档说明 extras；torch 默认不随 `all` |
| Gateway 多 worker 重复起 Agent | 强制 `workers=1`；启动检查 |

## 18. 决策记录

| # | 决策 | 依据 |
|---|---|---|
| D1 | 包名 `liorium-avatar-interact` / `liorium-avatar-render` / `liorium-speech-web` / `liorium-msg-render` / `liorium-processor` / `liorium-speech` | 用户 2026-11-24 定稿 |
| D2 | 复刻范围 = 表演协议 + 覆盖仲裁 + Live2D 渲染，不含 Electron 桌面壳 | 第一阶段确认 |
| D3 | 运行时复用 soullink MIT 包；重写 performance/inject 为 TS | 避免重造引擎 |
| D4 | TTS/ASR provider 全量；不含 funasr/torch 安装器、OCR/OmniJev/Minecraft | 多轮确认 |
| D5 | ASR FunASR/Whisper 在 Processor 内直接加载，不启 HTTP 服务 | 用户纠正 |
| D6 | GPT-SoVITS 外部服务，主进程管理，完全不用 Processor | 用户纠正 |
| D7 | 云端 TTS/ASR 留在主进程 | 用户纠正 |
| D8 | Processor 框架原样迁移、无内置；VAD 在 avatar-interact，FunASR 在 speech | 用户确认 |
| D9 | npm 三库 + web；web 复用三库 | 用户确认 |
| D10 | avatar-render 自包含 PIXI/soullink 补丁，Vue peer；另出 peer 子路径 | 保证嵌入 |
| D11 | 模型用户提供；Cubism Core 默认官方 CDN | 用户确认 |
| D12 | Gateway 用固定分发器 + 子应用 registry；不重启监听 | 用户选 A1 |
| D13 | Gateway 必需 fastapi/uvicorn | 用户确认 |
| D14 | 一个 `/ws` + REST 音频 + `/vad` WS | 用户确认 |
| D15 | TTS 流式分块、并发合成、顺序播放、打断停旧 | 用户确认 |
| D16 | `~/.liorium/speech.json` + `liorium-speech` CLI | 用户确认 |
| D17 | Agent 工具严格六个 | 用户确认 |
| D18 | gateway + 独立 uvicorn 双模式 | 用户确认 |
| D19 | web dist 由 CI 构建并打入 Python 包 | 用户确认 |
| D20 | `liorium-speech` 不依赖 liorium 其它组件（除 core/processor）；avatar 后端依赖 speech | 用户确认 |
| D21 | Nimble 不接入 gateway Router | 用户要求 |
