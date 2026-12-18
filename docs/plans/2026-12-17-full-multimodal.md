# 全模态媒体支持：图片 / 视频 / 音频、File API 与按模态门控

日期：2026-12-17  
状态：已实施（2026-12-17；`glm-5.3-flash` 实测确认视频块为 `{"type":"video_url","video_url":{"url":"data:video/mp4;base64,..."}}`，其它形状被网关拒绝）  
关联：`docs/design/vfs-output-mw.md`、`docs/design/read-tool.md`、`docs/design/execute-runner.md`、`docs/plans/2026-12-09-video-understanding.md`、`packages/liorium-video/README.md`

## 1. 目标与边界

让 Agent 的 `read`、VFS、`OutputStore`、`ToolMMOutput`、`mm_bridge` 对 **image / video / audio** 三种模态一视同仁：

- 输入：磁盘文件、VFS 节点、上传目录、记忆附件、`execute` 产出的媒体都可形成引用；
- 输出：历史与 checkpoint 只存引用，模型请求期按模型能力和用户开关解析成 provider 原生块；
- 传输：provider 支持 Files API 时按模态使用（图片/视频/音频各自判定），失败或无 Files API 时回退 inline 并受请求体预算约束；
- 配置：Profile / `AgentSpec` 用 `media` 块按模态独立控制 `enabled` 与 `file_api`；
- 验证：用本机 `Go::glm-5.3-flash` 做真实多模态测试。

非目标：

- PDF、Office、网页等文档模态；任意的模态不与 `Binary` 合并。
- 音视频完整解码 / 转码 / 抽帧；只做容器签名、MIME 与大小校验，不引入 ffmpeg 依赖。
- 分块上传协议；`ToolMMOutput` 全部走磁盘中转，桥 RPC 不传媒体字节。
- 对未知 provider 按模型名猜测音视频能力；必须由 `/models` 元数据或显式 `native` 打开。

## 2. 已确认决策

| 编号 | 决策 |
|---|---|
| Q1 | 只做 image / video / audio 三种模态；text 不变，其它二进制仍走 `Binary`。 |
| Q2 | 模态开关是**请求期门控**：数据和引用照常保存；模型请求时按开关 + 模型能力决定是否送原生媒体，否则显式文本降级。 |
| Q3 | Profile / `AgentSpec` 用 `media` 块替换旧 `images`，不留兼容别名；旧 `images` 配置在加载期报错。 |
| Q4 | `VfsContent = Union[Text, Image, Video, Audio, Binary]`（封闭联合）；保留 `Image`，新增 `Video` / `Audio`。 |
| Q5 | 真实磁盘媒体统一返回引用（`file://<path>`），不再内联 data URL；`mm_bridge` 请求期解析 `file://`；旧 checkpoint 的 `images` 内联形态仍由桥接层兼容读取。 |
| Q6 | `ToolMMOutput` 统一入口：`put(data_base64, mime="")`、`putFile(path, mime="")`；桥提供 `artifacts.put_media`，删除 `artifacts.put_image`；音视频必须显式给 MIME，校验容器签名，不完整解码。 |
| Q7 | `OutputStore.Artifact` 用统一 `media` 列表；旧 `artifact.json` 的 `images` 字段读回时迁移为 image 项；`/artifacts/<id>` 投影为对应 `Image` / `Video` / `Audio` 节点。 |
| Q8 | 媒体字节与 `artifact.json` 分开：Agent 磁盘 store 写到 `<root>/media/<artifact_id>.<ext>`，`root=None` 的纯内存 store 保留 bytes。 |
| Q9 | 所有 `ToolMMOutput` 媒体经磁盘中转；新增 `putFile`；桥 RPC 仅传路径，`MAX_BODY` 保持 16 MiB；大小硬上限：图片 8 MiB、音频 64 MiB、视频 256 MiB。 |
| Q10 | 模型能力优先解析 Provider `/models` 的 `modalities.input`，回退内置 `api_format` 矩阵，再被 `media.<kind>.native` 覆盖；`enabled` 最终门控；Files API 按 provider 格式 + 模态独立判断，失败回退 inline。 |
| Q11 | `media` 每项字段：`enabled`、`file_api`、`native`；仅图片有 `detail`；删除 `max_per_request`、`max_inline_bytes`；请求体预算统一用 Provider 的 `max_request_bytes`。 |
| Q12 | `/uploads` 投影支持三种模态；磁盘媒体按共享后缀表识别；后缀命中但签名不符时退回二进制文本。 |
| Q13 | 新增 `tests/test_live_multimodal.py`（`@pytest.mark.live`），用 `glm-5.3-flash` 验证图片、视频、音频降级与开关。 |

