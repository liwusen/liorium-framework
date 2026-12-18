# liorium-video

实时视频流与有限视频理解：`StreamRealm` 注册 execute 模块 `stream`，提供：

- 实时 `watch("screen://0" | "camera://0" | "screen://process/<pid>" | 网络流)`；
- 离线 `process("file:///...")`，只返回 `stream://results/.../manifest.json`，不触发回合；
- 内容自适应分段、多信号代表帧、规则 WebP 拼图、声学指标与带时间戳 ASR；
- `output.mode=image|mixed`：逐段 16 kHz 单声道 `audio.wav`，mixed 的动态段另出 H.264/AAC `clip.mp4`；
- 磁盘 SegmentStore、TTL/段数/配额硬删除、只读 `stream://` 投影；
- 受管 `VIDEO` Processor：实时流式调用、协作/强制取消、每 watch 独立实例。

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
# 结果用 read 查看：
# stream://watches/<watch_id>/segments/<segment_id>/contact_sheet.webp
# stream://watches/<watch_id>/segments/<segment_id>/audio.wav
# stream://watches/<watch_id>/segments/<segment_id>/clip.mp4  # mixed 动态段
```

每个 segment 的 `full_resolution/*.png` 保存拼图每格对应的解码原图，逐像素无损、不缩放；
`frames/*.webp` 仍是有损预览。图片以 `image_refs` / 私有 `image_ref` 块入站，模型请求
发出前才解析；bytes 不进入 OutputStore、checkpoint 或事件帧。

每个有源音轨的 segment 都有逐段 `audio.wav`（16 kHz 单声道 PCM），`image` 模式也有；
`mixed` 只把同时满足最短时长与活动比例的真实动态段标成 `video`，并为它们生成
`clip.mp4`（H.264，源有音轨时带 AAC）。`image` 模式不生成 clip，但不会因此丢掉音频。
整次 watch/process 在自然结束或处理完成时还会发布一份 `media/audio.wav` 完整音轨；
被 `unwatch`/取消的 watch 只保留已发布分段媒体。源没有音轨或媒体导出失败时，不会伪造
静音文件，而是在 metadata 与通知里显式标记 `missing` / `degraded`。

`read` 音视频文件返回 `video_refs` / `audio_refs` 纯引用，由 agent 的 `mm_bridge` 只在
该次模型请求里解析：Gemini 支持原生视频与音频，OpenAI 支持原生音频（WAV/MP3），
OpenAI 兼容网关（如 `glm-5.3-flash`）按 `/models` 的输入模态决定，视频用 `video_url`
data URL；无能力的音频降级为显式文本。未知 provider 默认仅图片；兼容模型可用
`AgentSpec.media.video.native` / `AgentSpec.media.audio.native` 显式开启。WAV 是可回放媒体，
不是 ASR 文本；ASR 结果仍在 metadata 与通知里，两者互不替代。安装：

```powershell
pip install "liorium[video]"              # numpy + Pillow
pip install "liorium[video,video-capture]"  # OpenCV / OCR / Windows WGC 采集
```

离线处理会在 `results/<process_id>/summary.md` 生成总摘要，按 60 秒聚合为章节，
列出代表帧与 ASR 文本。选帧会裁掉底部字幕带并归并只改字幕的帧，同时保留真实物体/
场景变化；静止段只留一张图，挥手/走动段用最多 4 帧的方形宫格拼图。

OCR 中文还需安装 Tesseract 与 `chi_sim.traineddata`；`screen` profile 默认使用
`chi_sim+eng`，语言包缺失会显式降级；用 `tesseract --list-langs` 确认 `chi_sim` 存在。ASR 使用 VAD 句子分隔，目标块 10–20 秒，
超时会二分重试；一小时文件不会整段送入 ASR，也不会保留整段 PCM。ASR 并发可配置，
DeepSeek 默认 40，其它 Provider 默认 4；process 的所有片段共享并发池，日志按完成比例输出进度。

FFmpeg / ffprobe 需在 PATH。Windows 屏幕捕获使用 WGC；`screen://N` 同时用 WASAPI
默认渲染端点采集全局系统声音，`screen://process/<pid>` 使用一次 process loopback
（`INCLUDE_TARGET_PROCESS_TREE`，Windows build 20348+）；不可用时明确报错，不退化成
全屏截图或静音成功。离线 `process` 每 10% 或 10 秒在日志输出进度、帧率与实时倍速。

完整接口、VFS 布局、Profile 与限制见 [`src/liorium/video/docs/STREAM.md`](src/liorium/video/docs/STREAM.md)，运行时也可读
`agent://docs/stream/STREAM.md`。
