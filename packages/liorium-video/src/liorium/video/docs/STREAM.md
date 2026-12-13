# 视频理解：`watch` / `process` 与 `stream://`

`liorium.video` 把持续视频源与有限视频文件变成 Agent 可读的片段：内容自适应切段、多信号代表帧、
规则拼图、逐段媒体、声学指标与可选 ASR，并把结果放在只读 `stream://`。重计算全部在受管
`VIDEO` Processor 子进程；图片、视频与音频都以引用入站，模型请求发出前才解析。

输出默认 `output.mode="image"`：每个片段以拼图/代表帧为主，源有音轨时仍保留逐段
`audio.wav`。`output.mode="mixed"` 只把真实持续活动且达到时长门槛的片段标成 `video`，
为它们生成 H.264 `clip.mp4`；静态/低活动片段仍然只有图片与音频。

## 1. 安装与宿主

```powershell
pip install "liorium[video]"          # numpy + Pillow
pip install "liorium[video,video-capture]"  # 另含 OpenCV / OCR / 采集辅助
```

FFmpeg / ffprobe 必须在 PATH（本地文件与网络流）。Windows 屏幕捕获使用 WGC
（build 17763+）；`screen://N` 同时用 WASAPI 采集默认渲染端点的**全局系统声音**，
`screen://process/<pid>` 用进程树环回（build 20348+）。不满足时明确抛
`UnsupportedPlatformError`，不会退化成全屏截图或静音成功。

宿主在 realm 配置里装配 `liorium.video:StreamRealm`，至少提供 `core.execute` 能力（通常由
`CoreToolRealm` 提供）。`StreamRealm.Config` 是 `HostPolicy`，控制：

- 允许的 source scheme、ASR Provider、进程根 PID 范围；
- 最大活动 watch、分析帧率/帧预算/拼图像素、队列硬上限；
- 单个 clip 与音频文件的字节上限、保留时长/段数/磁盘配额、启动与取消超时。

Agent 只能在这些硬上限之下调参。未知字段、越界或超限整次拒绝，不静默截断。

## 2. 实时：`watch`

```python
watch = await modules.stream.watch(
    "screen://0",
    profile="screen",
    options={
        "ocr": {"enabled": True},
        "output": {"mode": "mixed"},
        "retention": {"seconds": 1800},
    },
)

await modules.stream.watch("camera://0", profile="generic")
await modules.stream.watch("screen://process/1234", profile="screen")
```

- `watch` 校验配置、启动独立 `VIDEO` 实例、等 Source ready 后返回；**不等待首段**。
- 同一 Agent、同一标准化源只允许一个活动 watch；重复时整次拒绝，错误含现有 `watch_id`。
- 配置创建后不可变。改参必须先 `unwatch` 再新建；内容缺口是预期代价。
- `await modules.stream.unwatch(watch_id)` 停止采集、取消流式调用、回收该实例；已发布片段保留至过期。
- `await modules.stream.status(watch_id)` / `list()` / `profiles()` 查看状态、活动源和可调范围。

实时片段通过内部 `MAJOR + AUTO` 入站：空闲立即开回合，忙碌在安全点注入当前回合；不走
`BATCHED`，也不经过 Agile 的 Mute/Escalate 裁决。通知队列有界，溢出会丢弃最旧通知、保留磁盘
结果，并在下一条实际投递的文本里列出遗漏时间范围。回合结束时释放已被注入 context 的通知额度；
否则 `AUTO` 通知会等到下一次模型安全点才收到 `delivered`，空闲期间 gate 会停发。

## 3. 离线：`process`

```python
result = await modules.stream.process(
    "file:///D:/media/demo.mp4",
    profile="generic",
    options={
        "output": {"mode": "mixed"},
        "asr": {"enabled": True, "provider": "whisper"},
    },
)
# result["manifest_uri"] == "stream://results/<process_id>/manifest.json"
```