## 3. 总体架构

```
read(磁盘/VFS/uploads/memory)
  ├─ 磁盘媒体 → {"kind":"multimodal_tool_result", "text":..., "<kind>_refs":["file:///..."]}
  ├─ VFS 媒体 → Image/Video/Audio 节点 → 同一 JSON 引用形态（agent://、uploads://、stream://、memory://、artifact://...）
  └─ 历史/ checkpoint 只保存引用，无 bytes

execute(Python cell)
  └─ toolMMOutput.put(base64) / putFile(path)
       → 写/使用磁盘暂存文件
       → 桥 RPC artifacts.put_media(path, mime, cleanup)
       → 宿主持久化 blob 到 <inbox>/artifacts/media/
       → 返回 artifact://<id> → execute 结果按模态合并 refs

下一次模型请求（mm_bridge，请求期，不写回 state）
  └─ 读取引用（VFS / file://）
       → 校验类型、MIME、大小、图片可解码（Pillow）
       → 检查 enabled + 模型能力（/models 元数据或 native 覆盖或格式矩阵）
       → Files API（按 modality）或 inline（预算）
       → 临时 HumanMessage / 块替换 → provider 原生块
       → 失败/关闭/过期/超预算 → 显式文本提示，回合继续
```

## 4. 详细设计

### 4.1 core 类型与共享媒体识别表

**`packages/liorium-core/src/liorium/core/types.py`**

- 新增 `Video(data: bytes, mime: str)` 与 `Audio(data: bytes, mime: str)`，与 `Image` 相同的 frozen slots 校验（`data` 转 bytes、`mime` 非空）。
- `VfsContent = Union[Text, Image, Video, Audio, Binary]`。
- `content_size` 对三种媒体返回 `len(data)`；`content_kind` 返回 `"video"` / `"audio"`；`content_to_text` 对非 `Text` 返回 `None`。
- `core/__init__.py` 导出 `Video`、`Audio`。

**新增 `packages/liorium-core/src/liorium/core/media.py`**（只依赖标准库）

- 媒体类型：`MediaKind = Literal["image", "video", "audio"]`。
- 后缀 / MIME 表：
  - image：`.png/.jpg/.jpeg/.gif/.webp/.bmp/.svg`
  - audio：`.wav/.mp3/.ogg/.flac/.m4a/.aac/.opus/.webm`（`.webm` 若声明音频按音频处理）
  - video：`.mp4/.webm/.mov/.mkv/.avi`
- MIME → kind 辅助：`media_kind_for_mime(mime)`；`extension_mime(path)`；`normalize_mime(mime)`。
- 签名校验：`detect_signature(data, declared_mime)` 检查 PNG/JPEG/GIF/WebP/BMP/SVG 文本头、WAV(`RIFF/WAVE`)、MP3(`ID3` 或 frame sync)、OGG(`OggS`)、FLAC(`fLaC`)、M4A/MP4/MOV(`ftyp` 及 major brand)、WebM/MKV(EBML)、AVI(`RIFF/AVI `) 等；声明的 MIME 与签名不符即判定不匹配。
- 大小上限常量：
  - `MAX_IMAGE_BYTES = 8 * 1024 * 1024`
  - `MAX_AUDIO_BYTES = 64 * 1024 * 1024`
  - `MAX_VIDEO_BYTES = 256 * 1024 * 1024`
- `media_limit(kind)` 返回对应上限。

### 4.2 VFS 与 `/uploads`

- `packages/liorium-vfs`: 不需要改树模型；`search` 对 `Image/Video/Audio` 经 `content_to_text` 返回 `None` 自动跳过。
- `packages/liorium-agent/src/liorium/agent/runtime/uploads.py`：
  - 用 `extension_mime` / `media_kind_for_mime` 识别上传文件；
  - `_file_node` 的 provider 按 kind 返回 `Image` / `Video` / `Audio`；
  - 目录/节点 description 从“上传图片”改为“上传媒体”，未知后缀不投影；
  - 保持懒加载、只读、`should_be_included_in_search=False` 不变。
- 挂载点仍是 `/uploads`；引用 URI 走通用 `uploads://...`。

### 4.3 `read` 工具

文件：`packages/liorium-core-tool/src/liorium/core_tool/read.py`

