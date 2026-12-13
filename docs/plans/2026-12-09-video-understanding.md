# Agent 视频 / 视频流理解（2026-12-09）

> 本文记录已确认的实现契约。代码与本文冲突时，两边同时修改。
> 目标是两条简单路径：实时 `watch`、离线 `process`；不引入热更新、共享采集 broker、跨源拼图或插件框架。

## 1. 目标与边界

让 Agent 通过 `execute` 自主观看持续视频流、处理有限视频文件，并通过 VFS 查看拼图、代表帧、ASR 与声音分析结果。

包含：

- `FFmpegSource`：本地文件和 FFmpeg 支持的流；本地有限文件走离线处理。
- `CameraSource`：`camera://N` 实时摄像头。
- `ScreenSource`：`screen://N` 显示器，以及 `screen://process/<root_pid>` Windows 进程树活动窗口与进程树混音。
- 内容自适应切段、多信号代表帧选择、规则网格拼图、声学启发式、可选 ASR 时间戳。
- 媒体输出：`output.mode=image|mixed`；每个有源音轨的片段保留 16 kHz 单声道 `audio.wav`，
  mixed 的真实动态段另出 H.264/AAC `clip.mp4`；整次操作自然结束/完成时发布完整
  `media/audio.wav`。不保存完整输入文件，不伪造静音。
- 原生媒体入站：`videos` / `audios` 一等引用，模型请求期解析；Gemini 音视频、OpenAI 音频，
  其它 provider 显式降级。
- `execute` 模块 `stream`、只读 `stream://` VFS、磁盘 SegmentStore、TTL/配额清理。
- 实时片段通过 `Bucket.MAJOR + Flag.AUTO` 投递；离线结果只返回 VFS 清单。
- Processor 流式长任务、协作/强制取消、命名多实例与独立实例配置。

不包含：

- 非语音声音语义分类（音乐、掌声、爆炸等）。
- 词级 ASR 统一契约、说话人分离。
- 非 Windows 的 ScreenSource 进程树捕获。
- 运行中改参；改参必须结束旧 watch 并新建。
- 跨源拼图、完整输入文件/原始视频的长期保存、自定义 Source 插件注册。
- 共享同一屏幕/摄像头的采集 broker。同一 Agent、同一标准化源只允许一个活动 watch。

## 2. 已确认决策

| 领域 | 决策 |
|---|---|
| watch | `await stream.watch()` 只建立订阅，不等待首段；Agent 主动查看通过 VFS/read |
| 分段 | 内容自适应，处理块有最短/最长时长；画面、语音边界共同参与 |
| 差异分析 | 全局 → 局部 → 可选光流 → 可选 OCR 的级联，多信号保留，不压成单一总分 |
| 配置 | 每个算法阶段独立 `enabled + params`；内置 Profile 在程序中，由 Agent 选择和覆盖 |
| 选帧 | 动态帧数、近重复归并、差异增益、时间覆盖、质量只用于相似帧内择优 |
| 拼图 | 自适应规则网格；先减少帧数，不能无限缩小格子；详细文本在 sidecar |
| ASR | 独立滚动转写；有能力 Provider 返回句段时间，无时间时回退音频块区间 |
| 非语音 | 只输出可解释声学指标和事件，不做语义猜测 |
| 迟到 ASR | 实时有界等待；未消费可原位更新，已消费发 ENVIRONMENT 补充 |
| 背压 | 离线暂停解码；实时有界丢弃和逐级降级；所有缺失显式记录 |
| 阈值 | 绝对下限 + 滚动中位数/MAD + 双阈值滞回，可关闭自适应 |
| 输出 | 拼图用于总览，代表帧原图保留供 Agent 按需细看 |
| 媒体输出 | `image` 全图片 + 逐段音频；`mixed` 只给真实动态段生成 clip；静态段不伪造视频 |
| 完整音轨 | 每次 operation 自然结束/完成时发布 `media/audio.wav`；中断 watch 不发布 |
| 原生媒体 | `videos` / `audios` 引用，请求期解析；Gemini 音视频、OpenAI 音频，其它显式降级 |
| 静止画面 | 处理块不等于逻辑片段；无变化只续期，不重复生成/投递 |
| Profile | `screen` / `generic`，Agent 选模板和算法参数，宿主只控制能力、凭据和硬资源上限 |
| 改参 | watch 配置不可变；`unwatch` 强中断后新建，接受内容缺口 |
| 错误 | 可选阶段失败降级并记录；核心阶段失败终止；不无限重试 |
| Processor | 增加增量结果、取消长任务、一个类多个命名运行实例；配置属于实例 |
| setup 缓存 | 按 `setup_fingerprint` 隔离/复用，不能被不同实例运行配置覆盖 |
| 多源 | 同一 Agent 可 watch 多个不同源，各自 worker、时间轴、VFS 和生命周期 |
| 实时投递 | 固定 `MAJOR + AUTO`，不用 BATCHED；空闲立即开回合，忙碌注入当前回合 |
| 离线投递 | 不调用 `push`，不触发回合；一次处理完后返回有序 VFS 清单 |
| 离线算法 | 可 seek 文件两遍处理；实时和不可 seek 输入单遍处理 |
| 媒体入站 | `Entry` / `ContextItem` 携带一等图片/视频/音频引用，空闲与 AUTO 忙碌路径都保留 |
| 模型忙碌 | 每 watch 待投递通知有界；通知可丢，磁盘结果保留，遗漏显式上报 |
| 媒体存储 | 媒体直接写磁盘，VFS 只保存引用；不以 bytes 常驻 OutputStore 或 VFS |
| 过期 | TTL/配额硬删除；历史或 pending 引用降级为文本提示，不使回合失败 |
| Screen | Windows 进程树最近活跃窗口 + 进程树音频混音，不用全屏裁剪冒充进程画面 |