`process` 只接受本地有限、可 seek 文件；不可 seek 网络流请用 `watch`。它等待完整处理与全部已
调度 ASR，只返回有序 VFS 清单，**不调用 `push`、不触发模型回合**。返回的 manifest 含
`segments[]`（各自的 `media_kind` / `video_uri` / `audio_uri`）与 `full_audio_uri`；音频与
视频不会自动送进模型，Agent 需要时用 `read` 按 URI 取引用。长任务由 execute 的显式 timeout
控制。处理期间 `VIDEO` Processor 每 10% 或 10 秒写一条日志：百分比、已处理/总时长、帧数、
帧/秒与 `x 实时`；结束时写平均速度汇总。

## 4. 读取结果

```text
stream://profiles/{screen,generic}.json
stream://watches/<watch_id>/status.json
stream://watches/<watch_id>/media/audio.wav          # 自然结束后的完整音轨
stream://watches/<watch_id>/segments/<segment_id>/
  contact_sheet.webp
  metadata.json
  summary.md
  audio.wav                                          # 源有音轨时
  clip.mp4                                           # 仅 media_kind=video
  frames/<timestamp_ms>.webp
  full_resolution/<timestamp_ms>.png
stream://results/<process_id>/manifest.json
stream://results/<process_id>/summary.md
stream://results/<process_id>/media/audio.wav        # 处理完成后的完整音轨
stream://results/<process_id>/segments/<segment_id>/...
```

音视频与图片一样只以文件形式存在：`read` 音频/视频返回 `audio_refs` / `video_refs` 纯引用，
不返回 base64；真正读盘与编码只发生在该次模型请求。`audio.wav` 是 16 kHz 单声道 PCM 的
可回放媒体，不是 ASR 文本，也不等同于内部 VAD 转写块。`mixed` 片段若带音轨，`clip.mp4`
是 H.264 + AAC；源没有音轨时不会生成伪造静音，`clip.mp4` 标记 `has_audio=false`。

整次操作只有一份完整音轨：watch 在源自然结束时、process 在全部处理完成后发布为
`media/audio.wav`，URI 分别出现在 `status.json` 的 `media.full_audio_uri` 与
`manifest.full_audio_uri`。`unwatch` / 取消中的 watch 不发布完整音轨，已发布的分段媒体仍保留；
没有源音轨或导出失败时该字段为 `null`，逐段的缺失/降级记录在各自的 metadata，实时通知也会
列出。逐段媒体导出失败不会丢掉图片、ASR 或整个 segment，只会让该段的 `audio` / `video`
为 `null` 并记录原因。

`results/<process_id>/summary.md` 是整次 process 的总摘要：按 60 秒聚合为章节，每章列出
代表帧链接与 ASR 文本；`manifest["summary_uri"]` 指向它。逐 segment 细节仍在各自的
`summary.md` / `metadata.json`，总摘要不逐段罗列。

用 `read` 按需查看：`manifest.json` 先给总览，拼图用于快速扫读，`frames/` 用于细看，
`full_resolution/` 只在需要逐像素检查时读。`full_resolution/*.png` 与拼图中的每一格一一对应，
是从解码帧直接写出的无损 RGB PNG（不缩放、不调色、不二次压缩）；`frames/*.webp` 仍是有损预览。
不要一次读完所有原帧或原图。VFS 图片返回 `image_refs`，音视频返回 `video_refs` / `audio_refs`；
真正读取/缩放/base64 只发生在该次模型请求，媒体字节不写入 OutputStore、checkpoint 或事件帧。
过期、删除或解码失败时以文本提示替代，回合继续。

`metadata.json` 是 v3：除时间轴、源、帧列表、ASR、声学指标、配置/处理版本、降级与缺失、
丢弃统计、创建与过期时间外，还记录媒体：

```text
media_kind: "image" | "video"
video: {file, width, height, duration_ms, format:"mp4", codec:"h264", size_bytes, has_audio} | null
audio: {file, duration_ms, sample_rate:16000, channels:1, format:"wav", size_bytes} | null
```