- 用 `liorium.core.media` 替换 `IMAGE_EXTENSIONS` / `IMAGE_MIME`。
- `_read_file`（真实磁盘）：
  1. 若后缀映射为媒体 kind，读 bytes 并用签名/声明 MIME 校验；
  2. 校验通过：生成媒体引用 URI `Path.resolve().as_uri()`；
  3. `force_plain_text=True`：保留元数据模板（图片沿用现有逐字文案，音视频按同结构）；
  4. 否则返回 JSON：
     - 图片：`{"kind":"multimodal_tool_result","text":"图片文件: <name> (<n> bytes)","image_refs":["file:///..."]}`
     - 视频/音频：文本为 `视频文件: <name> (<n> bytes)` / `音频文件: ...`，字段为 `video_refs` / `audio_refs`；
  5. 签名不符：不产媒体引用，落入现有二进制文本路径（`[二进制: ...]` 风格保持现行为）。
- VFS 内容分派 `_content_result`：
  - `Image`：现有 `_image_result`，文本 `图片: <name> (<n> bytes)` + `image_refs`；
  - 新增 `Video` / `Audio`：同一形态，文本 `视频: ...` / `音频: ...`，字段 `video_refs` / `audio_refs`；
  - `Binary`：保留 `_binary_result`（其中 MIME 为 audio/*、video/* 且带 uri 时继续产出引用，兼容 memory 旧投影）；
  - `force_plain_text`：`[图片: name]` / `[视频: name]` / `[音频: name]` + 大小 + MIME。
- `_read_artifact`、`_read_memory`、`_read_vfs_tree` 都通过 `_content_result` / 类型分派，保证 `artifact://`、`memory://`、`agent://`、`uploads://`、`stream://` 一致。
- 旧磁盘图片的 `_read_image_file` 内联 data URL 行为删除；不再产生 `images: [{url: data:...}]`。
- 更新 `read` 工具 docstring：说明三种模态都返回引用、`force_plain_text` 降级；不提示 base64。

### 4.4 配置模型与模型能力

**`packages/liorium-agent/src/liorium/agent/spec.py`**

```python
@dataclass(frozen=True)
class ModalityOptions:
    enabled: bool = True
    file_api: bool = True
    native: bool | None = None

@dataclass(frozen=True)
class ImageModalityOptions(ModalityOptions):
    detail: str = "auto"   # auto / low / high

@dataclass(frozen=True)
class MediaOptions:
    image: ImageModalityOptions = field(default_factory=ImageModalityOptions)
    video: ModalityOptions = field(default_factory=ModalityOptions)
    audio: ModalityOptions = field(default_factory=ModalityOptions)
    max_request_bytes: int = 64 * 1024 * 1024
```

- 删除 `ImageOptions`；`AgentSpec.images` 改为 `AgentSpec.media`；`fingerprint()` / `part_fingerprints()` 键从 `"images"` 改为 `"media"`。
- 校验：`max_request_bytes > 0`；`detail in {"auto","low","high"}`；bool 字段类型由 dataclass / pydantic 保证。
- `__all__` / `liorium.agent.__init__` 更新导出：`MediaOptions`、`ModalityOptions`、`ImageModalityOptions`；删除 `ImageOptions`。

**`packages/liorium-profile`**

- `schema.py`：`ModalityConfig(enabled: bool=True, file_api: bool=True, native: bool|None=None)`；`ImageConfig(ModalityConfig)` 加 `detail: Literal["auto","low","high"]="auto"`；`MediaConfig(image, video, audio)`；`AgentProfile.media` 替换 `images`。`extra="forbid"` 保证旧 `images` 字段加载直接报错。
- `build.py`：
  - 构造 `MediaOptions`，`max_request_bytes` 仍由 `resolved.provider.max_request_bytes or 64MiB` 注入（Profile 不暴露该字段）；
  - 将 `resolved.input_modalities` 作为模型能力传入 `create_agent`。
- `ProfileBuild` 新增 `input_modalities: tuple[str, ...]`；`create_agent` 传 `model_input_modalities=self.input_modalities` 给 `LioriumAgent`（该参数由 build 决定，禁止宿主覆盖）。

**Provider 能力发现（`packages/liorium-provider-manager`）**

- `schema.py`：`ModelProvider.model_input_modalities: dict[str, list[str]] = Field(default_factory=dict)`（保留在 `providers.json`，未知字段本来就被 `extra="allow"` 保留）。
- `discovery.py`：
  - `_extract_input_modalities(item)` 读取 `modalities.input`（OpenCode Go 形态）与 `input_modalities`（DeepSeek 形态），规范成非空字符串列表；
  - `model_entry()` 增加 `"input_modalities"`；
  - `auto_load_model_for_provider()` 只填空缺、不覆盖用户手填；`force=True` 时清理不在模型列表中的陈旧项。
- `registry.py`：`ResolvedModel` 增加 `input_modalities: tuple[str, ...] = ()`，从 `provider.model_input_modalities.get(model, [])` 填入。

**CLI / memory 调用点**

- `packages/liorium-cli/src/liorium/cli/profile.py::default_profile()`：`"images": {"file_api": True}` 改为完整 `"media"` 默认块（三种模态 `enabled/file_api/native`，图片带 `detail: "auto"`）。
- `packages/liorium-memory/src/liorium/memory/araya/agent.py`：`ImageOptions` → `MediaOptions`，`spec.images` → `spec.media`；参数名可保留 `images` 兼容函数内语义（内部改为 `MediaOptions`），但不再 import/暴露 `ImageOptions`。

### 4.5 `OutputStore` 与 `/artifacts` 投影

文件：`packages/liorium-agent/src/liorium/agent/runtime/output_store.py`、`agent.py`、`packages/liorium-core/src/liorium/core/ports.py`

- `Artifact`：
  - `media: list[dict[str, Any]]`，元素 `{kind, mime, bytes, data? / file?}`；
  - 删除图片专用 `images` 字段、`image_count`、`content_base64`、`mime_type`（或将其改为通用 `media_count` 等；旧读取路径直接迁移）；
  - `summary()`：按类型返回 `[图片: artifact://id]` / `[视频: artifact://id]` / `[音频: artifact://id]`；`content_type=="multimodal"` 的旧摘要逻辑同步按媒体类型；文本摘要保持逐字不变。
  - `to_dict()`：磁盘模式下媒体条目写 `file` 相对路径 + `mime` + `bytes` + `kind`，不写 base64；`from_dict()` 兼容旧 `images: [{mime, base64}]`，转成 `media` image 项（内存 bytes）。
- `OutputStore`：
  - 新增持久化媒体目录 `<root>/media/`；写入用临时文件 + `os.replace`；
  - 新增 `put_media(kind, *, path=None, data=None, mime, tool_name="", meta=None) -> str`（bridge 调用）：有 `root` 且给 `path` 时流式复制/同卷移动为 `<root>/media/<id>.<ext>`；给 `data` 时写文件；无 `root` 时只接受 `data` 并保存在内存；
  - 保留 `put_multimodal(payload)` 供旧调用/测试：统一接受 `images/videos/audios` 或 `media` 列表并转成 media 项，内部走 `put_media` 等价逻辑；
  - `reset()/clear()` 同时删除 `<root>/media/` 下文件（或对应 artifact 文件）；重新加载时缺失的 media 文件不导致加载失败，后续解析按不可读降级；
  - `ArtifactStore` 协议更新 `put_multimodal` 文档并新增 `put_media` 可选/必需方法（同步更新 `ToolRuntime` 的协议检查与 `OutputStore` 实现）。
- `_mount_artifacts()`（`agent.py`）：
  - 每个 artifact 取其 `media[0]`，按 `kind` 返回 `Image` / `Video` / `Audio` 节点，provider 懒读文件 bytes；
  - 旧多图 artifact 仍取第一项；
  - 文本 artifact 逻辑不变。

### 4.6 `ToolMMOutput`、桥与 `execute` 的磁盘中转

**桥环境（`bridge/server.py`）**

- `BridgeServer.start()` 在临时启动器目录旁创建 `staging` 目录（`_launcher_dir / "media"` 或独立 `mkdtemp`）；
- `env_overlay()` 新增 `LIORIUM_BRIDGE_STAGING=<staging_dir>`；
- `aclose()` 清理 staging 目录；`MAX_BODY` 保持 `16 * 1024 * 1024`。

**桥客户端（`bridge/client/liorium_bridge.py`）**

- `ArtifactsProxy`：
  - 删除 `put_image`；
  - 新增 `put_media(path: str, *, mime: str = "", cleanup: bool = False) -> dict`，调用 `_rpc("artifacts.put_media", {...})`。
- CLI：
  - `artifacts put-media <path> [--mime MIME] [--cleanup]`。
  - 不新增 base64 入口。

**桥服务（`bridge/service.py`）**

- 删除 `artifacts_put_image` 及图片专用限制常量（改用 `core.media.MAX_*`）。
- 新增 `artifacts_put_media(params)`：
  1. `path` 必须是非空绝对路径；`mime` 可选字符串；`cleanup` bool；
  2. 解析 `Path(path)`；必须是普通文件（不是目录；`is_file()`）；不存在/不可读报 `bad_request`；
  3. 读文件头（不整文件读入）确定实际签名；若 `mime` 为空：只允许图片（按签名/后缀识别），音视频必须报 `音频/视频必须显式提供 mime`；
  4. 若声明了 `mime`：必须 `image/* | video/* | audio/*`；必须与后缀/签名匹配；图片用现有 Pillow 校验（无 Pillow 时至少签名校验）；音视频只验容器签名与 MIME 一致；
  5. 检查 `core.media.media_limit(kind)`；超限明确报错（包含 kind / bytes / 上限）；
  6. `cleanup=True` 时必须满足 `path` 位于 `LIORIUM_BRIDGE_STAGING` 之内，否则拒绝（防止误删用户文件）；
  7. 调 `runtime.artifacts.put_media(kind, path=..., mime=..., tool_name="execute", meta=...)`；其中视频/音频可额外记录 `bytes`、`mime`；
  8. 返回 `{id, uri: "artifact://<id>", kind, mime, bytes}`；
  9. `cleanup=True` 且成功后删除暂存文件（失败时也尽力清理，但只限 staging 目录）。
- `artifacts_get` 增加 `media` 元信息（kind/mime/bytes），不再返回 base64；旧 `image_count` 字段删除或改为 `media_count` 并同步调用方。
- `packages/liorium-memory/src/liorium/memory/araya/tools.py::_artifact_fields`：从 `artifact.media` 读取媒体元信息（不再访问 `artifact.images`）；`image_count` 旧字段改为 `media_count` / `media` 列表并更新 araya 测试。

**Python 内核（`runner/python_runner.py`）与执行器**

- `_ToolMMOutputProxy`：
  - 保留 `put(data_base64, *, mime="")`：Python 侧解 base64/data URL → 写入 `LIORIUM_BRIDGE_STAGING` 下临时文件（原子替换）→ 调 `bridge.artifacts.put_media(path, mime=mime, cleanup=True)`；`finally` 清理残留；
  - 新增 `putFile(path, *, mime="")`：转为绝对路径（相对当前 cell cwd）→ 调 `put_media(path, mime=mime, cleanup=False)`；不删除/移动用户原文件；
  - 每次成功把 `{"kind": ..., "uri": ...}` 追加到本次 cell 的 refs；
  - `reset()` 清空；`done` 帧回传结构化 `tool_mm_refs`。
- `ExecResult.tool_mm_refs` 改为 `tuple[dict[str, str], ...]`（或等价结构化类型）；`runner/models.py` 注释更新。
- `core_tool/execute.py`：`_with_tool_images` 改为 `_with_tool_media`，按 refs 的 `kind` 分到 `image_refs` / `video_refs` / `audio_refs`；三类都为空时返回原文本；否则返回 `{"kind":"multimodal_tool_result","text":..., ...非空 refs 字段}`。
- `agent/runtime/tools.py::_summarize_result`：识别三类 refs 与旧 `images/videos/audios`；已是纯引用形态不重复入 OutputStore；内联多模态结果存储时按模态计数/摘要。
- 更新 `BRIDGE.md`、`EXECUTE.md`、`execute-runner.md`。

### 4.7 `mm_bridge` 与媒体 Files API

**重命名与传输层**

- `runtime/image_transport.py` → `runtime/media_transport.py`（同步改所有 import；不保留旧文件/旧类名）：
  - `ImageTransport` → `MediaTransport`；`build_image_transport` → `build_media_transport(model, media_options, *, cache_path, api_format)`；
  - transport 声明支持模态：
    - `OpenAIResponsesTransport`: 仅 `image`（`files.create` vision → `{"type":"input_image","file_id":...,"detail":...}`）；
    - `AnthropicFileTransport`: 仅 `image`（`{"type":"image","file_id":...}`）；
    - `GeminiFileTransport`: `image` / `video` / `audio`（`{"type":"file","file_id":uri,"mime_type":mime}`；视频等待 ACTIVE，失败回退 inline）；
  - 缓存键改为 `{namespace}:{kind}:{normalize_mime}:{sha256}`，避免同字节跨模态/跨 MIME 串用；
  - `_extension` 使用 `core.media` 的扩展名表。

**`runtime/middleware/mm_bridge.py`**

- 构造参数改为 `media_options: MediaOptions`、`media_capabilities: Sequence[str] | None`、`media_transport`；`api_format`、`vfs` 保持；`on_image_dropped` → `on_media_dropped`（`agent.py`、`middleware/__init__.py` 同步）。
- 能力判定 `_supports(kind)`：
  1. `media_options.<kind>.enabled` 为 `False` ⇒ `False`（记录“配置关闭”原因）；
  2. `media_options.<kind>.native` 非 `None` ⇒ 直接取该值；
  3. `media_capabilities` 非空 ⇒ 将其 MIME 规范成 kind 集合（`image/*` → image，`video/*` → video，`audio/*` → audio），按集合判定（`text` 忽略；无对应类型即不支持）；
  4. 否则回退内置矩阵：
     - `google_gemini` / `google_genai` / `google`: image/video/audio 全开
     - `openai_chat`: image + audio（`input_audio` wav/mp3）；video 关
     - `openai_responses`: image + audio（inline）；video 关
     - `anthropic_messages`: 仅 image
     - 其它 / `None`: 仅 image
- 解析顺序（`_resolve_ref` / `_resolve_media_ref` 合并为通用 `_resolve_ref(uri, kind, ...)`）：
  1. 取媒体：`file://` → 解码本地路径读 bytes，用 `core.media` 重新校验签名/MIME/大小（读后文件变化或坏文件 → 不可读降级）；其它 URI → `resource_vfs_path(uri)` 读 VFS，接受 `Image`/`Video`/`Audio`（兼容 `Binary` 且 MIME 属于该 kind）；读取失败/类型不符 → 不可读文本；
  2. 若能力关闭/不支持：显式文本（模型不支持：图片新增 `（当前模型不支持图片输入）`，视频/音频沿用现有 `（当前模型不支持原生视频/音频）`；配置关闭：`（图片输入已在配置中关闭）` / `（视频输入已在配置中关闭）` / `（音频输入已在配置中关闭）`），不写 `_resolved`；
  3. Files API：`media_options.<kind>.file_api and transport supports kind and _files_api_active()` ⇒ `transport.resolve(data, mime, kind=kind, uri=uri)`；成功返回块并记入请求内缓存 / 词法 `_resolved`；
  4. 回退 inline：
     - image：Pillow 校验（无 Pillow → `IMAGE_UNSUPPORTED_TEXT`）；缩放/压缩同现状；块 `{"type":"image_url","image_url":{"url": data_url}}`；
     - Gemini video/audio：MIME 不在 Gemini 支持列表 → 明确文本；否则 `{"type": kind, "base64": ..., "mime_type": mime}`；
     - OpenAI 兼容/OpenAI Chat audio：wav/mp3 → `{"type":"input_audio","input_audio":{"data":..., "format":"wav|mp3"}}`，其它 mime 不支持；
     - OpenAI 兼容 video：待 `glm-5.3-flash` 探测；预期 `{"type":"video_url","video_url":{"url":"data:<mime>;base64,..."}}`；若探测失败/网关拒绝则降级文本，不猜其它格式；
     - 其它 provider 在显式 `native` 打开音视频时：使用通用 `{"type": kind, "base64":..., "mime_type": mime}`（与现有测试/约定一致）；
  5. 预算：仅当本次解析没有成功走 Files API 时，`inline` 体积计入 `_RequestBudget(max_request_bytes)`；超预算 → `[图片/视频/音频超出请求预算: uri]` + `_note_drop` + 缓存失效；
  6. 失败/不可读/不支持/关闭都返回文本块，原 segment 文本保留，回合继续。
- 请求期临时消息：
  - `HumanMessage` 中的 `image_ref/video_ref/audio_ref` 块按上述解析为原生块或文本块；
  - `ToolMessage` 的 `*_refs` 追加一条临时 `HumanMessage`（只存在于该次 request）；**新路径临时消息只放解析出的媒体块/失败提示，不重复 ToolMessage 的 payload 文本**（旧 `images`/`artifact` 兼容路径保持原行为）；
  - 请求内去重：同一 `(kind, uri)` 只解析一次；`file://` 可按 `(path, size, mtime_ns)` 做轻量内存缓存避免每轮重读大文件（缓存失效/文件变化时重新校验）。
- 旧兼容：`before_model` / `_payload_to_mm_message` 对旧 `images` / `artifact` payload 的路径保留（旧 checkpoint 可继续桥接）；新 `read` / `ToolMMOutput` 不再产生 `images`/`artifact` payload。
- `compact.py`：已支持三类私有 ref 块转文本；补充验证新类型/配置变更后的压缩路径不变。

### 4.8 生产调用点清理

替换所有旧符号；不保留别名：

- `packages/liorium-agent/src/liorium/agent/runtime/middleware/mm_bridge.py` 的旧 `_image_urls` 从 `artifact.images` / `content_base64` 迁到 `artifact.media` 的 image 项；
- `packages/liorium-agent/src/liorium/agent/agent.py`：
  - `build_media_transport` / `spec.media` / `media_options=` / `on_media_dropped=`；
  - 新构造参数 `model_input_modalities`；
  - `_mount_artifacts` 支持三模态；
  - 子代理继承 `model_input_modalities`。
- `packages/liorium-agent/src/liorium/agent/runtime/middleware/__init__.py`：`build_chain` 参数改为 `media_options`、`media_capabilities`、`media_transport`、`on_media_dropped`。
- `packages/liorium-agent/src/liorium/agent/__init__.py`、`spec.py`：导出与字段迁移。
- `packages/liorium-profile/src/liorium/profile/build.py`、`schema.py`、`packages/liorium-cli/src/liorium/cli/profile.py`、`packages/liorium-memory/src/liorium/memory/araya/agent.py`。
- `packages/liorium-core-tool/src/...`：`read.py`、`execute.py`、`bridge/service.py`、`bridge/client/liorium_bridge.py`、`bridge/server.py`、`runner/python_runner.py`、`runner/models.py`、`runner/python_session.py`（若涉及 refs 字段）。
- `packages/liorium-core/src/liorium/core/types.py`、`media.py`、`ports.py`、`__init__.py`。
- 文档：`docs/design/vfs-output-mw.md` §0.1 / §5、`docs/design/read-tool.md` 图片/多模态节、`docs/design/execute-runner.md`、`packages/liorium-core-tool/src/liorium/core_tool/docs/BRIDGE.md`、`EXECUTE.md`、`packages/liorium-agent/README.md` 多模态节、`packages/liorium-video/README.md`、`README.md` 相关表项、`docs/API.md`。

## 5. 实施顺序与验收

### 阶段 1：core 类型与媒体识别

- 实现 `Video` / `Audio`、`VfsContent` 扩展、`core/media.py`、签名表与上限常量；
- 单测 `packages/liorium-core/tests/test_types.py`、新增 `test_media.py`；
- 验收：三类内容构造校验、`content_kind/size`、常见签名识别与 MIME 不一致检测。

### 阶段 2：VFS / uploads / read

- 更新 `uploads.py`、`read.py`、`read` docstring、相关测试；
- 验收：磁盘图片/音频/视频返回 `*_refs`（`file://`），不再出现 data URL；VFS、memory、artifact、uploads 的三种类型节点都产出正确 refs；`force_plain_text` 文案稳定；签名不符退回二进制文本。

### 阶段 3：配置、Provider 能力与调用点迁移

- Provider discovery/registry 增加 `input_modalities`；
- `MediaOptions` / Profile `media` / CLI 默认模板 / Araya 迁移；
- 更新校验测试；确认旧 `images` 配置加载报错；
- 验收：`glm-5.3-flash` 的 `/models` 能力可解析为 image+video；`media.video.enabled=false` / `native` 覆盖生效。

### 阶段 4：OutputStore 与 `/artifacts`

- 媒体外置文件、旧 `artifact.json` 读兼容、投影更新、桥 `artifacts.get` 元信息；
- 单测 `test_output_store.py`、新增媒体持久化/清理/旧格式测试；
- 验收：`<root>/media/` 生成文件、`artifact.json` 不含 base64、重启/重载后 `/artifacts/<id>` 可读；旧 `images` 记录可打开。

### 阶段 5：ToolMMOutput、桥磁盘中转与 `putFile`

- `LIORIUM_BRIDGE_STAGING` 注入、`artifacts.put_media`、`put`/`putFile`、`execute` 多字段 refs、`ExecResult` 结构；
- 单测 `test_bridge.py`、`test_execute.py`、`test_runner.py`、`test_execute_bridge_agent.py`；
- 验收：图片/音频/视频经 `put` 与 `putFile` 均落到 OutputStore 外置文件；`cleanup` 只删 staging；大小/MIME/签名错误明确拒绝；桥 RPC body 保持 <16MiB（只传路径）。

### 阶段 6：File API、`mm_bridge` 与 GLM 探测

- `media_transport.py`、`mm_bridge.py` 重写；能力矩阵/`enabled`/`native`/Files API/预算/降级/`file://`；
- 用本机 `Go::glm-5.3-flash` 做最小探测（图片 + mp4 + 音频），确定 video 原生块形态；写入实现（预期 `video_url` data URL）；
- 单测 `test_image_transport.py`（改媒体测试）、`test_mm_bridge.py`、`test_compact_middleware.py` 等；
- 验收：Gemini 三模态 Files API / 回退 inline；OpenAI Chat 音频 inline、视频降级；Anthropic 仅图片；未知 provider 仅图片；`enabled=false` 即使模型支持也降级；`file://` 读取失败/变化有显式文本；临时消息不重复文本。

### 阶段 7：文档、live 验证与回归

- 更新所有文档/README/API；补齐测试；新增 `tests/test_live_multimodal.py`（`@pytest.mark.live`，复用 `tests/live_support.py`）：
  - Pillow 生成纯色小图；ffmpeg 生成 1 秒小 MP4（无 ffmpeg 跳视频子用例）；
  - 用 `OPENCODE_GO_MODEL=glm-5.3-flash` 验证：
    1. `read` 图片/视频文件，模型描述内容正确；
    2. `execute(language="python")` 中 `toolMMOutput.putFile` 交视频，模型收到；
    3. 音频引用在 `glm-5.3-flash` 上按能力元数据降级为显式文本；
    4. `media.video.enabled=false` 时视频降级为文本。
- 在本机运行相关包单测与 live 测试（不跑全仓库 suite 除非需要）；记录真模型探测结论。
- 清理临时探测脚本；不把密钥/临时媒体提交仓库。

## 6. 验证命令（实施后执行）

```powershell
# 核心与工具单测（按改动范围）
.\.venv\Scripts\python.exe -m pytest packages/liorium-core/tests packages/liorium-vfs/tests packages/liorium-core-tool/tests packages/liorium-agent/tests packages/liorium-profile/tests packages/liorium-provider-manager/tests -q

# live（需 OPENCODE_GO_KEY 与 OPENCODE_GO_MODEL=glm-5.3-flash）
$env:OPENCODE_GO_MODEL = "glm-5.3-flash"
.\.venv\Scripts\python.exe -m pytest tests/test_live_multimodal.py -m live -q -s
```

## 7. 按默认值处理的非阻塞假设

以下未在追问阶段逐项定稿，实施时按此默认处理：

1. **旧兼容范围**：保留旧 `images` 内联 payload 与 `artifact` 字段的桥接路径（旧 checkpoint 能继续看到图）；新输出只产生 `*_refs`。旧 `artifact.json` 的 `images` base64 读取时迁移为 `media` image 项，新写入只写 `media`。
2. **临时桥接消息文本**：新 `*_refs` 路径的临时 `HumanMessage` 只携带媒体块/失败提示，不重复 `ToolMessage` 的 payload 文本；旧路径保持原样。
3. **GLM 视频块形态**：实现前用 `glm-5.3-flash` 探测；默认按 `{"type":"video_url","video_url":{"url":"data:<mime>;base64,..."}}` 生成，探测不接受则显式降级为文本并把结论写入文档，不凭模型名猜。
4. **能力矩阵**：`openai_responses` 默认 image + audio inline、video 关（与现有 `_is_openai` 行为一致，音频不走 Files API）；`openai_chat` image + audio、video 关；`anthropic_messages` 仅 image；`google_gemini` 三模态；未知仅 image。模型 `/models` 元数据非空时覆盖矩阵。
5. **file:// 校验与安全**：`read` 只在经过路径解析后产出绝对 `file://`；`mm_bridge` 读取时重新做签名/大小/MIME 校验，不额外限制在 workspace 内（与 `read` 现有 `file://` 语义一致）。`file://` 的 `(path, size, mtime)` 仅在单次请求/进程内缓存，不写入 checkpoint。
6. **超时与清理**：Gemini 视频 `ACTIVE` 等待沿用 60s / 1s 轮询；暂存目录在 `BridgeServer.aclose()` 清理；`cleanup=True` 仅允许删除 `LIORIUM_BRIDGE_STAGING` 内文件。
7. **安装依赖**：不新增必需依赖；Pillow 仍为可选（缺失时图片无法校验按现有显式降级），音频/视频仅用标准库签名表。`pyproject.toml` 的 `images` extra 名称保留不改。
8. **其他工具**：`write`/`edit`/`search`/`find` 不做模态扩展；`write` 写入的 `Text` 仍是文本；VFS 媒体节点主要由投影和桥产生。
9. **压缩**：已支持三类 ref 块转文本；不改变现有压缩指令文案与逐字冻结文本。
10. **live 测试参数**：`tests/test_live_multimodal.py` 复用 `live_support.py`，不新增依赖；默认 `OPENCODE_GO_MODEL` 仍由环境变量指定，文档给出 `glm-5.3-flash` 跑法。
11. **Profile 版本号**：`AgentProfile.version` 保持 `1` 不递增；旧 `images` 字段由 `extra="forbid"` 在加载期拒绝，其余未写 `images` 的旧 profile 继续可用。
12. **artifacts 兼容字段**：桥与 araya 工具中旧的 `image_count` 在本次直接改成 `media_count`（无别名）；旧 `artifact.json` 的 `images` 仍在读取层转换后写入新 `media` 结构。