## 3. 总体结构

```mermaid
flowchart LR
  Agent -->|execute stream| API[StreamAPI]
  API --> Realm[StreamRealm]
  Realm --> Store[(磁盘 SegmentStore)]
  Realm --> VFS[stream:// 只读投影]
  Realm -->|VIDEO watch_id| VP[独立 VideoProcessor worker]
  VP --> Sources[FFmpeg / Camera / Screen]
  VP --> Pipeline[解码 差异 选帧 声学 拼图]
  Pipeline --> Media[逐段 WAV / mixed MP4 / 完整音轨]
  Pipeline -->|文件路径 + metadata| Store
  Media --> Store
  VP -->|音频块路径| Realm
  Realm -->|现有 transcribe| ASR[Speech / ASR Processor / Remote]
  ASR -->|text + optional segments| Realm
  Realm -->|MAJOR + AUTO + image/video/audio refs| Inbox[Agent 入站]
  Inbox --> MM[模型调用期临时解析 VFS 图片/音视频]
  API -->|离线 process 完成清单| Agent
```

依赖方向：

- 新包 `liorium-video` → `core` / `vfs` / `realm_base` / `core_tool` / `processor` / `speech`。
- `liorium-speech` 不 import video；`liorium-processor` 不 import 任何其他 liorium 包。
- `liorium-agent` 不 import video；图片/视频/音频引用是一等入站能力，不是视频专用旁路。
- `liorium-core-tool` 不 import video；`StreamRealm` 复用 `core.execute` 模块注册能力。
- 在 `tests/test_architecture.py` 为 video 增加上述白名单，不放宽其他包。

## 4. Agent 公共接口

### 4.1 execute 模块

```python
# 持续源：校验、启动独立 worker，等待 Source ready 后返回；不等待首个片段。
watch = await stream.watch(
    "screen://0",
    profile="screen",
    options={
        "ocr": {"enabled": True},
        "output": {"mode": "mixed"},
        "retention": {"seconds": 1800},
    },
)

await stream.watch("camera://0", profile="generic")
await stream.watch("screen://process/1234", profile="screen")

# 有限文件：等待完整处理，不投递任何 Agent 事件。
result = await stream.process(
    "file:///D:/media/demo.mp4",
    profile="generic",
    options={
        "output": {"mode": "mixed"},
        "asr": {"enabled": True, "provider": "whisper"},
    },
)
# result.manifest_uri == "stream://results/<process_id>/manifest.json"
# manifest 含 segments[] 的 media_kind/video_uri/audio_uri 与 full_audio_uri

await stream.unwatch(watch["watch_id"])
await stream.status(watch["watch_id"])
await stream.list()                 # 本 Agent 的活动 watch
await stream.profiles()            # 内置模板、字段说明和可调范围
```

规则：

- `watch` 拒绝有限文件并提示使用 `process`；`process` 拒绝 camera/screen/不可 seek 网络流。
- `watch` 在同 Agent、同标准化源已有活动 watch 时整次拒绝，错误包含现有 `watch_id`。
- `watch` 返回前完成配置校验、实例启动和 Source 打开；启动有宿主超时，不无限等待。
- `unwatch` 停止采集、取消流式调用、回收该 watch worker；已完成片段保留至过期。
- 不提供 `configure` 或 `stream.read`；改参重建 watch，读图片/音频/视频统一走 VFS/read。
- 参数非法、未知字段或超过宿主硬上限时整次拒绝，不静默截断。

### 4.2 VFS

```text
stream://
├── profiles/
│   ├── screen.json
│   └── generic.json
├── watches/<watch_id>/
│   ├── status.json
│   ├── media/audio.wav                 # 自然结束后的完整音轨
│   └── segments/<segment_id>/
│       ├── contact_sheet.webp
│       ├── metadata.json
│       ├── summary.md
│       ├── audio.wav                   # 源有音轨时
│       ├── clip.mp4                    # 仅 media_kind=video
│       └── frames/<timestamp_ms>.webp
└── results/<process_id>/
    ├── manifest.json
    ├── summary.md
    ├── media/audio.wav
    └── segments/<segment_id>/...
```