`manifest.segments[]` 用 `media_kind` / `video_uri` / `audio_uri` 指向这些文件；watch 的
`status.json` 用 `media.full_audio_uri` 指向完整音轨。每个 `frames[]` 条目带
`full_resolution`（相对路径）与 `full_resolution_bytes`；旧 metadata 可能没有这些字段。
`status.json` 放高频进度；不要轮询等待，也不要重复 watch 同一来源。

### 4.1 原生音视频入站

实时通知里的媒体是引用，不是字节：图片进 `images`；`media_kind=video` 的片段把
`clip.mp4` 放进 `videos`，只有 `audio.wav` 的图片片段把它放进 `audios`。process 不推送，
Agent 通过 `read` 读取 manifest 或文件，`read` 返回 `video_refs` / `audio_refs` 纯引用。

这些引用随 user/context 消息落成私有 `video_ref` / `audio_ref` 块，由 agent 的 `mm_bridge`
在该次模型请求发出前解析；源消息、checkpoint、OutputStore 与事件帧里都只有 URI。provider
边界是显式的：

- Gemini：原生视频与音频；可用时走 Files API，失败回退 inline。
- OpenAI：原生音频（WAV / MP3）；视频不支持，降级为文本。
- 其它或未知 provider：默认降级为“当前模型不支持原生视频/音频”的文本，不猜能力。
- 自定义兼容模型：用 `ImageOptions.native_video` / `native_audio` 显式开启；无 Files API
  时仍受 `max_request_bytes` 请求体上限约束。

过期、删除、格式不支持、超出请求预算或 provider 不支持时，都保留原 segment 文本并插入
一条明确的替代说明，不使回合失败。音频是可回放媒体，ASR 文本只在 metadata/通知的 `asr`
字段；不要把 `audio.wav` 当成转写结果，也不要因为没有 ASR 文本就认为没有音频。

## 5. Profile 与算法

`profiles()` 返回两个内置模板：

| Profile | 分析帧率 | 默认侧重 | 代表帧 |
|---|---|---|---|
| `screen` | 2 fps | 局部差异、OCR、文字清晰度；光流关 | 最多 9 |
| `generic` | 4 fps | 全局变化、相机运动；OCR 关 | 最多 6 |

硬切使用独立的 `scene_change`（像素差 + 直方图，不含 pHash），并要求变化覆盖
`global_change.min_cut_area` / `min_cut_top_area` / `min_cut_regions`（至少上部 3/5
也要变化）。字幕条、局部 UI 更新只触发 OCR / 选帧，
不会切开 segment。`screen` 默认在变化结束后静默 `segment.settle_ms=800ms` 才切，
且 `cut_on_activity_start=false`：动画/打字机结束时取稳定帧，而不是在动画开始时先切一刀。
静坐/静止段只留一张代表帧，挥手/走动段分配多帧；短暂停顿不会切碎。`screen` 默认
`segment.min_ms=3000`；短于该值的离线段会并入前一段。离线片段首尾相接，后一段 start
就是前一段 end，不再留 250ms 的空洞。离线 `frames.max_total` / `frames.per_minute`
限制整次 process 的总帧预算：静止段 1 帧，动态段最多 4 帧。

游戏打字机/动画可以在创建 watch 时由 Agent 显式控制：

```python
await modules.stream.watch(
    "screen://process/1234",
    profile="screen",
    options={"segment": {
        "settle_ms": 800,
        "cut_on_activity_start": False,
        "typewriter": True,   # False = 纯文字变化不重置 settle
    }},
)
```

`typewriter=true` 需要 OCR 可用；OCR 失败时只依靠像素变化 settle。配置创建后不可变，
改参必须先 `unwatch`。

选帧会先裁掉底部 `frames.subtitle_band`（默认 22%）再比较画面：只换字幕的帧归并为
一张代表帧，不再因为 OCR 文本变化各占一帧。归并同时检查低分辨率灰度的平均差、
灰度 p99 与饱和度 p99；`frames.near_duplicate_distance` / `near_duplicate_peak` /
`near_duplicate_saturation` 控制阈值；局部活动明显时使用更严格的
`frames.near_duplicate_motion_distance`，挥手过程不会被平均差并成一帧。新物体、新场景
仍保留为独立代表帧；首尾帧也只在画面确有差异时插入。离线第二遍用单次帧迭代定位候选，
避免逐时间戳启动 ffmpeg。拼图最多 4 格，多帧按 2x2/2x1/1x2 宫格排布并尽量接近 1:1，
不再拼成横向长条；单帧仍是单张图。