- `stream://` 是 `/stream` 的只读挂载；`read` 增加该 scheme 的通用 VFS 路由。
- `manifest.json` 按时间列出拼图、summary、原帧、逐段媒体、时间范围和过期时间，不内联 bytes；
  `segments[].media_kind/video_uri/audio_uri` 与 `full_audio_uri` 指向磁盘文件。
- VFS 文件节点每次读取才访问磁盘，不缓存 bytes；目录列表来自 SegmentStore 索引与文件状态。
- `prompt_fragment()` 只写稳定操作规则：持续源用 watch、文件用 process、改参先 unwatch、结果用 VFS 阅读、不要重复 watch 同源。
- 高频进度、队列深度和 ASR 状态只放 `status.json` / metadata，不写 system prompt，不默认注入周期 context。

## 5. 配置模型与宿主策略

### 5.1 两层配置

宿主 `StreamRealm.Config` 只负责：

- 允许的 source scheme、ASR Provider、Provider 凭据/端点/模型与 Processor 设备。
- 最大活动 watch 数、最高采集/分析帧率、最大拼图像素、队列硬上限。
- 单个 clip/音频文件字节上限、最大保留时长、最大段数、磁盘总配额、启动/取消超时。
- Windows 进程根 PID 允许范围；禁止 Agent 借 `screen://process/...` 观察未授权进程。

Agent 在每个 watch/process 的不可变配置中选择：

- `screen` / `generic` Profile。
- `output.mode`（`image` / `mixed`）与 mixed 的活动比例/最短时长门槛。
- 各检测器、OCR、光流、ASR、声学指标的开关和算法参数。
- 低于宿主上限的帧率、代表帧预算、拼图预算、保留时间和通知队列长度。

`screen` 默认强化局部差异/OCR/文字清晰度，关闭光流；`generic` 默认强化全局变化与运动，关闭 OCR。显式 options 深合并覆盖 Profile；数组和标量整体替换，未知字段拒绝。

### 5.2 配置快照

- watch 创建时生成完整 resolved config 快照，写入 `status.json`；segment 只需记录 `watch_id`。
- 同 Processor `instance_id` 的 lease 若配置不同，抛 `ProcessorConfigMismatchError`。
- 不同实例配置无需比较；旧 watch 与新 watch 的配置、时间轴和结果完全独立。

## 6. Processor 改造

### 6.1 命名多实例

注册表保持 `NAME -> class` 唯一；Manager 运行键改为 `(name, instance_id)`：

```python
("ASR", "shared")
("VIDEO", "watch:<watch_id>")
```

- `require()` / `startRequire()` 增加 `instance_id="shared"`，旧调用不变。
- 每个 handle 独立保存 config、worker、leases、状态、日志、请求队列和取消状态。
- `status()` 返回所有实例；`prune()` 遍历实例；`stop(name)` 停止该类全部实例，指定 instance 时只停一个。
- `shutdown()` 回收全部实例；卸载 owner 时同时摘除其所有 handle。
- Video 使用 `watch_id` 作为实例 ID；ASR 等现有 Processor 保持 shared 单例。

### 6.2 setup 与运行配置

- `setup_fingerprint()` 只纳入模型、引擎、设备等影响安装的字段；纯运行参数不纳入。
- setup 目录改为 `ProcessorData/<NAME>/setups/<fingerprint>/`；旧布局迁移时重新校验 marker，不复用无法证明匹配的目录。
- 相同 setup 指纹的并发启动按指纹加锁；不同指纹不共享 marker。
- 每次 worker `StartOp.config` 仍是该实例完整配置，Processor `start/invoke` 读取运行参数。
- 未覆写指纹的旧 Processor 可继续按完整配置计算，行为兼容但缓存隔离更细。

### 6.3 流式调用与取消

协议增加：

- 父 → 子：`CancelOp(req_id)`。
- 子 → 父：`StreamItem(req_id, sequence, value)`、`StreamDone(req_id)`；错误沿用结构化 `ErrorInfo`。
- 原 `InvokeOp/Result` 保持单请求兼容；流式请求有独立 req_id 和队列。

公共 API 增加 `ProcessorLease.invoke_stream(data) -> AsyncIterator[Any]`：

- 每个 item 保序送达，sequence 连续；父进程按实例路由，不能串到其他 watch。
- 关闭迭代器、取消等待或 `unwatch` 时先发送 CancelOp。
- worker 为每个长任务提供协作取消事件；Video 在帧、块和原生调用返回边界检查。
- 取消超过宿主超时则 kill 该实例 worker；不能影响 shared ASR 或其他 watch。
- 当前 Processor 的同步 `invoke` 继续在线程执行。流式钩子采用同步生成器/回调桥到 worker loop，避免要求所有 Processor 改 async。
- 流式长任务作为 worker 内受管 task 运行；协议读循环不得 await 长任务完成，必须能同时处理 CancelOp/StopOp。普通 invoke 的原 FIFO 行为不变。
- 父子两侧的 item 队列均有界并施加背压，不能因为 Realm/ASR 较慢而在 worker 内无限堆积 metadata。
- 一个 VIDEO 实例只运行一个 watch 长任务；不实现单 worker 多会话复用。

## 7. ASR 扩展与合并

### 7.1 契约

```python
@dataclass(slots=True, frozen=True)
class TranscriptSegment:
    start_ms: int
    end_ms: int
    text: str

@dataclass(slots=True)
class Transcript:
    text: str
    language: str | None = None
    segments: tuple[TranscriptSegment, ...] | None = None
    raw: Any = field(default=None)
```

- 时间相对本次输入音频；`None` 表示无时间能力，`()` 表示有能力但本次无片段。
- `text` 保持原聚合文本，现有调用方不变。
- 本地 Whisper 转换原生 segments；FunASR 解析其可用时间信息；OpenAI 兼容 Provider 在配置允许时请求 `verbose_json` 并转换。
- MiMo/DeepSeek/FaustBot Cloud 无可靠时间时返回 `segments=None`，不插值伪造。
- `transcribe(..., provider=None)` 支持 video 在宿主允许列表内选择 Provider；缺省仍读全局 SpeechConfig。
- 每段校验 `0 <= start_ms <= end_ms`、文本为 str；Provider 原始内容留在 raw。

### 7.2 进程边界

- VideoProcessor 负责音频解码、重采样、VAD、声学指标，并将有界音频块写临时文件。
- 这些 VAD 音频块只是 ASR 输入，与 VFS 的逐段 `audio.wav`、完整 `media/audio.wav` 分开；
  音频媒体存在不代表已有 ASR 文本，ASR 失败也不删除媒体。
- StreamRealm 读取音频块并调用现有 speech 栈；本地 ASR 继续使用 ASR Processor，远端 ASR 继续走主进程 HTTP。
- VideoProcessor 不 import/调用 ProcessorManager，不在 worker 内嵌套启动 ASR worker。
- Realm 将句段时间加音频块起点；无 segments 时使用整块 `[start_ms,end_ms]`。
- 与视频片段相交的文本写入 metadata；跨段块标记延续关系。

### 7.3 部分结果与迟到补偿

- 实时 segment ready 后默认等待 3 秒相关 ASR；超时以 `asr_status="partial"` 发布。
- 尚未投递时，用相同 segment key 更新待投递文本和 metadata。
- 已投递后，metadata 原子更新并递增 `version`；另发无图片的 `ENVIRONMENT` 补充，关联原 segment_id。
- 离线 process 在返回 manifest 前等待全部已调度 ASR 完成或按 Provider 超时失败，不逐段推送。
- `unwatch` 后不再启动 ASR，忽略迟到结果，不启动补偿。

## 8. 一等媒体入站与 AUTO_MAJOR

### 8.1 数据通路

- `Entry`、`ContextItem`、`Agent.push/push_internal`、RealmHost/RealmContext.push 增加 `images`、`videos`、`audios` 引用序列；三者都只存 URI。
- RealmHost.push 增加可选 `key`，生成带 realm 前缀的稳定输入 ID；缺省仍用计数器。segment 使用稳定 key 支持未消费更新。
- StreamRealm 使用扩展后的 `RealmHostPort.push_internal` 投递，显式传 `MAJOR + AUTO + images/videos/audios + stable id`，绕过 Agile onPush，禁止 Mute/Escalate 改变实时视频语义。
- AUTO 忙碌转换 Entry → ContextItem 时保留三类引用；回合开始、抢占续跑、安全点注入都保留。
- AUTO 忙碌且同 input_id 仍在 ContextChannel pending 时，按 Inbox 同 id 规则原位替换文本与引用、保留队列位置；已物化后不得改写历史，迟到 ASR 改走 ENVIRONMENT 补充。
- 普通 `Agent.push(...)` 经过 Agile gateway 时也必须传递三类引用；更新 PushEntry、context/muted 序列化，不能因安装 Agile 丢媒体。
- 文本仍包含 source、watch/segment ID、时间范围、ASR 摘要、VFS 地址与遗漏信息。

### 8.2 临时解析，不落 base64 checkpoint / OutputStore