`options` 与 Profile 深合并：字典逐层合并，数组和标量整体替换。主要分组：

- `analysis_fps`、`output`、`segment`、`global_change`、`local_change`；
- `flow`（可选 Shi-Tomasi + Lucas-Kanade，缺 OpenCV 显式降级）；
- `ocr`（只跑候选/高变化帧；`screen` 默认 `chi_sim+eng`）、`frames`、`collage`；
- `acoustics`（16 kHz VAD/响度/频谱/onset，不做音乐/掌声等语义猜测）；
- `asr`（Provider、VAD 间隙/预卷、10–20s 目标块、超时二分、并发）、`retention`、`notifications`。

`output.mode` 默认 `image`，可选 `mixed`。mixed 中只有活动帧比例达到
`output.mixed_min_activity_ratio`（默认 0.20）且时长达到
`output.mixed_min_duration_ms`（默认 1000ms）的片段才是 `video`；其余仍是 `image`。
`output.image_active_max_ms`（默认 3000ms）约束持续活动的软切目标，不把静态段切碎。
模式只决定是否生成 `clip.mp4`，逐段 `audio.wav` 与整次完整音轨不受影响。

ASR 不再按 0.5s/1s 音频块逐块调用：离线与实时都先过 VAD，优先在句间停顿闭合，
单块不超过 `asr.max_block_ms`（默认 20s）；超时会在中间二分 WAV 后重试。离线 ASR
使用全时间轴 VAD，句子允许跨 segment 边界，再按最大重叠归到某一段；不再按 segment
首尾裁切音频。这些 VAD 块是 ASR 内部临时文件，不是 VFS 的逐段 `audio.wav` 或完整音轨；
转写结束或取消后按临时资产清理。

`asr.concurrency` 控制单次 process / watch 的 ASR 并发。process 的所有 segment 共享
一个信号量并发转写，不逐段串行等待；未显式设置时按 Provider 决定：
DeepSeek 为 **40**，其它 Provider 为 4；显式值优先（1–128）。日志会输出
`ASR 开始`、按 10% 或 5 秒节流的 `ASR 进度: done/total`、以及最终 `ASR 完成`
与失败数，便于观察 40 并发下的实际推进。

OCR 中文需要
Tesseract 的 `chi_sim.traineddata`；缺失时记录明确降级，不静默返回空文本。
安装后可先用 `tesseract --list-langs` 确认 `chi_sim` 与 `eng` 都在，再启用 `screen` profile。

可选阶段失败会降级并记录，连续失败后停用；核心解码、无有效帧或拼图失败终止 watch。所有缺失、
降级和丢弃都在 metadata / status 可见，不伪装成完整结果。

## 6. 生命周期与隐私

- 不保存完整输入文件或原始视频；只保留分段媒体（拼图、代表帧、`audio.wav`、`clip.mp4`）
  与自然结束/处理完成时的完整音轨。ASR 内部 VAD 块在转写结束或取消后清理。
- 结果按 TTL、段数和磁盘配额硬删除；分段媒体与 `media/audio.wav` 都计入配额，先删最旧
  published，活动 staging 不暴露、不按 TTL 删。
- 历史与 pending 中的图片、视频、音频引用都不 pin；过期后同 URI 安全降级为显式文本，
  回合继续。
- 不实现热改参、共享采集 broker、跨源拼图、词级 ASR、说话人分离或自定义 Source 插件。
- Windows 进程树捕获只选最近活跃的可见顶层窗口；不用全屏 union crop 泄露遮挡窗口。
- `screen://N` 的系统音频是默认渲染端点的全局混音，可能包含其它应用的声音；需要进程隔离时
  用 `screen://process/<pid>`。