- HumanMessage 内部内容使用文本块 + 私有 `image_ref` / `video_ref` / `audio_ref` 块，引用 `stream://...` 或既有 `artifact://...`。
- VFS `read` 的 Image/Binary 结果改为同一 multimodal payload 中的 `image_refs` / `video_refs` / `audio_refs`；音视频 `Binary` 不返回 base64。`runtime/tools.py` 对纯引用直接透传，不调用 OutputStore.put_multimodal。
- `mm_bridge` 增加模型调用包装：请求发送前把 HumanMessage 的私有引用和 ToolMessage 的 `*_refs` 临时解析为 provider 原生块。ToolMessage 需要额外 HumanMessage 时，该消息只存在于本次 request，不写 graph state。
- provider 边界保持显式：Gemini 原生视频+音频（优先 Files API，失败回退 inline），OpenAI 原生音频（WAV/MP3）但不支持视频，其它/未知 provider 默认降级为“不支持原生视频/音频”文本；`ImageOptions.native_video/native_audio` 可显式覆盖。
- VFS 媒体异步读取、必要缩放/编码只存在于该次模型请求；不改写源消息，不把 bytes 写入 ContextChannel、Inbox、事件帧、OutputStore 或 checkpoint。没有 Files API 时受 `max_request_bytes` 限制。
- 既有 ToolMessage → artifact 桥行为保持不变；真实磁盘路径 read 的非 VFS 图片行为不变。
- 文件过期、删除、格式不支持、超出预算或 provider 不支持时，以明确文本块替代，并保留原 segment 文本，不中断回合。
- 压缩中间件把 image/video/audio ref 当作消息预算与历史内容处理；不能误当未知 provider 块直接发送。

### 8.3 有界通知，不改 ContextChannel 通用语义

StreamRealm 自己实现每 watch delivery gate：

- 最多 N 个已 push、未 delivered 的通知，另最多 N 个待 push 片段；两个队列都有界。
- 通过现有 realm 只读事件订阅处理 `input.delivered/expired/dropped/muted`，释放额度并推进下一条；muted 计入 omitted，不能永久占住额度。
- 视频固定走 §8.1 内部推送绕过 gateway；即使装配 Agile，也不能升级为 IMMEDIATE 或改成非 AUTO。
- 溢出丢弃最旧的未 push 通知；文件不删，累计 omitted ranges，写入下一条实际投递的文本。
- 同源严格按 segment 顺序；不同源独立 gate，不合批、不伪造统一时间轴。
- Realm stop 时取消订阅；Agent close 后不再 push。

## 9. 磁盘 SegmentStore 与过期

物理根目录：`AgentSpec.inbox_dir/stream/`。

```text
stream/
├── watches/<watch_id>/
│   ├── segments/<segment_id>/{contact_sheet.webp,audio.wav,clip.mp4,frames/,full_resolution/}
│   └── media/audio.wav
├── results/<process_id>/
│   ├── segments/<segment_id>/{contact_sheet.webp,audio.wav,clip.mp4,frames/,full_resolution/}
│   └── media/audio.wav
└── .staging/<operation_id>/
    ├── <segment_id>/{audio.wav,clip.mp4,...}
    └── media/full_audio.wav
```

- VideoProcessor 只写本 operation 的 staging；跨进程返回 segment_id、相对路径和元数据，不返回媒体 bytes。
- Realm 根据受管根目录自行计算路径，拒绝绝对路径、`..` 和 symlink 越界。
- ASR 合并完成后写 metadata，再将目录原子 rename 到 published；VFS 不暴露 staging。
- 图片格式默认 WebP；逐段 WAV 为 16 kHz 单声道 PCM；mixed 动态段 `clip.mp4` 为 H.264，源有音轨时带 AAC。
- 完整音轨在 watch 自然结束/process 完成时从 staging 原子发布到 `media/audio.wav`；中断的 watch 不发布。
- metadata v3 包含时间轴、源、帧列表、ASR、声学指标、`media_kind`、`video`、`audio`、配置/处理版本、降级与缺失、队列丢弃、created_at/expires_at。
- TTL、最大段数、磁盘配额由 Realm 受管清理任务执行；分段媒体与完整音轨都计入配额，先删最旧 published，活动 staging 不按 TTL 删除。
- 到期删除整个 segment/媒体文件；临时文件在取消、失败和 Realm stop 时清理。
- pending/history 引用不做 pin，过期照删；VFS 节点消失，模型请求按 §8 降级。
- 不保存完整输入文件或原始视频；源无音轨/媒体导出失败时记录 `missing` / `degraded`，不生成伪造静音。

## 10. VideoProcessor pipeline

### 10.1 两条路径

**实时单遍**：Source → 有界帧/音频队列 → 分析 → 逻辑片段 → 选帧/拼图 → staging → Realm。

**离线两遍**：

1. 低分辨率分析遍：完整解码、差异/声学分析、ASR 音频块、逻辑边界、代表帧时间戳。
2. 原图遍：按 GOP/时间戳批量定位，原分辨率质量筛选、可选 OCR、拼图；全部完成后返回 manifest。

不可 seek 输入不能 process；离线默认通过暂停解码施加背压，不丢分析帧。

片段发布前导出独立媒体，失败只影响媒体、不丢图片/ASR/segment：

- 每个源有音轨的片段导出 16 kHz 单声道 `audio.wav`（`image` 模式也导出）；
- `mixed` 且满足活动比例/最短时长的片段另导出 `clip.mp4`（H.264；源有音轨时 AAC）；
- 每个 operation 在自然结束/完成时导出完整 `media/full_audio.wav`；
- 源无音轨或导出失败写 `missing` / `degraded`，不生成伪造静音。

### 10.2 分段与静止合并

- 处理块有 min/max duration，限制内存和延迟；逻辑片段可以跨多个处理块续期。
- 全局硬切优先切段；低运动/静音点用于达到 max 时的软切。
- 每个分析帧保留 `global_change/local_change/motion/text_change` 和源时间戳。
- 绝对阈值与滚动 median/MAD 自适应取安全上限，双阈值滞回防止抖动。
- 连续块无有效视觉、语音或声学变化时，只延长逻辑片段 end_ms，更新心跳，不重复拼图/投递。
- 画面静止但有新语音/声音事件时，可复用代表帧形成新逻辑片段。
- 源时间使用每操作单调毫秒时间轴；另记录 wall-clock 与原始 PTS。断流/重开不补帧、不伪装连续。

### 10.3 差异级联

1. 缩小灰度图、pHash、HSV 直方图：全局突变。
2. 网格 SSIM/像素差：局部变化面积与区域。
3. 仅不确定区间启用 Shi-Tomasi + Lucas-Kanade 稀疏光流，估计镜头一致运动。
4. screen 默认对候选帧/高变化区域 OCR，文本差集用于选帧去重；不做逐分析帧 OCR。
5. 每阶段独立开关；关闭或失败时对应规则不生效并记录，不伪造零变化。

### 10.4 选帧与拼图

- 候选：段首/段尾、变化峰值、重要变化前后、时间覆盖缺口。
- 近重复归并后在组内按模糊、曝光、文字清晰度择优。
- 贪心和已选集合比较差异增益，满足最小时间间隔；稳定片段允许只有一帧。
- 规则网格按帧数、宽高比、最小格尺寸和最大画布像素计算；时间顺序从左到右、从上到下。
- 每格等尺寸、等比缩放/补边；独立标签栏写序号与时间，不遮挡内容。
- 低于最小可读分辨率时减少代表帧并重算布局，不无限缩小。
- 原帧单独保存，summary 中列出对应 VFS URI。

### 10.5 声学、背压与错误

- 音频统一 16 kHz 单声道；VAD、静音比例、RMS/峰值、动态范围、频谱质心/通量、onset 独立配置。
- 派生事件只描述语音起止、长静音、突发响度、持续背景声、明显节奏变化。
- 实时过载依次降低分析 fps、跳过光流/OCR、减少代表帧/分辨率；自动降级可关闭。
- metadata 记录 dropped_frames、audio_gap、asr_missing、actual_analysis_fps、disabled_stages、degraded_reasons。
- 可选阶段连续失败默认 3 次后停用；核心解码/无有效帧/拼图失败终止 watch。
- 单次失败不连坐其他块；取消优先，不做无限重试。

## 11. Source 实现

### 11.1 FFmpeg / Camera

- FFmpegSource 使用受管子进程解码，帧与音频在 VideoProcessor 内消费；启动时验证 ffmpeg/ffprobe 可用性。
- 文件先 probe 时长、流信息与可 seek 性；网络流走 watch，不假装离线。
- CameraSource 使用 OpenCV/Windows Media Foundation 后端，音频不可用时明确标记，不伪造系统声音。
- Source 只输出内部帧/音频块与元数据，不理解 VFS、Agent 或分段策略。

### 11.2 Windows Screen

- `screen://N` 捕获指定显示器。
- `screen://process/<root_pid>` 用 psutil 动态维护后代 PID，用 Win32 枚举可见顶层窗口。
- 选择进程树最近活跃窗口，使用 Windows Graphics Capture（pywinrt 的 `create_for_window(hwnd)`，即 `GraphicsCaptureItem.TryCreateFromWindowId` 的 HWND 互操作入口）捕获；焦点切换记录为窗口切换事件。
- 不用全屏 union crop 替代进程窗口，避免遮挡窗口泄露。
- 音频通过 WASAPI process loopback 一次激活根 PID，并用 `INCLUDE_TARGET_PROCESS_TREE` 自动覆盖整棵进程树；进程增减不需要逐 PID 重建混音；无音轨时记录原因。
- 原生参考：Microsoft [process loopback params](https://learn.microsoft.com/en-us/windows/win32/api/audioclientactivationparams/ns-audioclientactivationparams-audioclient_process_loopback_params)、[window capture item](https://learn.microsoft.com/en-us/uwp/api/windows.graphics.capture.graphics.captureitem.trycreatefromwindowid)。
- 非 Windows 或不支持 process loopback 的系统明确抛 UnsupportedPlatformError，不降级成泄露其他窗口的全屏截图。

## 12. 文件改造清单

### 新增 `packages/liorium-video`

- `pyproject.toml`：依赖 core/vfs/realm_base/core_tool/processor/speech；CV、OCR、Windows capture extras。
- `src/liorium/video/__init__.py`：导出 `StreamRealm`。
- `config.py`：宿主 Policy、Agent Options、两个内置 Profile、校验与 resolved snapshot。
- `models.py`：Watch/Segment/ProcessResult/音视频条目等可序列化模型；metadata v3 的 `media_kind` / `video` / `audio` 与 manifest 的 `full_audio_uri`。
- `api.py`：execute 白名单方法，校验后委托 Realm。
- `realm.py`：生命周期、同源去重、delivery gate、ASR 调度、媒体与完整音轨发布、execute 注册、清理任务。
- `store.py`：staging/publish、原子写、磁盘索引、TTL/配额（含媒体）、懒惰 VFS 投影。
- `processor.py`：VIDEO Processor、流式协议适配、取消检查、逐段媒体与完整音轨导出。
- `pipeline.py`：处理块/逻辑片段、差异、选帧、拼图、声学与降级；`output.mode` 与 `media_kind` 判定。
- `sources.py`：FFmpeg/Camera 与 Source 公共数据形状。
- `windows_screen.py`：进程树、WGC、WASAPI 适配，非 Windows 惰性导入。
- `docs/STREAM.md`：Agent 可读接口、配置和 VFS 指南。

### 修改现有模块

- `liorium-processor`：protocol、worker、manager、base、公开导出与测试。
- `liorium-speech`：TranscriptSegment、local/remote 时间戳解析、provider override 与测试。
- `liorium-core`：ContextItem 的 images/videos/audios 与相关审计序列化。
- `liorium-agent`：Entry/push/AUTO/ContextChannel/loop、RealmHost、runtime/tools 纯引用透传、image/video/audio_ref(s) 临时模型解析、provider 能力矩阵与显式降级、compact 处理。
- `liorium-realm-base`：RealmHost/RealmContext push 的 images/videos/audios/key 契约，以及内部 AUTO 推送扩展。
- `liorium-core-tool`：`stream://` read 路由、VFS Image/Binary → image/video/audio_refs 与读取测试。
- `liorium-agile`：PushEntry/context/muted 的媒体引用传递与回归测试；视频内部推送不经过其裁决。
- 根 `pyproject.toml`：workspace、force-include、`tool.uv.sources`、dev/video extras。
- `tests/test_architecture.py`：video 依赖白名单。
- `docs/ARCHITECTURE.md`、`docs/design/event-stream.md`、`docs/design/vfs-output-mw.md`：新依赖和入站媒体语义。
- profile 示例只声明 StreamRealm 和宿主策略，不给人暴露算法调参义务。

## 13. 实施顺序与验证

### P1 Processor 基础设施

完成多实例、实例配置、setup 隔离、流式 item、协作/强制取消。

验证：真实子进程两个 VIDEO 实例不同配置并行；item 顺序；单实例取消不影响另一实例和 shared ASR；取消超时 kill；setup 同指纹复用/异指纹隔离；旧单请求测试全绿。

### P2 ASR 与媒体入站

完成 TranscriptSegment、Provider 转换、图片/视频/音频引用、AUTO 保留、请求期解析与过期降级。

验证：Whisper/FunASR/OpenAI 有时间、无时间 Provider 回退；idle/busy/抢占路径模型收到媒体；
AUTO pending 同 id 原位替换且已物化历史不变；VFS read 后 OutputStore 无新增项，媒体引用源消息及
审计不含 bytes/data URL；Gemini 音视频、OpenAI 音频、未知 provider 显式降级；删除文件后回合继续；
Agile 普通媒体推送不丢引用。

### P3 SegmentStore 与纯 pipeline

完成磁盘存储、VFS 投影、TTL/配额、可配置算法和离线/实时核心。

验证：合成帧覆盖硬切、局部 UI 变化、镜头运动、静止跨块、文字变化、选帧预算、拼图最小尺寸；各阶段关闭后无对应计算；实时过载和离线背压；TTL 实际删除文件，VFS 不缓存，staging 不公开。

### P4 Source 与 StreamRealm

完成 FFmpeg/Camera/Screen、watch/process/unwatch/list/status/profiles、ASR 合并、delivery gate。

验证：

- `watch` 同源拒绝、多源并行、改参只能重建、unwatch 强取消。
- 实时使用 MAJOR+AUTO，无 BATCHED；装配 Agile 也不能 Mute/Escalate 视频通知；手工 muted 会释放 gate；空闲开回合、忙碌注入、通知超界有 omitted。
- 离线 process 全程零 push，一次返回 manifest；Agent 可按 URI 读拼图/原帧/音频/视频，read 不复制进 OutputStore，TTL 后同 URI 与待模型请求都安全降级。
- 逐段 `audio.wav`、mixed `clip.mp4`、完整 `media/audio.wav` 均可读；无音轨时显式 missing，不伪造静音。
- ASR 有/无时间、部分完成、迟到更新、失败降级、取消后迟到结果丢弃；ASR 文本与音频媒体互不替代。
- FFmpeg 生成的短视频 + 合成音轨 + 假 ASR 端到端跑通。
- Windows 手动/标记集成测试验证 camera、显示器、进程树窗口切换、子进程音频与遮挡隔离；CI 用 fake/native adapter 覆盖状态机。

### P5 文档与最终回归

运行上述改动模块及调用方的窄测试、架构守卫和 ruff；补充 Windows 实机结果。文档只记录公共行为和配置，不写实现工作日志。

## 14. 完成标准

- Agent 仅用 `execute` 和 VFS 就能完成实时观察、停止、改参重建、离线处理、细看原帧、按需听音频/看视频。
- 所有重计算在受管 Processor；图片/视频/音频不跨进程返回 bytes、不常驻 OutputStore/VFS。
- `image` / `mixed` 的媒体契约稳定：逐段音频、动态段 clip、完整音轨都可寻址；无源音轨或导出失败显式可见。
- 实时没有定时合批和静止轮询唤醒；离线没有任何自动模型触发。
- 多 watch 配置、取消、故障互不影响；现有 Processor 默认行为不破坏。
- ASR 有无时间均工作；所有降级、丢失、过期都可见且不伪装完整；音频媒体不等同 ASR 文本。
- 文件过期真实删除；历史中的图片/视频/音频引用安全降级。
- 原生媒体支持边界由 provider 矩阵或显式覆盖决定，未知 provider 不猜测能力。

## 15. 非阻塞默认值（实施时可调，无需重新追问）

| 项 | 默认值 |
|---|---|
| 分析帧率 | screen 2 fps；generic/camera 4 fps；宿主硬上限 16 fps |
| 处理块 | min 2 s，max 12 s；逻辑片段不受 max 强制重复发布 |
| 代表帧预算 | screen 最多 9；generic 最多 6；由拼图可读性进一步收紧 |
| 拼图 | WebP，默认最大约 2M 像素；screen 目标格宽 640 px，标签不遮图 |
| 输出模式 | 默认 `image`；`mixed` 需显式开启，动态段门槛 20% 活动帧、最短 1000 ms |
| 媒体 | 逐段 WAV 16 kHz mono；clip H.264/AAC；单 clip 上限 256 MiB、单音频上限 64 MiB |
| 实时 ASR 宽限 | 3 s；离线等待所有已调度 ASR 成功或明确失败 |
| 通知 gate | 每 watch 未 delivered 4 条、待 push 4 条 |
| 保留 | 默认 60 分钟、每操作最多 200 段；Agent 只能低于宿主硬上限 |
| 宿主资源 | 默认最多 4 个活动 watch、2 GiB stream 磁盘配额 |
| 连续失败 | 可选阶段 3 次后停用；核心失败直接终止 |
| watch 启动 | 等 Source ready，默认 30 s；模型安装不隐藏在无限 watch 等待中 |
| 进程树窗口 | 最近活跃可见顶层窗口；无窗口时输出空画面状态而非其他进程内容 |
| 原始数据 | 不保留完整输入文件；只保留分段媒体与完整音轨；ASR 临时块转写/取消后删除 |

## 16. 风险与处理

- **Windows 原生差异**：WGC/WASAPI 版本和权限差异必须显式报错；不以全屏裁剪或无声成功冒充支持。
- **OCR 成本**：仅 screen 默认启用且只跑候选/变化区域；连续失败自动降级。
- **长离线任务**：`process` 是一次 await，由 execute 的显式 timeout 控制；VFS 只在完成后给 manifest，避免半成品被当最终结果。
- **模型上下文**：离线不内联全部媒体；实时通知有界，压缩识别 image/video/audio_ref，媒体按需读取。
- **隐私与过期**：宿主限制进程/来源，VFS 只读，硬删除不 pin；模型提供方收到媒体仍属于既有 Provider 信任边界。
- **复杂度控制**：不实现热更新、共享采集、跨源拼图、词级对齐、音频分类和额外 Source 插件层。

## 17. 限制

- Windows 专用能力依赖 WGC/WASAPI 与系统版本；不满足时显式报错，不退化成全屏截图或静音成功。
- `screen://N` 的系统音频是默认渲染端点的全局混音，可能包含其它应用；需要隔离时用进程树捕获。
- 摄像头依赖 OpenCV/Windows Media Foundation；未安装时明确不可用。
- 不支持词级 ASR、说话人分离、音乐/掌声等语义分类、热改参、跨源拼图或共享采集 broker。
- `process` 只接受本地有限可 seek 文件；网络流走 `watch`。

## 18. 验证范围

本地视频 process/watch 媒体矩阵、逐段/完整音频、原生引用与显式降级、图片路径已覆盖；浏览器/前端与
Windows 硬件相关能力仍按各自环境验收。全仓回归、发布构建与真实环境验收不在本文承诺，以仓库当前
测试和发布检查为准。
