# Liorium API 参考

逐包列出**公开面**（`__all__`）的签名、语义与关键不变量。签名逐字抄自
`packages/*/src/**`；列为「子模块导出」的名字不在包的顶层 `__all__` 里，导入路径写在条目上。
默认值与「不变量」都以源码为准，本文与代码冲突时以代码为准。
Agile 模块作者 API 单独成篇（[`AGILE.md`](AGILE.md)）；本文件末尾附录列它的公开名字。

约定：

- 26 个模块共用同一个顶层包名：`from liorium.agent import LioriumAgent`。开发期这 26 个目录
  各自是可编辑安装的命名空间包；发布版把它们打进同一个 wheel，`liorium/__init__.py` 提供
  `__version__`。两种情况下的导入路径完全一致；
- 浏览器端四个 npm 库（`liorium-chat-ui` / `liorium-avatar-render` / `liorium-speech-web` /
  `liorium-msg-render`）不在这 26 个模块里，见 [§21](#21-npm-四个包浏览器端)；
- 所有 dataclass 都是 frozen（除 `RealmContext`、`RealmRecord`、`ToolRuntime` 等运行期对象）；
- 「不变量」是本仓库用测试钉住的行为（`tests/test_architecture.py`、`tests/test_event_contract.py` 等）。

---

## 1. `liorium.core`

`import liorium.core as core`。零第三方依赖（架构守卫会检查），无 IO。

### 1.1 内容模型与事件

| 名字 | 签名 / 字段 | 语义与不变量 |
|---|---|---|
| `Text` | `Text(text: str)` | 文本节点内容；`text` 必须是 `str`，否则 `TypeError` |
| `Image` / `Video` / `Audio` | `Image(data: bytes, mime: str)` 等 | 媒体节点内容；VFS `read` 返回 `image_refs` / `video_refs` / `audio_refs` 引用，**绝不**把 base64 内联进文本；请求期由 `mm_bridge` 解析 |
| `Binary` | `Binary(data: bytes, mime: str)` | 非媒体二进制；`read` 只给「类型 + 大小 + artifact 引用」 |
| `VfsContent` | `Union[Text, Image, Video, Audio, Binary]` | 封闭五元联合；新增成员是破坏性变更 |
| `content_to_text` | `content_to_text(content: VfsContent) -> str \| None` | 投影成可搜索文本；非 `Text` 返回 `None`（`search`/`find` 跳过） |
| `content_size` | `content_size(content: VfsContent) -> int` | 字节体积（`Text` 按 UTF-8 编码计） |
| `content_kind` | `content_kind(content: VfsContent) -> Literal["text", "image", "video", "audio", "binary"]` | 稳定标签，日志/审计用，勿改 |
| `ContextItem` | `ContextItem(source: str, text: str, meta: dict = {}, interrupt: bool = False, images: tuple[str, ...] = (), videos: tuple[str, ...] = (), audios: tuple[str, ...] = ())` | 一条注入上下文；`source` 不能为空、`text` 必须是 `str`；三类媒体字段只放 URI 引用（不是 bytes），物化为私有 `image_ref` / `video_ref` / `audio_ref` 块；`interrupt` 当前只被记录、不生效 |
| `render_context_block` | `render_context_block(items: list[ContextItem], at: str) -> str` | 渲染成可并入 user 消息的文本块；`at` 是宿主时钟的 `HH:MM` |
| `Event` | `Event(type: str, payload: dict = {})` | 一条事件；未知 `type` 抛 `ValueError`。`to_dict()` 返回 `{"type": ..., **payload}` 扁平形态；支持 `event["k"]` / `event.get("k")` |
| `AGENT_EVENT_TYPES` | `("start", "delta", "reasoning_delta", "tool_start", "tool_result", "compact_start", "compact_delta", "compact_done", "done", "round_aborted", "interrupted", "error", "input", "realm")` | 事件流原生后共 14 种（`tests/test_event_contract.py` 冻结）；前 13 种顺序不变，`realm` 2026-11-14 只在尾部追加 |
| `ALL_EVENT_TYPES` | 等于 `AGENT_EVENT_TYPES` | `Event` 的合法类型全集（宿主事件已于 2026-11-08 删除） |
| `ev_start` | `ev_start(turn_id: str, *, origin: str = "user", inputs: Sequence[str] = ()) -> Event` | payload：`turn_id` / `origin` / `inputs` |
| `ev_delta` | `ev_delta(content: str) -> Event` | |
| `ev_reasoning_delta` | `ev_reasoning_delta(content: str) -> Event` | |
| `ev_tool_start` | `ev_tool_start(tool_name: str, args: Any, call_id: str) -> Event` | |
| `ev_tool_result` | `ev_tool_result(tool_name: str, output: str, call_id: str) -> Event` | |
| `ev_compact_start` | `ev_compact_start() -> Event` | payload 为空 |
| `ev_compact_delta` | `ev_compact_delta(content: str) -> Event` | |
| `ev_compact_done` | `ev_compact_done(ok: bool) -> Event` | 压缩中间件失败时会直接构造 `Event("compact_done", {"ok": False, "error": "..."})` |
| `ev_done` | `ev_done(turn_id: str) -> Event` | payload 只有 `turn_id`（**没有** `final_text`） |
| `ev_round_aborted` | `ev_round_aborted(turn_id: str, reason: str = "preempted") -> Event` | 非终态：模型轮被 `IMMEDIATE` 切掉 |
| `ev_interrupted` | `ev_interrupted(turn_id: str, reason: str) -> Event` | 终态；`reason` 常见 `user` / `close`（调用方自定义字符串原样透传；抢占**不走**这条，见 `round_aborted`） |
| `ev_error` | `ev_error(turn_id: str, error: str) -> Event` | 终态；`error` 是 `"类名: 消息"`，不带 traceback |
| `ev_input` | `ev_input(input_id: str, state: str, turn_id: str \| None = None) -> Event` | 入站生命周期：`accepted` / `delivered` / `expired` / `dropped`；`turn_id` 只在已知时写入 |
| `ev_realm` | `ev_realm(realm: str, name: str, data: dict \| None = None, turn_id: str \| None = None) -> Event` | realm 主动推送（2026-11-14）：`{realm, name, data}`，**非终态、不开回合**；`data` 复制一份，调用方改原 dict 不影响事件 |

### 1.2 URI

| 名字 | 签名 / 字段 | 语义与不变量 |
|---|---|---|
| `parse` | `parse(raw: str) -> ParsedUri` | 拆 `scheme` / `path` / `selector` / `query` / `trailing_slash`；裸路径与 `file://` 都是 `scheme="file"`；解析器不认识任何具体 scheme |
| `vfs_uri` | `vfs_uri(scheme: str, path: str) -> str` | `(scheme, path)` → `scheme://path`（去重前导斜杠；path 为空时是 `scheme://`） |
| `ParsedUri` | `raw: str`、`scheme: str`、`path: str`、`selector: str \| None = None`、`query: dict[str, list[str]] = {}`、`trailing_slash: bool = False` | 一次解析结果 |
| `ParsedUri.selector_lines` | `-> tuple[int, int] \| None` | 1-indexed 闭区间；`:raw` 单独用返回 `None` |
| `ParsedUri.is_raw` | `-> bool` | 是否关闭结构化摘要 |
| `ParsedUri.is_dir` | `-> bool` | 无行选择器且（path 为空或以 `/` 结尾） |
| `ParsedUri.is_vfs` | `-> bool` | `scheme != "file"` |
| `ParsedUri.vfs_path` | `-> str` | `/<scheme>/<path>`；非 VFS 抛 `VfsError` |

不变量：`<scheme>://a/b` ≡ `/<scheme>/a/b`（scheme 与挂载点同名，无翻译表）；
选择器从右最长匹配（`:-20:-10` 不会被截成 `:-10`）；`normalize_vfs_path` 里 `..`
越界**报错**而不是夹紧。

### 1.3 指纹、日志、异常

| 名字 | 签名 | 语义与不变量 |
|---|---|---|
| `canonicalize` | `canonicalize(value: Any) -> Any` | dataclass → `{"__type__", "fields"}`；`Path` → posix 字符串；set/frozenset → 排序列表；dict 键排序；bytes → sha256 摘要。**不可序列化对象抛 `TypeError`**（不 `repr()` 兜底） |
| `fingerprint` | `fingerprint(value: Any) -> str` | `sha256(canonical JSON)`，hex 摘要 |
| `short_fingerprint` | `short_fingerprint(value: Any, length: int = 12) -> str` | 仅用于日志 |
| `configure` | `configure(level: int \| str \| None = None) -> None` | 给 `liorium` logger 挂 stderr handler，幂等；级别优先级：显式参数 > `LIORIUM_LOG_LEVEL` > `INFO` |
| `get_logger` | `get_logger(name: str \| None = None) -> logging.Logger` | 取 `liorium.<name>` |
| `__version__` | `"1.0.0-rc.1"` | 包版本 |

异常（全部继承 `LioriumError`）：

| 名字 | 语义 |
|---|---|
| `LioriumError` | 全部异常基类 |
| `SpecError` | `AgentSpec` 不合法（缺字段、prompt 文件不存在、realm id 重复 …） |
| `ConfigError` | 宿主传入的端口/参数不合法 |
| `RealmError` | realm 生命周期或装配错误 |
| `RealmNotFoundError` | spec 引用了没有工厂的 realm id |
| `RealmDependencyError` | `requires` 成环或依赖缺失 |
| `RealmStartError` | `start()` 失败（v1 语义 = 该 realm 标 `failed` 降级） |
| `ToolNameConflictError` | 同名工具被多处声明；字段 `name`、`owners` |
| `VfsError` | VFS 操作错误基类 |
| `MountConflictError` | 挂载前缀与已有节点冲突（报错，不静默覆盖） |
| `MountCycleError` | 挂载成环 / 挂载链过深 |
| `NodeNotFoundError` | 路径不存在 |
| `VfsReadOnlyError` | 对只读挂载/节点写入 |
| `ContentTypeError` | 内容类型不支持该操作 |
| `TurnInterrupted` | 回合被 `interrupt()` / `close()` 取消；字段 `reason`（`user` / `close` 或调用方自定义）。由 worker 翻译成 `interrupted` 终态帧；`IMMEDIATE` 抢占**不**产生它（走 `round_aborted` + 同一回合续跑） |
| `TurnError` | 回合失败或生命周期错误（`push()` 早于 `start()` / 晚于 `close()`）；字段 `message`、`cause`。回合内失败翻译成 `error` 终态帧 |
| `CheckpointError` | checkpoint 打开/读/写失败 |

### 1.4 端口（子模块 `liorium.core.ports`）

这些 `Protocol` 是库与工具之间唯一允许的跨包契约（不在包 `__all__`，从子模块导入）：

| 名字 | 方法 | 语义 |
|---|---|---|
| `ArtifactStore` | `put(text, *, tool_name="", metadata=None) -> str`、`put_multimodal(payload, *, tool_name="") -> str`、`get(artifact_id)`、`summary(artifact_id) -> str`、`exists(artifact_id) -> bool` | 工具输出完整内容存储；`OutputStore` 是内置实现 |
| `HarnessPort` | `info()`、`list_tools()`、`async invoke_tool(name, args, *, allow_execute=False)`、`emit`、`log`、`async usage()`、`status()` | 桥回调当前 Agent 的只读能力面；`AgentHarnessPort` 是内置实现 |
| `ToolDescriptor` | frozen dataclass：`name` / `description` / `schema` | `HarnessPort.list_tools()` 的条目 |
| `Clock` | `now() -> float` | 时间戳；播放/时限判断都在宿主侧 |

---

## 2. `liorium.vfs`

`from liorium.vfs import VirtualFileSystem, VfsNode, VfsMount, RemoveHandler`。零第三方依赖，不持久化。

### 2.1 `VirtualFileSystem`

```python
VirtualFileSystem(*, root_name: str = "", owner_id: str = "")
```

读模型 / 操作界面，不是状态存储。所有权单位是**Agent**：每个 Agent（含子代理）一棵树；
显式把同一个实例传给父子才共享。tree 级 realm 的挂载会下发到每棵树（各自的挂载边）。
所有读写走写者优先的 `AsyncRWLock`。

| 方法 | 签名 | 语义与不变量 |
|---|---|---|
| `resolve` | `resolve(path: str) -> ResolvedNode` | 解析（穿透挂载点），缺失抛 `NodeNotFoundError` |
| `exists` | `exists(path: str) -> bool` | 不抛异常的存在性判断 |
| `mount_vfs` | `mount_vfs(prefix: str, other: VirtualFileSystem, *, readonly: bool = True) -> VfsNode` | 挂另一个 VFS；`prefix="/"` 抛 `MountConflictError`，挂到自己或成环抛 `MountCycleError`，前缀冲突报错 |
| `mount_node` | `mount_node(prefix: str, node: VfsNode, *, readonly: bool = True, description: str = "") -> VfsNode` | 挂单个节点（可含子树） |
| `mount` | `mount(mount: VfsMount) -> VfsNode` | 按 `VfsMount` 描述挂载（realm 装配走这里） |
| `unmount` | `unmount(prefix: str) -> bool` | 摘挂载；不存在返回 `False` |
| `mounts` | `-> dict[str, VfsNode]`（property） | `prefix -> 挂载点节点` 快照 |
| `mount_parents` | `mount_parents() -> list[VirtualFileSystem]` | 挂到我身上的 VFS（环检测用） |
| `read` | `async read(path: str) -> VfsContent \| None` | 目录返回 `None`，缺失抛 `NodeNotFoundError` |
| `read_text` | `async read_text(path: str) -> str` | 非文本抛 `VfsError` |
| `stat` | `async stat(path: str) -> VfsNode \| None` | 缺失返回 `None` |
| `list` | `async list(path: str = "/") -> list[VfsNode]` | 列一层（穿透挂载，懒加载目录按需展开、不缓存），按名字排序 |
| `walk` | `async walk(root: str = "/") -> list[tuple[str, VfsNode]]` | 深度优先，含挂载子树；发现环抛 `MountCycleError` |
| `find` | `async find(pattern: str, root: str = "/", *, include_projected: bool = False) -> list[str]` | glob 找**文件**；pattern 不含 `/` 匹配 basename |
| `write` | `async write(path: str, content: VfsContent) -> None` | 写文件（缺失则创建，中间目录自动补齐，跨挂载委托给被挂载的 VFS）。**实现会返回 handler 的 ACK 字符串**（注解写的是 `None`，要 ACK 用 `write_async` 或看返回值） |
| `write_async` | `async write_async(path: str, content: VfsContent) -> str \| None` | 同上，但允许节点上的 async handler；返回 ACK |
| `edit` | `async edit(path: str, old: str, new: str, **kwargs) -> None` | 字符串替换；投影节点走 `edit_handler` |
| `mkdir` | `async mkdir(path: str) -> VfsNode` | 建目录（含中间层） |
| `remove` | `async remove(path: str, recursive: bool = False) -> tuple[bool, str]` | 删节点；根/挂载根/只读/`removable=False` 拒绝；有 `remove_handler` 时由它决定副作用；无 handler 的非空目录需 `recursive=True` |
| `dump_tree` | `dump_tree(path: str = "/", max_depth: int = 3) -> str` | 缩进文本，日志/调试用 |

`ResolvedNode`（子模块导出）：`node: VfsNode`、`path: str`、`readonly: bool`、`owner: VirtualFileSystem`。

### 2.2 `VfsNode`

```python
VfsNode(
    name: str,
    is_directory: bool = False,
    content: VfsContent | None = None,
    children: dict[str, VfsNode] = {},
    mount: VirtualFileSystem | None = None,
    provider: NodeProvider | None = None,          # (node) -> VfsContent | None，可 async
    write_handler: WriteHandler | None = None,     # (node, content) -> Any，可 async
    edit_handler: EditHandler | None = None,       # (node, old, kwargs) -> Any，可 async
    remove_handler: RemoveHandler | None = None,    # (node, recursive) -> (bool, str)，可 async
    create_handler: CreateHandler | None = None,   # (dir_node, relative_path, content) -> Any
    child_provider: ChildProvider | None = None,   # (dir_node, child_name) -> VfsNode | None，必须同步
    children_provider: ChildrenProvider | None = None,  # (dir_node) -> Iterable[VfsNode]，必须同步
    search_children_provider: ChildrenProvider | None = None,  # search/find 用的完整列表，必须同步
    should_be_included_in_search: bool = True,
    writable: bool = True,
    removable: bool = False,
    readonly: bool = False,
    description: str = "",
    meta: dict[str, Any] = {},
)
```

不变式：

- `provider` 与 `content` 互斥，`provider` 优先；读内容时现算，**不缓存**（真相源可能在外部变）；
- `should_be_included_in_search=False`：从祖先遍历 `search` / `find` 时叶子被跳过、目录剪掉整棵子树；显式把该节点/目录作为搜索根仍进入（子节点各自的标记继续生效）；
- `search_children_provider` 为 `search` / `find` 提供完整子节点列表（不受 `children_provider` 的分页上限影响）；普通 `list()` 仍走 `children_provider`；
- `child_provider` / `children_provider` 必须是同步函数——异步会被关掉协程并抛
  `VfsError`（`_resolve` 是同步路径）；
- `create_handler` 只接管「本树里还不存在的路径」，返回的字符串进 `↳ ack` 通道。

便捷属性：`is_symbolic`、`has_write_handler`、`has_edit_handler`、`has_create_handler`、
`has_child_provider`、`has_children_provider`、`has_search_children_provider`、`is_lazy`、`is_mount_point`；
方法 `child(name)`、`add_child(node)`。

### 2.3 `VfsMount`

```python
VfsMount(prefix: str, vfs: VirtualFileSystem | None = None, node: VfsNode | None = None,
         readonly: bool = True, description: str = "")
```

realm 声明挂载的返回类型。`prefix` 自动补前导 `/` 并去尾 `/`；**必须且只能**给 `vfs`
或 `node` 之一（否则 `ValueError`）。`prefix` 与 scheme 同名：`/skills` ⇔ `skills://`。

（`AsyncRWLock` 在子模块 `liorium.vfs.locks`，是 VFS 与 realm 状态 store 共用的实现细节。）

---

## 3. `liorium.core-tool`

`from liorium.core_tool import CORE_TOOL_NAMES, ResolvedPath, ToolRuntime, build_core_tools, build_read_tool`。

### 3.1 `ToolRuntime`

```python
ToolRuntime(
    vfs: VirtualFileSystem,
    workspace_root: Path,
    artifacts: ArtifactStore,
    max_output_chars: int = 120,
    default_timeout: float = 120.0,
    env: Mapping[str, str] | None = None,
    harness: HarnessPort | None = None,
    runner_factory: RunnerFactory | None = None,
    media_options: Any = None,
    model_input_modalities: tuple[str, ...] = (),
    api_format: str | None = None,
)
```

核心工具共享的运行时。构造校验：`vfs` 必须是 `VirtualFileSystem`、`artifacts` 必须实现
`ArtifactStore`、`max_output_chars >= 0`、`default_timeout > 0`；给了 `harness` 时还必须实现 `HarnessPort`，否则 `ConfigError`；
`workspace_root` 会 `expanduser().resolve()`。

| 成员 | 签名 | 语义 |
|---|---|---|
| `resolve_path` | `resolve_path(uri: str, *, follow_symlinks: bool = True) -> ResolvedPath` | 裸路径 / `file://` → 真实文件；`<scheme>://` → VFS；`remove` 用 `follow_symlinks=False` |
| `exists` / `is_dir` | `async exists(target: ResolvedPath) -> bool` / `async is_dir(target) -> bool` | 真实文件系统 helper（`to_thread`） |
| `read_bytes` / `write_bytes` | `async read_bytes(target) -> bytes` / `async write_bytes(target, data: bytes) -> None` | 写会自动建父目录 |
| `read_text` | `async read_text(target) -> str` | UTF-8，换行统一成 `\n` |
| `read_text_with_newline` | `async read_text_with_newline(target) -> tuple[str, str]` | 同时返回行尾风格（`edit` 保留 CRLF 用） |
| `write_text` | `async write_text(target, text: str, *, newline: str = "\n") -> None` | 按指定行尾编码 |
| `vfs_stat` | `async vfs_stat(path: str) -> VfsNode \| None` | |
| `vfs_read_text` | `async vfs_read_text(path: str) -> str \| None` | 不存在/非文本返回 `None` |
| `vfs_write_text` | `async vfs_write_text(path: str, text: str) -> str \| None` | 返回 handler 的 ACK；只读抛 `VfsReadOnlyError`，写失败抛 `VfsError`（不静默丢内容） |
| `vfs_edit_text` | `async vfs_edit_text(path: str, old: str, new: str) -> str \| None` | 有 `edit_handler` 时给它 `(old, {"new": new})`，否则「替换第一处」 |
| `runner_pool` | `async runner_pool() -> RunnerPool` | 懒建执行池；首次调用会启动回环桥 |
| `run_execute` | `async run_execute(*, language, shell, code, cwd, timeout, persistent, reset=False) -> ExecResult` | 前台执行一条命令 / cell |
| `jobs` / `jobs_now` | `async jobs() -> JobManager` / `jobs_now() -> JobManager` | 懒建后台任务管理器；`jobs_now` 供同步 `mounts()` 用 |
| `remove_path` | `async remove_path(target, *, recursive=False, force=False) -> tuple[bool, str]` | 真实文件/VFS 删除边界与副作用 |
| `start_bridge` | `async start_bridge() -> BridgeServer` | 懒启动回环桥（`LIORIUM_BRIDGE_*` + `PYTHONPATH` / `PATH` 注入） |
| `aclose` | `async aclose() -> None` | 杀会话、关桥、删临时启动器；幂等 |

`ResolvedPath`（frozen dataclass）：`uri: ParsedUri`、`is_vfs: bool`、
`path: str`（VFS 绝对路径或真实文件绝对路径）、`display: str`（面向模型的写法）、
property `scheme`。

### 3.2 工具装配

| 名字 | 签名 | 语义 |
|---|---|---|
| `CORE_TOOL_NAMES` | `("read", "write", "edit", "search", "find", "execute", "remove", "job")` | 核心工具名（顺序固定）；`wait_for_job` 由 `job` 自动附带 |
| `build_core_tools` | `build_core_tools(runtime: ToolRuntime, *, names: Sequence[str] \| None = None) -> list[BaseTool]` | `names=None` 全给；未知名字抛 `ValueError`（不静默跳过） |
| `build_read_tool` | `build_read_tool(runtime: ToolRuntime) -> BaseTool` | 单独装配 `read`（工具名恒为 `read`）；description 按 `runtime.media_options` / `model_input_modalities` / `api_format` 动态生成 |

### 3.3 核心工具的入参 / 出参

工具都是 `langchain_core.tools.BaseTool`，返回值是**给模型看的文本**（长结果由 Agent 的
`OutputStore` 包装层换成 artifact 引用）。

| 工具 | 签名 | 返回 |
|---|---|---|
| `read` | `async read(uri: str, *, force_plain_text: bool = False, show_line_number: bool = False, with_metadata: bool = True) -> str` | 文件正文 / 目录列举 / 图片·视频·音频多模态 JSON / 二进制说明；支持选择器 `:50-100`、`:-3`、`:50+20`、`:raw`；工具描述随当前模型可用模态变化（支持视频时说明视频理解系统用于长视频/实时预处理、`read` 直接读取成本更高） |
| `write` | `async write(path: str, content: str) -> str` | 真实文件：`已写入 {file_path} ({size} bytes)`；VFS：`已写入 {scheme}://{path} ({size} bytes)`，handler 有 ACK 时追加 `\n↳ {ack}`；只读挂载**抛错** |
| `edit` | `async edit(path: str, old_str: str, new_str: str) -> str` | 恰好 1 处才写回；0 处/多处返回可操作错误文本且文件不动；成功 `已编辑 {label} (1 处替换)` |
| `search` | `async search(pattern: str, path: str = "", root: str = "", max_results: int = 50) -> str` | `路径:行号: 命中行`；只搜文本（二进制/图片跳过），隐藏文件跳过；`agent://` 跳过状态投影与 `/artifacts`、`/memories` 子树，显式搜 `artifacts://` / `memories://` 可进入；上限 1000 |
| `find` | `async find(pattern: str, root: str = "", max_results: int = 50) -> str` | glob 匹配文件与目录；**目录结果带 `/` 后缀**；`agent://` 跳过状态投影与 `/artifacts`、`/memories` 子树，显式 root 可进入；上限 1000 |
| `execute` | `async execute(command: str, cwd: str = "", timeout: float \| None = None, shell: str = "auto", language: str = "shell", persistent: bool = True, reset: bool = False) -> str` | 只做前台常驻 Shell / Python；首行 `[Shell: ...]` / `[Python: ...]`，非 `reused` 时多一行 `[Session: ...]`；超时 Shell 杀进程树、Python 先中断；Python 里 `toolMMOutput.put(base64)` 会把校验后的图片并入返回的多模态 JSON；完整行为见 `docs/design/execute-runner.md` |
| `remove` | `async remove(path: str, recursive: bool = False, force: bool = False) -> str` | 真实文件/VFS 删除；默认只允许 workspace 内，越界需 `force=True`；VFS 的 `force` 报错；非空目录需 `recursive=True`；handler 的 ACK 追加 `\n↳ ...` |
| `job` | `async job(command: str, cwd: str = "", timeout: float \| None = None, shell: str = "auto", language: str = "shell", reminder: str = "auto_major") -> str` | 创建独立后台任务；`reminder=auto_major` → `MAJOR + Flag.AUTO`，`environment` → 永不开回合；完整说明见 `agent://docs/core/JOBS.md` |
| `wait_for_job` | `async wait_for_job(job_id: str, timeout: float \| None = None) -> str` | 非消费式等待；默认 300s，`0` 只取快照；超时返回 running 快照 |

不变量：工具层不做权限判断、不读产品配置；`execute` 的常驻 Shell / Python、超时与桥
语义见 `docs/design/execute-runner.md`。`persistent=False` 的 Shell 保留旧路由（Windows
单行 cmd、多行 PowerShell）；常驻 Shell 在 Windows 默认 PowerShell，`shell="cmd"` 显式
开 cmd 会话且多行仍拒绝。`read` / `search` 的真实文件走 `liorium.core_tool.sniff`：
UTF-16 / GB18030 文本按文本读出（非 UTF-8 时首行加 `[编码: ...]`），只有判不出文本
才回二进制说明，且 `类型:` 与内容判定一致（扩展名猜测降级为注脚）。

### 3.4 `liorium.core-tool-realm`（同族 realm 壳）

`from liorium.core_tool_realm import CORE_REALM_ID, CoreToolRealm`。
**Agent 自己不添加任何工具**：核心工具要写 `RealmSpec(id="core")` 才会被装配。

| 名字 | 签名 / 取值 | 语义 |
|---|---|---|
| `CORE_REALM_ID` | `"core"` | realm id（`RealmSpec(id=...)` 与工厂键） |
| `CoreToolRealm` | `CoreToolRealm(spec, *, artifacts=None)` | `BaseRealm` 子类：`id="core"`、`instance_scope="agent"`、`state_scope="agent"`；只读文档挂载 `/docs/core`（`EXECUTE.md` / `BRIDGE.md` / `JOBS.md`）；`job` 在子集时挂 `/jobs`，无周期上下文 |
| 工具子集 | `config={"tools": ...}` > `AgentSpec.toolsets["default"]` > 全部核心工具 | 未知名字由 `build_core_tools` 抛 `ValueError` ⇒ realm 标 `failed`；`job` 自动附带 `wait_for_job` |
| `config` | `tools`、`max_tool_output_chars`（默认 120） | 在 `RealmSpec.config` 里（参与指纹）；`params` 是旧别名 |
| 运行时依赖 | `RealmContext.vfs` / `workspace_root` / `artifacts` / `harness` | 由 Agent 填；独立使用时用 `CoreToolRealm(spec, artifacts=...)`；`harness` 缺失时桥的 `tool.*` 报 `harness_unavailable` |

`prompt_fragment()` 只描述本实例实际挂上的工具（子集里没有 `execute` 就不提它）；
媒体说明按 `RealmContext` 的模型输入模态与 `media` 门控动态生成：可用图片/视频/音频时
提示用 `read` 读取，支持视频时明确视频理解系统（`stream://`）用于长视频/实时预处理、
`read` 直接读取原始视频成本更高；不可用时不提对应模态。


---

## 4. `liorium.agent`

`from liorium.agent import AgentSpec, Limits, RealmSpec, LioriumAgent, ...`。
子模块导出（不在顶层 `__all__`）的名字会单独标注。

### 4.1 `AgentSpec` 家族

#### `Limits`

```python
Limits(
    max_turns: int = 500,
    recursion_limit: int = 1500,
    compact_threshold_ratio: float = 0.8,
    compact_keep_rounds: int = 3,
    compact_max_output_tokens: int = 4000,
    compact_cost_control: bool = False,
    compact_max_input_tokens: int = 0,
    max_tool_output_chars: int = 120,
    max_subagent_depth: int = 2,
    context_window: int = 0,
)
```

校验：`max_turns > 0`、`0 < compact_threshold_ratio <= 1`、`compact_keep_rounds >= 1`、
`context_window >= 0`，否则 `SpecError`。语义见 [GUIDE](GUIDE.md) 的「压缩与成本控制」一节。

#### `BootSpec`

```python
BootSpec(message: str | None = None)
```

首次引导语；**库不自动执行**（`start()` 绝不调模型）。

#### `RealmSpec`

```python
RealmSpec(id: str, config: Mapping[str, Any] = {}, requires: tuple[str, ...] = ())
```

`id` 非空；`config` 是 canonical 名字（`params` 是只读别名，旧宿主不用改），会被
`fingerprint()` 试算一次，不可 JSON 序列化直接 `SpecError`（避免不可指纹化的参数污染
`apply()`）。profile 加载时 `config` 已经由 realm 自己的 `Config` 模型校验并补过默认值。
#### `AgentSpec`

```python
AgentSpec(
    id: str,
    inbox_dir: Path,
    model: str,
    prompt_sources: tuple[str, ...] = (),
    realms: tuple[RealmSpec, ...] = (),
    toolsets: Mapping[str, tuple[str, ...]] = {},
    limits: Limits = Limits(),
    media: MediaOptions = MediaOptions(),
    boot: BootSpec | None = None,
    workspace_root: Path | None = None,
)
```

| 成员 | 签名 / 类型 | 语义 |
|---|---|---|
| `effective_workspace_root` | `-> Path`（property） | `workspace_root` 为 `None` 时等于 `inbox_dir` |
| `realm_ids` | `-> tuple[str, ...]`（property） | 声明的 realm id 顺序 |
| `realm` | `realm(realm_id: str) -> RealmSpec` | 取一条声明；没有则 `SpecError` |
| `fingerprint` | `fingerprint() -> str` | 结构指纹，**排除** `id` / `inbox_dir` / `boot` |
| `part_fingerprints` | `part_fingerprints() -> dict[str, str]` | 键固定为 `model` / `prompt` / `realms` / `toolsets` / `limits` / `media`，`apply()` 按它做差量 |
| `with_realms` | `with_realms(realms: tuple[RealmSpec, ...]) -> AgentSpec` | 不可变变换 |
| `with_toolsets` | `with_toolsets(toolsets: Mapping[str, tuple[str, ...]]) -> AgentSpec` | |
| `with_limits` | `with_limits(limits: Limits) -> AgentSpec` | |

不变量：`realms` 里出现非 `RealmSpec` 或 id 重复 → `SpecError`；`toolsets` 的 key 不能为空；
身份（`id` / `inbox_dir`）不参与指纹，也不允许通过 `apply()` 变更。

### 4.2 `LioriumAgent`

```python
LioriumAgent(
    *,
    spec: AgentSpec,
    model_factory: Callable[[str], Any],
    compact_model_factory: Callable[[str], Any] | None = None,
    vfs: VirtualFileSystem | None = None,
    memory: Any = None,
    realm_factories: Mapping[str, RealmFactory] | None = None,
    artifacts: Any = None,
    root_agent: "LioriumAgent | None" = None,
    api_format: str | None = None,
    checkpoint_path: Path | None = None,
    thread_id: str | None = None,
    batch_window: BatchWindow | None = None,
    env_interval: float = 30.0,
    system_prompt_override: str | None = None,
)
```

| 成员 | 签名 | 语义与不变量 |
|---|---|---|
| `spec` | `AgentSpec` | 当前装配（`apply()` 后是最新的） |
| `model_factory` | `Callable[[str], Any]` | 可运行时替换（测试常用） |
| `compact_model_factory` | `Callable[[str], Any] \| None` | 摘要专用模型工厂；`None` = 复用主模型。用于让 compact 调用不启用思考 |
| `vfs` | `VirtualFileSystem` | 未传则新建，`owner_id=spec.id`（每个 Agent 一棵）；显式传同一实例才共享 |
| `realms` | `RealmManager` | 装配、生命周期、dirty 刷新 |
| `context_channel` | `ContextChannel` | `inject()` 的队列与审计记录 |
| `checkpoint` | `CheckpointStore` | `AsyncSqliteSaver` 生命周期；默认 `<inbox>/checkpoint.db` |
| `artifacts` | `ArtifactStore` | 默认 `OutputStore(root=<inbox>/artifacts)` |
| `thread_id` | `str` | 顶层默认 `"main"`（能读旧库），子代理默认自己的 `spec.id` |
| `batch_window` | `BatchWindow \| None` | `BATCHED` 的合批窗口（`None` = `inbox.py` 默认值 `quiet_gap=2.5 / min_age=0 / max_age=15 / max_size=100`）。**不进 `AgentSpec`、不参与指纹**：改窗口不该触发 `apply()` 重建图 |
| `env_interval` | `float` | `ENVIRONMENT` 回合**中途**投递的最小间隔（秒，默认 30；`<= 0` ⇒ 每个安全点都投）。按"上一次投递"计时，回合开始那条路径不受节流但会重置计时器。同样**不进 `AgentSpec`** |
| `graph` / `model` / `tools` / `epoch` / `started` | property | 运行时快照，`tools` 返回副本。**工具全部来自 realm**：没装配任何 realm ⇒ `tools == []`（零工具合法，`start()` 只记一条 INFO） |
| `start` | `async start() -> None` | 起 realm / 开 checkpoint / 建图 / **拉起常驻 worker**；**不调模型**；幂等；已 close 再 start 抛 `TurnError` |
| `close` | `async close() -> None` | 幂等；取消当前回合（发 `interrupted(close)`）+ 丢弃 pending（**不发帧**）+ 停 worker + 停 realm + 关 checkpoint |
| `push` | `push(text: str, *, id: str, bucket: Bucket = Bucket.MAJOR, flags: Flag = Flag.NONE, origin: str = "user", timeout: float \| None = None, context: Sequence[ContextItem] = (), images: Sequence[str] = ()) -> None` | **同步、无返回值、入队即返回**；`id` 必填（流的关联键）；`images` 是 URI 引用；未 `start()` / 已 `close()` 抛 `TurnError`；`Flag.AUTO` + `Bucket.IMMEDIATE` 抛 `ValueError`。「何时开口」不归 Core：节奏控制由适配器在 `push` 之前完成 |
| `stream` | `stream(*, ids: Sequence[str] \| None = None) -> AsyncIterator[Event]` | **同步**返回订阅对象；可开多个、**不回放**；注册发生在 `__aiter__`；`ids` 只放行相关回合的帧与这些 id 的 `input` 帧 |
| `inject` | `inject(items: Sequence[ContextItem] \| ContextItem) -> None` | **同步**；直写 `ContextChannel`，不经 Inbox、不发 `input` 帧、永不打断 |
| `interrupt` | `async interrupt(*, reason: str = "user") -> bool` | 取消当前回合（模型流 / 工具 / 本回合托管任务），**队列保留**；空闲返回 `False` |
| `send_to_realm` | `async send_to_realm(realm_id: str, name: str, data: Mapping \| None = None, *, origin: str = "host", timeout: float \| None = None) -> Any` | **宿主 → realm** 的唯一公共入口（2026-11-14）：把 `RealmMessage` 交给运行中的 realm，**立即执行、等结果**；错误语义见 §4.6 的 `RealmMessage` 表 |
| `apply` | `async apply(spec: AgentSpec, *, force: bool = False) -> ApplyResult` | 差量替换；`id`/`inbox_dir` 变了抛 `SpecError`；失败保留旧部件。`force=True` 即使指纹没变也重建运行时（调用方侧模型参数变了，例如思考强度）；`ApplyResult.forced` 标记 |
| `refresh_realms` | `async refresh_realms(*, force: bool = True) -> bool` | 返回是否真的刷新过；未 start 抛 `TurnError` |
| `set_realm_enabled` | `async set_realm_enabled(realm_id: str, enabled: bool) -> bool` | 运行期开/关一个**已装配**的 realm 并重建运行时：工具 / 挂载 / prompt 段随之撤下或恢复，`epoch` 相应 +1。返回调用后是否在运行（启动失败按 §C5 降级为 `failed`，原因见 `status()`）；未装配抛 `RealmNotFoundError` |
| `reset_dialog` | `async reset_dialog() -> None` | 清空对话 + 重写 system 段（不调模型）；清 `conversation` scope 状态 |
| `compact_now` | `async compact_now() -> bool` | 手动压缩一次历史（`/compact`），无视阈值；与自动压缩共用 `CompactMiddleware.force_compact`，返回是否写回摘要 |
| `usage` | `async usage() -> UsageSnapshot` | 当前上下文占用（checkpoint 最近一次 API 上报）+ 持久累计用量（`<inbox>/usage.json`，跨压缩/重启）；未上报时 `context_reported=False` |
| `reset_usage` | `async reset_usage() -> None` | 清空持久累计用量并落盘 |
| `status` | `status() -> AgentStatus` | 可序列化快照 |

刻意不存在：`run()`（2026-11-12 删除，改 `push()` + `stream()`）、`invoke()` / `submit()` /
`events()` / `notify()`。

### 4.3 状态对象

#### `CacheEpoch`

```python
CacheEpoch(value: int = 0, tool_schema_fp: str = "", prompt_fp: str = "", reason: str = "")
```

| 成员 | 签名 | 语义 |
|---|---|---|
| `bumped` | `bumped(*, tool_schema_fp: str, prompt_fp: str, reason: str) -> CacheEpoch` | 两个指纹都没变返回自身；否则 `value + 1` |
| `invalidated` | `invalidated(*, reason: str) -> CacheEpoch` | 不做指纹比较，强制 `value + 1`；用于无 Files API 时请求期删图 |

工具 schema / system prompt 变化走 `bumped`；`limits` 变化不算。没有 Files API 且图片因
`max_request_bytes` 被删掉时走 `invalidated`，因为模型请求前缀已经改变。

#### `ApplyResult`

```python
ApplyResult(changed: tuple[str, ...] = (), skipped: tuple[str, ...] = (),
            failed: tuple[tuple[str, str], ...] = (), fingerprint: str = "",
            epoch: CacheEpoch = CacheEpoch(), forced: bool = False)
```

`ok`（property）= `not failed`。`failed` 元素是 `(部件名, "异常类型: 消息")`。
`forced=True` 表示本次是调用方显式 `apply(force=True)`（spec 无差异也会重建运行时）。

#### `UsageSnapshot` / `UsageTotals`

```python
UsageTotals(calls: int = 0, input_tokens: int = 0, output_tokens: int = 0,
            cache_read_tokens: int = 0, cache_creation_tokens: int = 0,
            reasoning_tokens: int = 0, total_tokens: int = 0,
            context_tokens: int = 0, updated_at: str = "")

UsageSnapshot(model: str = "", totals: UsageTotals = UsageTotals(),
              context_tokens: int = 0, context_reported: bool = False,
              context_window: int = 0, compact_threshold: int = 0,
              context_stale: bool = False)
```

`UsageTotals` 只累加 provider 上报值，**绝不本地估算**；`calls` 是产生上报的模型调用次数
（含压缩摘要调用）。`context_tokens` 是最近一次上报的上下文占用，跨重启保留在
`<inbox>/usage.json`。`UsageSnapshot.context_reported=False` 表示 provider 未上报，
宿主应显示“未上报”而不是 `0`；`context_stale=True` 表示刚压缩、尚未发生新的主模型调用，
`context_tokens` 是压缩前的旧值，也不可展示。`remaining_tokens` / `context_ratio`
在窗口未知、未上报或 stale 时返回 `None`。

#### `AgentStatus` / `RealmStatus`

```python
AgentStatus(agent_id: str, running: bool = False, turn_id: str | None = None,
            queue_depth: int = 0, spec_fingerprint: str = "", epoch: CacheEpoch = CacheEpoch(),
            realms: tuple[RealmStatus, ...] = (), messages: int = 0,
            pending_context: int = 0,
            pending_by_bucket: tuple[tuple[str, int], ...] = (),
            started: bool = False, closed: bool = False,
            model: str = "", context_window: int = 0, compact_threshold: int = 0,
            context_stale: bool = False, usage: UsageTotals = UsageTotals())

RealmStatus(id: str, state: RealmState = "pending", error: str | None = None,
            tools: tuple[str, ...] = (), mounts: tuple[str, ...] = (),
            shared: bool = False,
            context_due: int = 0, context_injections: int = 0)
```

`running` = 是否有回合在跑；`turn_id` = 当前回合 id（空闲 `None`）。
`queue_depth` = **Inbox 深度**（所有待处理条目，含 `BATCHED` / `ENVIRONMENT`）；
`pending_context` 保持原义（`ContextChannel` 待物化数）；`pending_by_bucket` = 桶名（大写）→
待处理条数，**四个桶恒出现**（没有则为 0），供适配器的闸门判断"该回的有几条、可丢的有几条"。

`model` / `context_window` / `compact_threshold` / `context_stale` / `usage` 是 2026-11-20 追加的观测字段：
`usage.context_tokens` 是最近一次 API 上报的上下文占用（`0` 且 `usage.calls == 0` 表示尚无上报），
`context_stale=True` 表示压缩后尚未重报、该值不可展示；`usage` 其余字段是持久累计。
它们不参与任何调度决策。

`RealmState = Literal["pending", "starting", "running", "failed", "stopped"]`（子模块导出）。

`shared`：`True` = 这条是 `instance_scope="tree"` 的树级实例，从根 Agent **借用**来的
（状态 / 挂载 / 开关都归树根；子 Agent 的 `set_enabled` / `stop` 会抛 `RealmError`）。

`context_due`：第五拍还有几回合到期（`0` = 本回合就问；不参与周期上下文的 realm 恒为 `0`）。
`context_injections`：本进程内成功注入次数（`ctx.inject()` 推送不计入）。

### 4.4 调度：`Bucket` / `Flag` / 终态帧

```python
class Bucket(str, Enum):        # 条目「何时投递」，不表达业务优先级
    IMMEDIATE = "immediate"     # 立刻；可在安全点接管在途且未外化的模型轮
    MAJOR = "major"             # 排队，等当前回合结束
    BATCHED = "batched"         # 参与合批窗口，到期后开自己的回合（整批一条消息）
    ENVIRONMENT = "environment" # 不触发投递、不刷新合批、永不开回合；回合中途按 env_interval 节流投递

class Flag(IntFlag):
    NONE = 0
    EXCLUSIVE = 1   # 本条开启的回合拒绝被 IMMEDIATE 抢占
    DROPPABLE = 2   # Inbox 深度 >= QUEUE_MAX 时丢弃
    AUTO = 4        # 运行时决定形态（仅 MAJOR；与 IMMEDIATE 互斥）

class BatchWindow:              # 只对 BATCHED 生效
    quiet_gap: float = 2.5
    min_age: float = 0.0
    max_age: float = 15.0
    max_size: int = 100

QUEUE_MAX = 50                  # runtime/inbox.py
ENV_INTERVAL = 30.0             # Inbox(env_interval=...) 的默认值
```

| 名字 | 语义 |
|---|---|
| `Bucket` | 只有 `ENVIRONMENT` 永不开回合（`Bucket.opens_turn`）：`BATCHED` 在合批窗口到期后开自己的回合，忙时排队；桶之间**没有优先级阶梯**，`IMMEDIATE` 只是插队 + 可在安全点接管 |
| `Flag` | 正交可组合；`AUTO` 只对 `MAJOR` 有意义、与 `IMMEDIATE` 互斥（`ValueError`）；`EXCLUSIVE` 不挡 `interrupt()` / `close()` |
| `BatchWindow` | `deliver_at = min(first + max_age, max(first + min_age, last + quiet_gap))`；到 `max_size` 立即开回合（整批一条 user 消息）；**不进 `AgentSpec`** |
| `ENVIRONMENT` 投递 | 回合开始整批搭车（形态①，不受节流、会重置计时器）→ 批回合一起走 → 回合进行中在安全点由 `Inbox.take_environment()` 取用（形态②独立 `<context>`），两次投递至少间隔 `env_interval`；"上一次投递"起算，首次立即可投；空闲期不投递、不唤醒 |
| 同 id 替换 | pending 中同 `id` ⇒ 原位替换（位置不动、继承合批锚点、`timeout` 从本次 push 重算） |
| `timeout` | 消费截止时间：物化前到期即作废，发 `input.expired`；惰性扫描，不起定时器 task |
| `QUEUE_MAX` | 只有 `DROPPABLE` 受它影响（深度 `>= 50` 即丢并发 `input.dropped`）；其它条目无限排队 |
| 终态帧 | 每回合**恰好一条** `done` / `interrupted` / `error`，且是该回合最后一条事件；`done` 不带 `final_text`，`error` 不带 traceback |

调度语义、`IMMEDIATE` 四相位、安全点与维护插队见
[`design/event-stream.md`](design/event-stream.md)；执行位与删除清单见
[`design/scheduler.md`](design/scheduler.md)。

### 4.5 `ContextChannel`

```python
ContextChannel()
```

| 方法 | 签名 | 语义 |
|---|---|---|
| `queue` | `queue(items: Sequence[ContextItem]) -> None` | 入队待物化 |
| `has_pending` / `pending_count` | `-> bool` / `-> int` | |
| `take_pending` | `take_pending() -> list[ContextItem]` | 取走全部（调用方负责写进消息） |
| `peek_pending` | `peek_pending() -> list[ContextItem]` | 只读 |
| `record_materialized` | `record_materialized(items, *, message_id, turn_id, at=None) -> list[ContextRecord]` | 写审计记录 |
| `history` | `history() -> list[dict[str, Any]]` | 审计记录（纯 JSON） |
| `clear` | `clear() -> None` | 清队列与记录 |

`ContextRecord`（子模块导出）：`source`、`text`、`at`、`message_id`、`turn_id`、`meta`，
`to_dict()` 输出纯 JSON。

### 4.6 realm 子系统

> 2026-11-07：本节的 `Realm` / `BaseRealm` / `RealmContext` / `JsonStateStore` / `RealmTaskScope` /
> `RealmRecord` 实体已搬到 `liorium.realm_base`（§10），`liorium.agent.realm` 只是 re-export，
> 签名不变。写作 API（`@realm_tool` / `save()` / `on_start`）见 §10。

#### `Realm` 协议

```python
class Realm(Protocol):
    id: str
    requires: list[str]
    state_scope: str
    instance_scope: str
    def tools(self) -> list[Any]: ...
    def prompt_fragment(self) -> str: ...
    def middleware(self) -> list[Any]: ...
    def mounts(self) -> dict[str, "VfsMount"]: ...
    async def start(self, ctx: RealmContext) -> None: ...
    async def stop(self, ctx: RealmContext) -> None: ...
```

可选钩子（`BaseRealm` 有默认实现，协议里不强制）：`dirty()`、`mark_dirty()`、
`clear_dirty()`、`async refresh()`、`skills()`、`context_items(turn)`、
`async on_message(message)`（默认抛错 = 不接受消息）、六个 `on_turn_/on_model_/on_tool_` 只读钩子。

#### `BaseRealm`

```python
class BaseRealm:
    id: str = ""
    requires: list[str] = []
    state_scope: str = "agent"
    instance_scope: str = "agent"   # "agent" | "tree"（2026-11-08，见 design/realm-scope.md）
    context_every: int = 0          # 第五拍：每 N 回合问一次（0 = 不参与）
    context_first: bool = False     # 第 1 回合先问一次，再进入 N 的节奏
    context_origins: tuple[str, ...] = ()   # 只对哪些 origin 计时；空 = 全部
```

`instance_scope="agent"`（默认）：每个 Agent 一份实例，状态在各自 `inbox/realm_state/` 下，
**不许**返回挂载点（`RealmManager` 启动期报 `RealmError`）；`"tree"`：整棵树一份实例，
子 Agent 只借它的工具（状态 / 挂载 / 提示词 / 中间件 / 周期上下文都归树根）。


全部方法都有空实现：`tools()` / `prompt_fragment()` / `middleware()` / `mounts()` /
`skills()` / `dirty()` / `mark_dirty()` / `start()` / `stop()` / `context_items()` /
`on_turn_start/end` / `on_model_start/end` / `on_tool_start/end`。
`tools()` 默认收集 `@realm_tool` 方法；`start()/stop()` 默认挂 `self.ctx` 并调
`on_start()/on_stop()`（§10.2）。
**没有** `clear_dirty()` 的默认实现——`RealmManager` 会退化为 `mark_dirty(False)`。

唯一的例外是 **`on_message(message)`**：默认实现**抛** `RealmError`（"不接受消息"），
因为静默丢掉一条外部指令比报错更糟（2026-11-14，见下）。

#### `RealmMessage` 与 `on_message`（宿主 → realm，2026-11-14）

```python
@dataclass(frozen=True)
class RealmMessage:
    realm_id: str                   # 目标 realm（框架填）
    name: str                       # "todo.add" / "webhook.changed"
    data: dict[str, Any] = {}       # 副本（改原 dict 不影响）
    origin: str = "host"            # "host" / "webui" / "cron" / …
```

宿主侧入口（见 `LioriumAgent.send_to_realm`）：

```python
reply = await agent.send_to_realm("todo", "todo.add", {"text": "写 demo"})
reply = await agent.send_to_realm("todo", "todo.add", {"text": "x"}, origin="webui", timeout=5)
```

realm 侧（`BaseRealm.on_message`，可 sync 可 async，返回值原样回给宿主）：

```python
async def on_message(self, message: RealmMessage) -> Any:
    self.items.append(message.data["text"])
    await self.save(items=self.items)
    return f"已加入：{message.data['text']}"
```

| 规则 | 行为 |
|---|---|
| 执行位置 | **调用方的 task 里立即执行**：不排队、不等当前回合结束（与回合并发）⇒ handler 必须廉价，慢活 `ctx.spawn` |
| 返回值 | handler 的返回值原样返回；`None` 合法（纯事件通知） |
| 生命周期 | 未装配 `RealmNotFoundError`；状态非 `running`（停用 / 启动失败）`RealmError`；没实现 `on_message` `RealmError`；agent 未 `start` / 已 `close` `TurnError` |
| 并发 | 同 realm 的消息彼此串行（`RealmRecord.send_lock`），`stop` / `restart` 会等手上那条消息 |
| 树级 realm | 消息由**树根**那份实例处理（子 Agent 的 record 就是根的那条） |
| 事件流 | **不自动发帧**（14 种类型不变）；想留痕就在 handler 里 `ctx.emit(...)` |
| 禁止项 | handler 里调 `refresh_realms` / `set_realm_enabled` / `reset_dialog` / `close` 抛 `TurnError`（会互锁）；也不要向同一个 realm 递归 `send_to_realm` |
| 模型请求 | 完全不变：消息不进历史、不过模型、不影响 prompt / 指纹 |

#### `RealmContext`（子模块 `liorium.agent.realm`）

```python
RealmContext(realm_id: str, vfs: VirtualFileSystem, state: JsonStateStore,
             config: dict[str, Any] = {}, agent_id: str = "",
             inbox_dir: Path | None = None, workspace_root: Path | None = None,
             artifacts: Any = None, agent_spec: Any = None,
             model_input_modalities: tuple[str, ...] = (),
             api_format: str | None = None,
             conversation_id: str = "main",
             tasks: RealmTaskScope = RealmTaskScope(), context: ContextSink | None = None,
             host: RealmHost | None = None,
             model_factory: Callable[[], Any] | None = None,
             chat_model_factory: Callable[[], Any] | None = None)
```

| 成员 | 签名 | 语义 |
|---|---|---|
| `log` | property | `liorium.realm.<realm_id>` logger |
| `spawn` | `spawn(coro, *, name=None) -> asyncio.Task` | **唯一**允许的后台任务入口；`stop` 时统一取消 |
| `state` | `JsonStateStore` | 见下 |
| `config` | `dict[str, Any]` | 本条 realm 的配置（canonical；`RealmSpec.config` 的拷贝） |
| `params` | property `-> dict[str, Any]` | `config` 的只读别名（旧 realm 兼容，2026-11-14） |
| `model` | property `-> Any \| None` | 宿主的 aux 模型（`compact_model_factory`：不思考、无工具）；**每次访问都新建**，归工厂关，realm 不缓存；没注入工厂时为 `None`（2026-11-14） |
| `chat_model` | property `-> Any \| None` | 当前 Agent 的主模型（可思考、可 `bind_tools`）；每次访问都走 `chat_model_factory`；`LioriumAgent.apply()` 换模型后自动刷新；realm 不得 close；独立使用为 `None` |
| `inbox_dir` | `Path \| None` | Agent 根目录（能力包定位自己的数据） |
| `workspace_root` | `Path \| None` | 裸路径基准（`AgentSpec.effective_workspace_root`），可能与 `inbox_dir` 不同 |
| `artifacts` | `Any` | `ArtifactStore` 端口（Agent 的 `OutputStore`）；独立使用可为 `None` |
| `agent_spec` | `Any` | 装配进 Agent 时的 `AgentSpec`（只读，`core` realm 用它读 `toolsets` 与 `media`） |
| `model_input_modalities` | `tuple[str, ...]` | 当前模型 `/models` 上报的输入模态 MIME 列表（用于动态调整核心提示词与 `read` 描述；`apply()` 换模型时刷新） |
| `api_format` | `str \| None` | 当前解析出的 API 格式；无模型元数据时作为媒体能力回退矩阵 |
| `conversation_id` | `str` | `state_scope="conversation"` 的分桶键 |
| `context` | `ContextSink \| None` | 由 `RealmManager` 注入的 Context 通道（`queue(items)` 一个方法） |
| `host` | `RealmHost \| None` | 由 `RealmManager` 注入的宿主端口；独立使用为 `None`（2026-11-14） |
| `inject` | `inject(text, *, source=None, meta=None) -> None` | 推一条 Context 到下一个安全点；同步、永不打断；无通道或空文本抛 `RealmError` |
| `inject_items` | `inject_items(items: Sequence[ContextItem]) -> None` | 推一批现成的（空序列是空操作） |
| `emit` | `emit(name: str, data: Mapping \| None = None) -> None` | 往事件流推一帧 `realm`（2026-11-14）：同步、不开回合、非终态；**无宿主时是空操作**；空事件名抛 `RealmError` |
| `push` | `push(text, *, bucket="environment", auto=False, origin=None, timeout=None, images=(), key="") -> str` | 投入站条目（完全复用 `LioriumAgent.push`）；默认 `ENVIRONMENT` 永不开回合，显式 `"major"` 才开；`auto=True` 只允许 `"major"`（空闲开回合/忙碌注入）；`images` 为 URI 引用；`key` 产生稳定 id `realm:<realm_id>:<key>`；无宿主抛 `RealmError` |
| `interrupt` | `interrupt(reason="realm") -> bool` | 叫停当前回合（同步）；从工具里调用会连带取消工具自身；无宿主抛 `RealmError` |
| `turn` | property `-> TurnInfo \| None` | 当前回合身份；没有回合（或没有宿主）为 `None` |

`ContextSink` 是**结构协议**（只要求 `queue`）：`liorium.realm_base` 不许 import
`liorium.agent`，所以不能直接标注 `ContextChannel`；`ContextChannel` 天然满足它。

**tree 级实例**拿到的是 `TreeRealmContext`（仍是 `RealmContext` 子类）：
`vfs` / `host` / `context` / `turn` / `emit` / `push` / `interrupt` / `inject` /
`inject_items` 一律抛 `RealmError` —— 它们绑的是根 Agent。其余成员委托给根 ctx，
按调用者做事用 §10.4 的 `current_caller()`。

#### 只读钩子（2026-11-14）

`BaseRealm` 上的六个 `async` 方法，全部默认空实现，覆盖即生效（`overrides_hook()` 判定）；
框架只给**覆盖了**的 realm 装适配器（`RealmHooksMiddleware`），没覆盖的一个都不装。

| 钩子 | 签名 | 时机 |
|---|---|---|
| `on_turn_start` | `async (turn: TurnInfo)` | `start` 帧之后、第一次模型调用之前 |
| `on_turn_end` | `async (turn: TurnInfo, outcome: TurnOutcome)` | 收尾、**终态帧之前**；取消路径不保证 |
| `on_model_start` | `async (call: ModelCall)` | 每次模型调用之前 |
| `on_model_end` | `async (call: ModelCall, outcome: HookOutcome)` | 每次模型调用之后（失败也调） |
| `on_tool_start` | `async (call: ToolCall)` | 每次工具执行之前 |
| `on_tool_end` | `async (call: ToolCall, outcome: HookOutcome)` | 每次工具执行之后（工具抛异常也调，`ok=False`） |

**没有 `nxt()`、没有返回值、拿不到 `ModelRequest` / `ToolCallRequest`** —— realm 不能改写模型请求
（契约见 `docs/EXTENDING.md`）。进入按声明序、退出逆序；钩子异常只记日志。

```python
ModelCall(turn: TurnInfo | None, model: str, messages: tuple[Any, ...], index: int = 0)
ToolCall(turn: TurnInfo | None, name: str, args: Mapping[str, Any], call_id: str = "")
HookOutcome(ok: bool, error: str | None = None, elapsed_ms: int = 0)
TurnOutcome(kind: str, error: str | None = None, elapsed_ms: int = 0)   # kind ∈ done/error/interrupted
```

`messages` 是 tuple 快照、`args` 是 `MappingProxyType`：只读。

#### `RealmHost`（结构协议，2026-11-14）

```python
class RealmHost(Protocol):
    def emit(self, name: str, data: Mapping[str, Any]) -> None: ...
    def push(self, text: str, *, bucket: str = "environment",
             auto: bool = False, origin: str = "", timeout: float | None = None) -> str: ...
    def interrupt(self, reason: str = "realm") -> bool: ...
    def turn_info(self) -> TurnInfo | None: ...
```

Agent 侧实现是 `liorium.agent.realm.host.RealmHostPort`（一个 realm 一份，绑定 `realm_id`）。

#### `JsonStateStore`（子模块导出）

```python
JsonStateStore(path: Path, *, realm_id: str = "")
```

| 方法 | 签名 | 语义 |
|---|---|---|
| `load` | `load() -> None` | 读盘；损坏抛 `RuntimeError`（不静默重建） |
| `flush` | `flush() -> None` | 原子落盘（临时文件 + replace）；未脏则不写 |
| `get` | `async get(key: str, default: Any = None) -> Any` | 读锁 |
| `set` | `async set(key: str, value: Any) -> None` | 立刻 `json.dumps` 校验；不可序列化直接抛错 |
| `delete` | `async delete(key: str) -> bool` | 返回是否真的删了 |
| `all` | `async all() -> dict[str, Any]` | 副本 |
| `update_many` | `async update_many(values: dict[str, Any]) -> None` | 批量写 |
| `updated_at` | property `-> float` | 文件 mtime，不存在为 `0.0` |

#### `RealmTaskScope`（子模块导出）

```python
RealmTaskScope(*, log_name: str = "realm")
```

`spawn(coro, *, name=None) -> asyncio.Task`、`async cancel_all(timeout: float = 5.0)`、
`__len__`。**全仓库唯一允许调用 `asyncio.create_task` 的地方**（架构守卫白名单）。

#### `RealmRecord`（子模块导出）

`spec_id`、`instance`、`order`、`state`、`error`、`started_at`、`context`、`tools`、
`context_due`（`None` = 还没从 state 读回）、`context_injections`；property `id`（等于 `spec_id`）。

#### `RealmManager`（子模块 `liorium.agent.realm`）

```python
RealmManager(*, agent_id: str, vfs: VirtualFileSystem, state_dir: Path,
             factories: dict[str, RealmFactory] | None = None,
             on_turn_event: Callable[[Event], None] | None = None,
             conversation_id: str = "main",
             context_channel: ContextChannel | None = None,
             parent: RealmManager | None = None,
             host_factory: Callable[[str], Any] | None = None,
             borrowed_by_children: Callable[[str], bool] | None = None)
```

挂载记账按 manager（`self._mount_prefixes`）：同一个 tree 实例挂进父子两棵树时，
各自的边各管各的；`stop_all()` 只拆本 manager 的边，不停别人的实例。
`borrowed_by_children(realm_id)` 为真时，tree realm 的 `stop` / `restart` /
`set_enabled` 抛 `RealmError`（子树的挂载会指向旧实例）。

| 方法 | 签名 | 语义 |
|---|---|---|
| `assemble` | `assemble(specs: Iterable[Any]) -> None` | 建实例 + `requires` 拓扑排序；没工厂 `RealmNotFoundError`，缺依赖/成环 `RealmDependencyError`，id 不一致 `RealmError` |
| `start_all` / `stop_all` | `async -> None` | 按拓扑序启动；停止按反序 |
| `start` | `async start(realm_id: str) -> None` | 建 `RealmContext`（含状态文件）、挂载、取工具、查冲突；失败标 `failed` 并撤挂载（降级但可用） |
| `stop` | `async stop(realm_id: str) -> None` | 取消后台任务、flush 状态、撤挂载 |
| `restart` | `async restart(realm_id: str, *, spec: Any = None) -> None` | 先停旧 →（可选换实例）→ 起新 |
| `set_enabled` | `async set_enabled(realm_id: str, enabled: bool) -> bool` | 只开关一个已装配的 realm（装配集合不变）；返回状态是否真的变了。停用后 `status()` 显示 `stopped`，工具 / 挂载 / prompt 段不再生效 |
| `context_cadence` | `context_cadence(realm_id: str) -> int` | 该 realm 的第五拍节奏（`RealmSpec.params` 覆盖类属性；`0` = 不注入） |
| `refresh` | `async refresh() -> bool` | 刷新所有自报 `dirty()` 的运行中 realm；返回是否重建过部件 |
| `mark_all_dirty` | `mark_all_dirty() -> list[str]` | 给支持 `mark_dirty()` 的运行中 realm 置脏，返回 id 列表 |
| `skill_names` | `skill_names() -> list[str]` | 汇总 `skills()` 条目（进 prompt 技能清单） |
| `context_for_turn` | `async context_for_turn(turn: TurnInfo) -> list[ContextItem]` | 第五拍：按每个运行中 realm 的节奏收集本回合要注入的 Context；**不改历史**（见下） |
| `reset_conversation_state` | `async reset_conversation_state() -> list[str]` | 停 → 删当前会话状态文件 → 重启；返回被重置的 realm id |
| `tools` | `tools() -> list[Any]` | 运行中 realm 的工具（声明序） |
| `prompt_fragments` | `prompt_fragments() -> list[tuple[str, str]]` | `(realm_id, fragment)` |
| `realm_middlewares` | `realm_middlewares() -> list[Any]` | 追加到基座**外层**的中间件 |
| `attach_specs` | `attach_specs(specs: Iterable[Any]) -> None` | 登记 spec（`ctx.params` 来源） |
| `status` | `status() -> list[Any]` | `list[RealmStatus]` |
| `record` | `record(realm_id: str) -> RealmRecord` | 未装配抛 `RealmNotFoundError` |
| `send` | `async send(realm_id: str, message: RealmMessage, *, timeout: float \| None = None) -> Any` | 宿主消息的实现层（2026-11-14，通常由 `LioriumAgent.send_to_realm()` 调用）：检查状态 → 取 `record.send_lock` → 调 `on_message()`；同 realm 串行，`stop` 会等它 |
| `order` / `factories` / `conversation_id` | property / 属性 | 启动顺序、工厂表、会话 id |

`RealmFactory`（子模块导出）：`Callable[[Any], Realm]`。

#### 第五拍：`context_for_turn()` 的语义

`TurnWorker._prepare_turn` 在回合开始时调用一次，把返回值排进 `ContextChannel`；
`ContextMergeMiddleware` 在下一个安全点物化成独立 `<context>` user 消息。

| 规则 | 行为 |
|---|---|
| `context_every = 0` | 一次都不问（默认；现有 realm 零成本） |
| `record.state != "running"` | 跳过（`/realm disable` 或启动失败）：不消费周期、不注入 |
| 计时 | 每个 origin 匹配的回合 `due -= 1`；归零那一回合调用 `context_items(turn)` |
| 参数 | `RealmSpec.params["context_every"]` / `["context_first"]` 覆盖类属性；非法值记 warning 按 `0` |
| 返回空 | **不消费周期**（`due` 停在 0，下一回合继续问） |
| 返回非空 | `record.context_injections += 1`，相位重置为 N 并落盘到 realm 自己的 state（保留键 `__context_due__`） |
| 归一化 | `None` / `str` / `ContextItem` / 序列；`str` 自动包成 `ContextItem(source=f"realm:{id}")`；空串丢弃；其它类型记 error 跳过 |
| 异常 | 记 `realm context_items 失败，本回合跳过: <id>: <exc>`，只跳过该 realm，不改 `record.state` |

`TurnInfo(index: int, id: str, origin: str = "user")`：`index` 是"本进程第几个回合"，
与事件里的 `turn_id`（`f"{agent_id}#{index}"`）同一个计数器。

状态文件位置由 `state_scope` 决定：`agent` → `state_dir/<id>.json`；
`conversation` → `state_dir/<id>/conversation-<conversation_id>.json`；其它值抛 `RealmError`。

#### `SubagentRealm`

```python
SubagentRealm(*, parent: LioriumAgent, config: dict[str, Any] | None = None)
```

`id="subagents"`、`state_scope="agent"`、`instance_scope="tree"`。装配方式：spec 里写
`RealmSpec(id="subagents")`，工厂由 `LioriumAgent.start()` 自动注册。

| 成员 | 签名 | 语义 |
|---|---|---|
| `params` | `{"default_toolsets": tuple, "max_depth": int, "max_children": int}` | 默认工具集是 `("read","search","find","write","edit")`；`max_depth` 默认取 `limits.max_subagent_depth`；`max_children` 默认 `0` = 不限制 |
| `mounts` | `mounts() -> dict[str, VfsMount]` | `/subagents`（可写） |
| `tools` | `tools() -> list[Any]` | `wait_for_subagent`、`wait_for_subagents`、`stopSubagent`；删除走 `remove subagents://<name>`（建 / 启动 / 改工具集 / 列表走 `subagents://` 的写接口） |
| `subagents://` 写接口 | `TASK.md` / `input.md` / `toolsets.md` | 写 `TASK.md` = 建子代理或改任务；写 `input.md` = 启动一回合；写 `toolsets.md` = 改工具集；`read subagents://` = 列表 |
| `children` | `dict[str, ChildRecord]` | 子代理记录；`max_children` 为上限（含重启后恢复的）；进程重启后由名册重建 |
| `create_child` | `async create_child(name: str, prompt: str, *, toolsets: str = "") -> str` | 名字必须匹配 `^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$`；返回 JSON（`resumed` = 目录里已有旧 checkpoint） |
| `invoke_child` | `async invoke_child(name: str, message: str) -> str` | 异步启动（走 `ctx.spawn`），先落盘再起跑 |
| `wait_child` | `async wait_child(name: str, *, timeout: float = 600.0) -> str` | 等结果；超时返回状态与已有输出 |
| `wait_children` | `async wait_children(names, *, mode: str = "all", timeout: float = 600.0) -> str` | 等一组（`all` / `any`） |
| `stop_child` | `async stop_child(name: str) -> str` | `interrupt()` + 取消任务 + 等收尾 |
| `remove_child` | `async remove_child(name: str) -> str` | 删记录 + 卸投影 + 关 Agent + **删目录**（含对话与产出，不可恢复） |
| `shutdown` | `async shutdown() -> None` | 取消/关闭全部子代理并回写名册（`close()` 会调） |
| `set_final_result` | `async set_final_result(record: ChildRecord, text: str) -> None` | 子代理侧 `finalResultTool` 的落点：写 `final_result`、发 `finalResult` 事件、立刻落盘 |
| `subscribe` / `unsubscribe` | `subscribe() -> asyncio.Queue` / `unsubscribe(queue) -> None` | 宿主订阅子代理事件 |
| `events` | `async events() -> AsyncIterator[dict[str, Any]]` | 子代理事件流（realm 自己暴露，不是 Agent 的第二条事件流） |

**状态持久化**（2026-11-08，见 [`design/subagent-state.md`](design/subagent-state.md)）：
名册写 `inbox/realm_state/subagents.json`（`JsonStateStore`，含 `version`），正文写
`inbox/subagents/<name>/{TASK,output,finalResult}.md` —— 结构化元数据与正文分家，
名册始终很小。`finalResult.md` 由子代理自己的 `SubagentResultRealm`（工具
`finalResultTool`，每个子代理一份 `instance_scope="agent"` 实例）写入；模型漏调时
`done` 退化为全文输出。`ChildRecord.status` ∈ `idle` / `running` / `done` / `error` / `stopped` /
`interrupted`；上次进程退出时仍在 `running` 的，恢复时标 `interrupted` 并回写名册。
子代理的对话本来就在 `<child>/checkpoint.db`（`thread_id = "subagent-<name>"`），
所以恢复后再次 `invoke_child` 是**接着聊**，不是重开。

---

## 5. `liorium.memory`

`from liorium.memory import MemoryRealm, SqliteMemoryStore, EntityGraph, ...`。只依赖标准库 +
`liorium.core` + `liorium.vfs`（允许 import `liorium.agent`，当前未使用）。语义级检索相关的子模块另有依赖：
`liorium.memory.vectors` 需要 `numpy` + `nano-vectordb`，`liorium.memory.embeddings` 需要 `httpx`
（都在 `liorium-memory[vector]` extra 里；不装就只有关键词检索，核心功能不受影响）。

> 实现说明、42 个旧接口的映射、**全部偏差**见 [MEMORY](MEMORY.md)。

### 5.1 常量

| 名字 | 值 | 语义 |
|---|---|---|
| `MOUNT_PREFIX` | `"/memories"` | 挂载点 |
| `SCHEME` | `"memories"` | scheme |
| `STORE_DIR_NAME` | `"memory"` | 默认目录 `<inbox>/memory` |
| `MIN_SCORE_PATCH` / `MAX_SCORE_PATCH` | `-0.15` / `0.15` | `set_score_patch` 的闭区间 |

### 5.2 `SqliteMemoryStore`

```python
SqliteMemoryStore(
    db_path: Path | str, *,
    content_dir: Path | str | None = None,      # 默认 <db 父目录>/content
    index_dir: Path | str | None = None,        # 默认 <db 父目录>/index
    keyword_index: bool = True,                 # 关掉就不建 fts.sqlite
    fts_cache_mb: int = 20,
)
```

与旧 `memory.sqlite` **同 schema v1**（`nodes` / `edges` / `tags` / `chunks` / `tasks`），
正文在 `<store_dir>/content/<path>`。单连接 + `RLock` 串行化；WAL + `busy_timeout=5000`；
`schema_version != 1` 直接 `RuntimeError`（不静默迁移）。

读写：

| 方法 | 签名 | 语义 |
|---|---|---|
| `close` | `close() -> None` | 关主库 + side-car；也支持 `with` |
| `revision` | `revision() -> tuple[int, int, float]` | `(节点数, 分块数, 最大 updated_at)`；realm 用它判脏 |
| `node` | `node(path: str) -> MemoryNode \| None` | 单节点元数据 |
| `children` | `children(path: str = "/", *, limit: int \| None = None, offset: int = 0) -> list[MemoryNode]` | 一层子节点（目录在前；可省略 limit 取全部） |
| `count_children` / `count_files` / `chunk_count` | `(path: str = "/") -> int` / `() -> int` / `() -> int` | 只走 `COUNT(*)` |
| `all_nodes` | `all_nodes() -> list[MemoryNode]` | 全量（浅层在前；大库慎用） |
| `tags_of` | `tags_of(path: str) -> tuple[str, ...]` | 标签（插入序） |
| `read` | `read(path: str) -> MemoryEntry` | 不存在 `FileNotFoundError`，目录 `IsADirectoryError`；图片/二进制进 `data` |
| `write` | `write(path: str, text: str, *, description: str \| None = None, declared_by: str = "agent", tags: Iterable[str] \| None = None, index: bool = True) -> MemoryNode` | 覆盖写；自动建祖先；`index=True` 时重建分块并同步关键词索引 |
| `write_attachment` | `write_attachment(path: str, data: bytes, *, content_type: str = "image/png", description: str = "", declared_by: str = "agent") -> MemoryNode` | 二进制附件；`[image:<type>] <description>` 生成一个可检索 chunk |
| `mkdir` | `mkdir(path: str, *, description: str = "") -> MemoryNode` | 建目录（幂等） |
| `delete` | `delete(path: str) -> bool` | 目录递归删；`/` 不允许删 |
| `set_tags` | `set_tags(path: str, tags: Iterable[str], *, managed_by: str \| None = None) -> MemoryNode` | 整组替换；**不刷** `updated_at` |
| `set_score_patch` | `set_score_patch(path: str, score_patch: float) -> MemoryNode` | ±0.15，越界 `ValueError`；不刷 `updated_at` |
| `rename` / `move` / `copy` | `rename(path, new_name) -> str` / `move(path, dest_dir) -> str` / `copy(src, dest) -> str` | 子树路径重写 + 正文搬移 + chunk 重算 |
| `search` | `search(query: str, *, scope: str = "/", top_k: int = 5, tags: Iterable[str] = ()) -> list[SearchHit]` | **纯词法**打分（tf-idf + 标签/路径/新鲜度/`score_patch`）；`tags` 有交集即命中 |
| `advanced_search` | `advanced_search(query: str \| None = None, *, scope: str = "/", tags: Iterable[str] = (), tag_logic: str = "AND", date_from: str \| None = None, date_to: str \| None = None, declared_by: str \| None = None, content_type: str \| None = None, top_k: int = 20, sort_by: str = "relevance", sort_order: str = "desc") -> list[dict[str, Any]]` | 多条件检索；**只返回文件** |

变更流 / 任务（宿主 API，不是模型工具）：

| 方法 | 签名 | 语义 |
|---|---|---|
| `changed_nodes` | `changed_nodes(since_ts: float, *, scope: str = "/", tags: Iterable[str] = (), include_entities: bool = False, limit: int \| None = None) -> list[dict[str, Any]]` | 之后被写过的节点 |
| `add_task` / `update_task` / `get_tasks` | `add_task(task_type, payload=None) -> dict` / `update_task(task_id, status, error="") -> None` / `get_tasks(*, limit=200) -> list[dict]` | `tasks` 表 |

派生索引：

| 成员 | 签名 | 语义 |
|---|---|---|
| `fts` | property `-> FtsIndex \| None` | 关键词索引（惰性创建；`keyword_index=False` 时为 `None`） |
| `vector_index` | `bool`（属性） | 打开后写库会入队向量任务（由启用向量检索的一方置 True） |
| `chunk_rows` / `iter_chunk_ids` / `chunk_rows_by_ids` / `existing_chunk_ids` | 流式/批量读分块 | 重建索引、向量对账用 |
| `reindex_keyword` | `reindex_keyword() -> int` | 从 `chunks` 全量重建 FTS，返回条数 |
| `keyword_index_status` | `keyword_index_status() -> dict[str, Any]` | `{enabled, stale, indexed, chunks, pending_vectors}` |
| `meta_many` / `preview_many` | `meta_many(paths) -> dict[str, dict]` / `preview_many(paths) -> dict[str, str]` | 批量取检索后要用的元数据 / 首块片段 |

### 5.3 数据模型

| 名字 | 字段 | 语义 |
|---|---|---|
| `MemoryNode` | `path`、`kind`（`"dir"`/`"file"`）、`name`、`description`、`updated_at`、`content_type`、`chunk_count`、`score_patch`、`tags`；property `uri` | 路径节点只读投影 |
| `MemoryEntry` | `path`、`name`、`description`、`updated_at`、`tags`、`content_type`、`text`、`data`、`line_count`；property `is_image` | 一次读取结果 |
| `SearchHit` | `path`、`score`、`snippet`、`description`、`updated_at`、`tags`、`chunk_index`；property `uri`；`to_dict()` | 纯词法检索命中 |
| `SearchResult` | `path`、`score`、`snippet`、`description`、`updated_at`、`tags`、`sources`、`matched_chunks`；property `uri`；`to_dict(content=None)` | 融合后的检索结果（`sources` ∈ `keyword`/`vector`/`graph`） |
| `Entity` | `id`（`ent_*`）、`name`、`entity_type`、`description`、`properties`、`kb_refs`、`created_at`、`updated_at`；`to_dict()` | 实体（`nodes.type="entity"`，`path` 为 `NULL`） |
| `Relation` | `source`、`target`、`type`、`key`；`to_dict()` | 一条边 |

### 5.4 辅助函数

| 名字 | 签名 | 语义 |
|---|---|---|
| `normalize_memory_path` | `normalize_memory_path(path: str) -> str` | `a/b` → `/a/b`；含 `..` 抛 `ValueError` |
| `chunk_text` | `chunk_text(text: str, *, max_chars: int = 3000, overlap: int = 300) -> list[str]` | 带重叠切块 |
| `tokenize` | `tokenize(text: str) -> list[str]` | ASCII 词 + 中文二元组，去重保序（查询侧） |

### 5.5 `MemoryRealm`

```python
MemoryRealm(
    spec: Any = None, *,
    store: SqliteMemoryStore | None = None,
    embedder: Embeddings | None = None,            # OpenAI 兼容 embedding 服务
    vectors: VectorBackend | None = None,          # 分块向量后端
    entity_vectors: VectorBackend | None = None,   # 实体名向量（去重）
    extractor: EntityExtractor | None = None,      # LLM 实体抽取
    search_config: SearchConfig | None = None,
)
```

`id="memory"`、`requires=("core",)`、`state_scope="agent"`。`RealmSpec.config` 由
`MemoryRealm.Config = MemoryConfig` 校验（见 [MEMORY §8](MEMORY.md)）：`dir` / `db_path` /
`content_dir` / `list_limit` / `keyword_index` / `vectors` / `extraction` / `embed` /
`maintenance_enabled`（严格布尔，默认 `false`）。
2026-11-14 起 realm **自组装**：`config.embed` 有值时自己造 embedding 后端与分块/实体向量库
（需要 `liorium[vector]`），`config.extraction` 打开时用 `ctx.model` 造 `LlmExtractor`；
自己造的服务由 `stop()` 关闭。宿主仍可显式注入服务（工厂闭包），注入的优先且不由 realm 关闭。

| 成员 | 签名 | 语义 |
|---|---|---|
| `start` / `stop` | `async start(ctx)` / `async stop(ctx)` | 开库、建空投影、体检并（必要时）重建关键词索引、起索引器；`stop` 先收尾索引器再关库 |
| `mounts` | `mounts() -> dict[str, VfsMount]` | `{"/memories": ...}`（可写） |
| `tools` | `tools() -> list[Any]` | 6 个工具，见 5.6；删除走核心 `remove` |
| `prompt_fragment` | `prompt_fragment() -> str` | 用法说明（含是否有语义检索） |
| `middleware` / `skills` | `() -> list` | 空 |
| `dirty` / `mark_dirty` / `clear_dirty` / `refresh` | 见 realm 协议 | 按 `store.revision()` 对账；投影懒加载，不重建树 |
| `store` | property `-> SqliteMemoryStore \| None` | 未 `start()` 且未注入时为 `None` |
| `graph` | property `-> EntityGraph` | 实体/关系（惰性构建，可用注入的 store） |
| `search_engine` | property `-> MemorySearch` | 混合检索器（惰性构建） |
| `search` | `search(query, *, scope="/", top_k=5, tags=None) -> list[dict]` | 同步、纯词法（兼容旧调用） |
| `asearch` | `async asearch(query, *, scope="/", top_k=5, tags=None, return_mode="compact", mode="auto") -> list[dict]` | 混合检索（工具走这个） |
| `list_dir` | `list_dir(path="/", *, limit=200, offset=0) -> tuple[list[MemoryNode], int]` | 分页列一层 |
| `delete` / `set_tags` / `set_score` | 见 `remove memories://...` / `memory_tag` / `memory_score` | 写操作，返回 dict |
| `drain_index` | `async drain_index(*, max_batches=200) -> int` | 把待向量化作业跑完（CLI/测试） |
| `drain_extraction` | `async drain_extraction(timeout=10.0) -> None` | 等后台抽取收尾（测试/CLI） |
| `add_chat_record` | `add_chat_record(user_text, assistant_text, *, attachments=None) -> dict` | **API**：`/records/…` + 记录实体 + `from`/`next` 链 |
| `write_diary` | `write_diary(content: str) -> dict` | **API**：`/diary/…` + diary 记录实体 |
| `declare_file_update` | `declare_file_update(file_path: str, kb_path: str \| None = None) -> dict` | **API**：把宿主本地 UTF-8 文件导入 `/imports/<name>` |
| `write_attachment` | `write_attachment(path, data, *, content_type="image/png", description="") -> dict` | 写二进制并索引描述 |

状态文件 `realm_state/memory.json` 的键：`db`、`content_dir`、`entries`（文件数）、`top_level`、
`entities`（实体数）、`vectors`（向量条数，未启用为 0）、`index`（`keyword_index_status()`）、
`maintenance`（Araya 维护状态）。

**Araya 记忆自动维护（可选，默认关闭）**：`MemoryRealm` 通过 `ctx.capability("core.execute")`
注册 `araya` execute 模块（关闭时仍注册，`status().enabled=false`；`trigger()` 拒绝并报
`maintenance disabled in profile`）。方法白名单：

| 方法 | 说明 |
|---|---|
| `async status()` | `enabled` / `running` / `run_id` / `idle_minutes` / `idle_seconds` / `watermark_ts` / `pending_trigger` / `last_run` / `last_error` |
| `async changes(since_ts=None, scope="/", tags="", include_entities=False, limit=50, offset=0)` | 查变更节点；默认排除 `/araya/`，返回 `{since_ts, count, truncated, items}` |
| `async runs(limit=10)` / `async log(run_id=None)` | 列出 / 读取 `/araya/log/<run_id>.md` |
| `async trigger(reason="manual")` | 未运行→`scheduled`；运行中→合并为 `queued_after_current`；不阻塞 execute |
| `async configure(idle_minutes=...)` | 只改 realm state 的空闲阈值；未知参数（含 `enabled`）报错 |

其余配置 / 状态在 `maintenance` 状态键（`idle_minutes=30`、`last_user_activity_ts`、
`last_trigger_ts`、`watermark_ts`、`last_run_status`、`last_error`、`last_run`、`pending_trigger`、
`run_seq`）。维护使用 `ctx.chat_model`（当前主模型，可思考），单轮上限 80 步 / 15 分钟；
每轮维护创建一个隔离的临时 `LioriumAgent`（内部 `ArayaToolRealm`，运行结束关闭并清理临时目录），
不再由 Araya 直接维护 `bind_tools` 消息循环。工具输出走正常 `OutputStore` / `ArtifactStore`
包装（默认 `max_tool_output_chars=120`，不调高阈值绕过），子 Agent 正常挂载 `/artifacts` 并与父
Context 的 `ctx.artifacts` 共享（父为空时为每轮临时目录创建正常 `OutputStore`）；关闭子 Agent
不会调用 `reset()` / 清空父 artifact。
内部工具 `artifact(artifact_id, begin_line, end_line)` 按 1-indexed 闭区间读取 artifact 文本
（支持裸 id / `artifact://` / `artifacts://`、负行号、越界 clamp、起止交换，非法输入返回
`{"status":"error","error":"..."}`）；图片 / 多模态 artifact 只返回 `content_type`、描述与
`media` 列表（`kind` / `mime` / `bytes`）与 `media_count` 等元数据，不返回 base64 或二进制。

多模态记忆读取：`ArayaToolRealm` 把父 `MemoryRealm` 的 `/memories` 投影以只读挂载到子 Agent
私有 VFS。`araya_read_file` 对文本记忆保持原 JSON；对图片 / 音频 / 视频附件返回标准
`multimodal_tool_result`，分别带 `image_refs` / `audio_refs` / `video_refs`（值为
`memories://<path>`），不内联 base64；其他二进制只返回 `content_type` / `description` / `bytes`
等元数据。`mm_bridge` 只在模型请求期通过只读 `/memories` 解析引用，临时注入图片 / 音视频块，
不写回 ToolMessage、checkpoint、artifact store 或日志；子 Agent 继承父 `AgentSpec.media`
的图片 / 视频 / 音频门控与 Files API / `native` 覆盖（`api_format` 与模型输入模态取父上下文可用值）。
`araya_list_tree` 的条目包含 `content_type`。

`/auto_index.md` 正常建索引，`/araya/log/*` 与 `/araya/private_data/*` 强制 `index=False`
（不建分块 / 向量，仍可用 VFS 读）；内部 `araya_*` 与 `artifact` 工具不进入
`MemoryRealm.tools()`。保留 `run_tool_loop(...)` 兼容入口，但内部同样通过临时 `LioriumAgent`
运行；`liorium-memory` 不在模块顶层导入 `LioriumAgent` / `OutputStore`，关闭维护时不创建子
Agent。

### 5.6 模型工具（6 个，`build_memory_tools(realm)`，顺序稳定）

| 工具 | 签名 | 返回 |
|---|---|---|
| `memory_search` | `async (query, scope="/", top_k=5, tags="", return_mode="compact")` | JSON。`return_mode`：`compact` / `snippets` / `paths` / `full` |
| `memory_list` | `async (path="/", limit=50, offset=0)` | JSON（`total`/`offset`/`returned`/`items`）；`limit` 夹到 1–500 |
| `memory_tag` | `async (path, tags)` | JSON；`tags` 逗号分隔，空串清空 |
| `memory_score` | `async (path, score_patch)` | JSON；±0.15，越界被拒 |
| `memory_graph` | `async (action, target="", depth=1)` | `action`：`neighbors`（实体 id）/ `detail`（实体 id）/ `search`（名字片段）/ `entities_of`（记忆路径） |
| `memory_attach` | `async (path, content_base64, content_type="image/png", description="")` | 存二进制附件；描述可被检索 |

重命名 / 移动 / 复制 / 多条件检索 / 变更流 / 任务 / 聊天记录 / 日记 / 声明文件更新都是 **API，不是模型工具**
（与既有实现一致：这些要么是宿主职责，要么模型没有足够信息）。

工具出错返回 `{"status": "error", "error": "..."}` 文本，不炸回合。

### 5.7 子系统（`liorium.memory.*` 子模块）

| 模块 | 关键符号 | 说明 |
|---|---|---|
| `fts` | `FtsIndex`、`tokenize_terms`、`query_terms`、`match_expression`、`FtsHit` | side-car FTS5（预分词）+ 向量任务队列 |
| `vectors` | `VectorBackend`、`NanoVectorBackend`、`VectorRecord`、`VectorHit`、`EMBED_DIM=1536`、`METADATA_KEYS` | 与旧 `chunks.vdb` 同格式 |
| `embeddings` | `Embeddings`、`OpenAICompatibleEmbeddings`、`EmbeddingError` | OpenAI 兼容 `/embeddings`（httpx，批量+并发+维度校验） |
| `search` | `MemorySearch`、`SearchConfig`、`SearchResult`、`MODES`、`RETURN_MODES` | RRF 融合（关键词 + 向量 + 图谱） |
| `indexer` | `MemoryIndexer` | 后台消费向量队列（重试/丢弃/对账） |
| `graph` | `EntityGraph`、`Entity`、`Relation`、`ENTITY_TYPES`、`RELATION_TYPES`、`FROM_EDGE` | 实体/关系（递归 CTE，无投影） |
| `extract` | `EntityExtractor`、`LlmExtractor`、`MemoryExtractor`、`ExtractionResult`、`parse_extraction_json`、`EXTRACTION_PROMPT` | 抽取流水线（单飞 + 上下文隔离） |
| `migrate` | `migrate_legacy_json`、`needs_migration`、`MigrationReport`、`MigrationError` | 旧 JSON 库 → SQLite |
| `araya` | `ArayaMaintainer`、`ArayaAPI`、`MaintenanceState`、`ArayaToolRealm`、`ArayaToolContext`、`build_araya_tools`、`run_araya_agent`、`run_tool_loop` | 自动维护子系统：状态 / 空闲触发 / 内部工具（含 `artifact`）/ 每轮临时 `LioriumAgent` 封装（共享 Artifact、只读 `/memories` 多模态引用）/ execute API |

---

## 6. `liorium.skills`

`from liorium.skills import SkillsRealm, discover_skills, ...`。

### 6.1 常量与数据

| 名字 | 值 / 字段 | 语义 |
|---|---|---|
| `MOUNT_PREFIX` | `"/skills"` | 挂载点（只读） |
| `SCHEME` | `"skills"` | scheme |
| `SKILLS_DIR_NAME` | `"skill.d"` | 默认目录 `<inbox>/skill.d` |
| `Skill` | `slug`、`path`、`name`、`description`、`version`；property `skill_md`、`uri`；方法 `to_dict()` | 一个已安装技能（只描述磁盘事实） |

### 6.2 函数

| 名字 | 签名 | 语义 |
|---|---|---|
| `discover_skills` | `discover_skills(root: Path \| str) -> list[Skill]` | 扫描 `<root>/<slug>/SKILL.md`；隐藏目录（`.` / `_` 开头）与没有 `SKILL.md` 的目录跳过 |
| `catalog_signature` | `catalog_signature(root: Path \| str) -> tuple[tuple[str, int, int], ...]` | `(slug, SKILL.md mtime_ns, 目录 mtime_ns)` 有序元组；`dirty()` 用它 |
| `read_skill_meta` | `read_skill_meta(skill_dir: Path) -> dict[str, Any]` | 优先 `_meta.json`，否则 `SKILL.md` frontmatter；一定带 `slug`，缺 `version` 补 `"0.0.0"` |
| `split_frontmatter` | `split_frontmatter(text: str) -> tuple[dict[str, Any], str]` | `(frontmatter, 正文)`；没有 frontmatter 返回 `({}, text)` |

### 6.3 `SkillsRealm`

```python
SkillsRealm(spec: Any = None, *, skills_dir: str | Path | None = None)
```

`id="skills"`、`state_scope="agent"`。`params` 键：`skills_dir`（默认 `<inbox>/skill.d`）、
`max_prompt_skills`（默认 20，不能为负）。

| 成员 | 签名 | 语义 |
|---|---|---|
| `start` / `stop` | `async -> None` | 发现技能、建挂载树、写状态（`root` / `skills` / `count`） |
| `mounts` | `mounts() -> dict[str, VfsMount]` | `/skills` 只读挂载 |
| `tools` | `tools() -> list[Any]` | `list_skills`（返回 `{"skills": [...]}` JSON） |
| `prompt_fragment` | `prompt_fragment() -> str` | 没有技能时返回空串 |
| `skills` | `skills() -> list[str]` | 预载进 system prompt 的清单条目（超上限给一句提示） |
| `dirty` / `mark_dirty` / `clear_dirty` | `-> bool` / `mark_dirty(flag: bool = True)` / `-> None` | mtime 指纹变了就脏；`mark_dirty(True)` 强制脏 |
| `root` | property `-> Path \| None` | 技能根目录 |
| `list_skills` | `list_skills() -> list[dict[str, str]]` | 结构化清单 |
| `list_skills_json` | `list_skills_json() -> str` | JSON 形态（工具用） |
| `middleware` | `-> list[Any]` | 空 |

---

## 7. `liorium.mcp`

`from liorium.mcp import McpRealm, McpServerConfig, ...`。

### 7.1 配置与协议

| 名字 | 签名 / 字段 | 语义 |
|---|---|---|
| `McpServerConfig` | `id: str`、`transport: str = "stdio"`、`command: str = ""`、`args: tuple[str, ...] = ()`、`url: str = ""`、`headers: Mapping[str, str] = {}`、`env: Mapping[str, str] = {}`、`enabled: bool = True`、`description: str = ""` | 可序列化配置（进 `RealmSpec.params`）。`transport` 接受 `stdio` / `sse` / `streamable-http`（别名 `http`、`streamable_http`）；`stdio` 必须有 `command`，其它必须有 `url`，否则 `ValueError` |
| `McpServerConfig.from_dict` | `from_dict(server_id: str, raw: Mapping[str, Any]) -> McpServerConfig` | 从 dict 构造 |
| `McpServerConfig.to_dict` | `to_dict() -> dict[str, Any]` | |
| `McpToolSpec` | `name: str`、`description: str = ""`、`input_schema: Mapping[str, Any] = {}`；方法 `to_dict()` | 运行时发现的工具 |
| `McpClient` | `server_id: str`；`async connect()`、`async list_tools() -> list[McpToolSpec]`、`async call_tool(tool_name, arguments) -> str`、`async close()` | 传输无关端口（宿主可注入） |
| `SdkMcpClient` | `SdkMcpClient(config: McpServerConfig)` | 官方 SDK 实现；`mcp` 延迟导入，没装时 `connect()` 抛 `McpError` |
| `McpError` | `RuntimeError` 子类 | 连接/调用失败 |
| `TRANSPORTS` | `("stdio", "sse", "streamable-http")`（子模块导出） | 支持的传输 |

### 7.2 `McpRealm`

```python
McpRealm(spec: Any = None, *, client_factory: Callable[[McpServerConfig], McpClient] | None = None)
```

`id="mcp"`、`state_scope="agent"`。`params` 键：

| 键 | 默认 | 语义 |
|---|---|---|
| `servers` | `{}` | `{server_id: {...}}` 或 `[{ "id": ..., ...}]`；配置见 `McpServerConfig` |
| `strict` | `False` | 所有 server 都连不上时：`True` ⇒ realm 启动失败；`False` ⇒ 留空工具、记 error |
| `prefix_tools` | `True` | 工具名是否加 `<server>_` 前缀 |
| `retry_initial` | `30.0` | 失败 server 首次重连等待（秒），之后按 2 倍退避 |
| `retry_max` | `300.0` | 退避上限（秒） |

| 成员 | 签名 | 语义 |
|---|---|---|
| `start` / `stop` | `async -> None` | 连接、发现工具、写状态；`stop` 关所有 client |
| `refresh` | `async refresh() -> None` | 重连（dirty 后由 `RealmManager` 在回合边界调） |
| `tools` | `tools() -> list[Any]` | 按当前连接的工具规格构造（名字 `<server>_<tool>`） |
| `prompt_fragment` | `prompt_fragment() -> str` | 列出已连接 server 与工具名 |
| `skills` / `middleware` | `-> list[Any]` | 空 |
| `dirty` / `mark_dirty` / `clear_dirty` | `-> bool` / `mark_dirty(flag: bool = True)` / `-> None` | 配置签名变了、宿主置脏，或失败 server 到了退避重试时间 |
| `set_servers` | `set_servers(servers: Iterable[McpServerConfig \| Mapping[str, Any]] \| Mapping[str, Any]) -> None` | 替换配置并标脏（宿主唯一入口） |
| `enabled_servers` | property `-> list[McpServerConfig]` | `enabled=True` 的配置 |
| `clients` | property `-> dict[str, McpClient]` | 已连接 client 副本 |
| `tool_specs` | property `-> dict[str, list[McpToolSpec]]` | 每个 server 的工具规格 |
| `tool_names` | `tool_names() -> list[str]` | 暴露给模型的工具名（排序） |
| `exposed_name` | `exposed_name(server_id: str, tool_name: str) -> str` | 前缀规则 |
| `status` | `status() -> list[dict[str, Any]]` | 每个 server 的 `id` / `enabled` / `transport` / `connected` / `tools` / `error` |
| `call_tool` | `async call_tool(server_id: str, tool_name: str, arguments: Mapping[str, Any]) -> str` | 未连接抛 `McpError` |
| `MOUNT_PREFIX` | `""` | 模块常量：MCP 不提供挂载 |

### 7.3 Schema 工具

| 名字 | 签名 | 语义 |
|---|---|---|
| `build_args_schema` | `build_args_schema(tool_name: str, schema: dict[str, Any] \| None) -> Any` | JSON Schema → pydantic 模型；无参数返回 `None`；schema 太怪时也返回 `None`（不阻断工具发现） |
| `build_tool_description` | `build_tool_description(description: str, args_schema: Any) -> str` | 原文 + `Args:` 字段说明 |

> `McpRealm` 显式实现 `mounts() -> {}`（MCP 不提供 VFS 挂载），经 `AgentSpec` 装配可正常启动，
> `RealmManager.start()` 会照常取 `tools()` / `prompt_fragment()`。单个 server 连不上只影响
> 它自己，`error` 记在 `realm.status()` 的对应项里；`strict=True` 且全部失败才让 realm 启动失败。

---

## 8. `liorium.cli`

`from liorium.cli import main`（或直接 `liorium-cli` / `python -m liorium.cli`）。
这是**宿主**包：装配 `LioriumAgent`、渲染事件、提供 REPL 与子代理观测；宿主策略
（并发、展示、命令）不回流到 `liorium-agent`。

### 8.1 入口

| 名字 | 签名 | 语义 |
|---|---|---|
| `main` | `main(argv: Sequence[str] \| None = None) -> int` | 控制台入口；`main(["setup", …])` 直接转给 `liorium.cli.setup`；返回进程退出码（130 = Ctrl+C） |
| `run_cli` | `async run_cli(argv=None, *, registry=None, model_factory=None, input_fn=input, install_signal=True, interactive=None) -> int` | 可嵌入的异步入口（测试/别的宿主复用）；`interactive=None` 时看 `sys.stdin.isatty()`，否则用它决定 REPL / 单轮 |
| `build_parser` | `build_parser(*, config: Mapping[str, Any] \| None = None, profile: AgentProfile \| None = None) -> argparse.ArgumentParser` | 参数表；`config` 是 `config.json`（UI-only），`profile` 提供 `model` / `thinking` / `temperature` / `max_turns` 的默认值。优先级：命令行 > 环境变量 > profile / config > 内置默认 |
| `CliOptions` | `workspace`、`inbox`、`workspace_explicit`、`inbox_explicit`、`profile_path`、`system_prompt`、`temperature`、`max_turns`、`thinking`、`show_reasoning`、`json_mode`、`color`、`show_banner`、`enable_memory`、`enable_skills`、`enable_todo`、`enable_subagents`、`models_dev_cache`、`config_file`、`providers_file`、`env_report` | 一次会话的配置（结构性设置不在这里：它们只在 profile 里；`*_explicit` 表示该路径是否被命令行显式覆盖） |
| `CliSession` | `CliSession(registry, resolved, options, *, input_fn=input, ui=None, model_factory=None, profile=None)` | `async start/close`、`async run_turn(text) -> bool`、`async repl() -> int`、`async handle_command(line) -> bool`；`/setup` 会热切模型 / 重建记忆 realm / 改 profile |

### 8.2 子代理观测

| 名字 | 签名 | 语义 |
|---|---|---|
| `SubagentMonitor` | `SubagentMonitor(*, ui, history=500, live: Callable[[], bool] \| None = None)` | 后台消费 `SubagentRealm.subscribe()` 的队列；按名字保存最近 `history` 条事件 |
| `attach` / `close` | `async attach(realm)` / `async close()` | 订阅在 `create_task` **之前**完成（否则创建/启动事件会丢） |
| `snapshot` | `snapshot(name, limit=20) -> list[SubagentEvent]` | 最近事件（连续 delta 在渲染层合并） |
| `render_list` / `render_snapshot` | `render_list(ui, realm, monitor)` / `render_snapshot(ui, realm, name, monitor, *, limit=20) -> bool` | `/subagent`、`/subagent <name>` 的输出 |
| `resolve_name` | `resolve_name(realm, name) -> str` | 接受子代理名、`subagent-<name>` 或完整 `agent_id` |

`SubagentEvent` 字段：`at: float`、`type: str`、`agent_id: str`、`payload: dict`。
缓冲区每子代理最多 500 条、单条 `content`/`output` 截断到 4000 字符；完整输出以
`subagents://<name>/output.md` / `finalResult.md` 为准。父回合进行中只实时渲染关键事件
（创建 / 启动 / 工具 / 压缩 / 完成 / 失败）；`--json` 模式不混入人类可读行。

### 8.3 Provider / Env

| 模块 | 公开名字 |
|---|---|
| `liorium.cli.providers` | `Provider`（= `ModelProvider`）、`ProviderRegistry`、`ResolvedModel`、`ProviderConfigError`、`make_chat_model`、`load_registry`、`ensure_registry`、`registry_from_args_or_prompt`（遗留）、`prompt_for_registry`、`save_registry`、`normalize_format`、`infer_format_from_url`、`default_config_candidates`、`DEFAULT_FORMAT`、`SUPPORTED_FORMATS`、`THINKING_DIALECTS` |
| `liorium.cli.config` | `load_config` / `save_config` / `ensure_home` / `default_config`、`config_path` / `providers_path` / `home_dir` / `cache_dir`、`KEYS` / `DEFAULT_CONFIG` / `SECRET_KEYS`、`get_value` / `set_value` / `unset_value` / `coerce`、`mask_secret` / `describe_value`、`ConfigError`、`LIORIUM_HOME` / `LIORIUM_CONFIG_FILE` |
| `liorium.cli.setup` | `main`（`liorium-cli setup`）、`build_parser`、`Ctx` / `make_ctx`、`providers_add/edit/remove/default/test/set_key/list/show`、`memory_show/set/enable/init/path`、`profile_show/path/init/validate/edit/migrate`、`wizard` / `wizard_providers` / `wizard_memory`、`overview` / `print_overview`、`doctor` / `run_checks`、`ensure_layout` |
| `liorium.cli.profile` | `default_profile` / `resolve_profile_path` / `profile_candidates` / `ensure_profile`、`load` / `load_raw` / `save_raw`、`migrate_config_to_profile` / `migrate_to_profile` / `ui_only` / `has_assembly_settings`、`find_realm` / `ensure_realm` / `remove_realm` / `realm_config` / `set_realm_enabled`、`PROFILE_NAME` / `CORE_REALM` / `MEMORY_REALM` / `SKILLS_REALM` / `TODO_REALM` / `SUBAGENTS_REALM` |
| `liorium.cli.env` | `EnvReport`、`EnvFileError`、`load_env`、`parse_env_file`、`write_env_file`、`default_env_candidates`、`env_bool/env_int/env_float/env_str/env_path`、`as_dict`、`ENV_PREFIX` |
| `liorium.cli.ui` | `Ui`、`configure_streams`、`truncate`、`indent`、`short_json`、`clock`、`duration`、`char_count`、`local_time`、`memory_meta` |

`liorium.cli.providers` 是**宿主适配层**：配置搜索、环境变量、向导、保存路径。
真正的 schema / 格式 / 思考 / models.dev / 模型构建在 `liorium.provider`（见 §9）。
配置优先级：**命令行 > 进程环境变量 > `./.env` / `./.env.local` > `~/.liorium/config.json` > 默认**；
`LIORIUM_*` 前缀与 `--no-*` 开关一一对应（含 `LIORIUM_NO_SUBAGENTS`）。

`~/.liorium/providers.json` 存 provider 与密钥（0600），`~/.liorium/profile.json` 存 Agent
装配（模型 / realm / 工具集 / 提示词），`~/.liorium/config.json` 只剩 UI 偏好；三者都可缺省，
`LIORIUM_HOME` 可整体改根目录。**都不存在时不提问**：`run_cli` 生成默认 profile + 空骨架后进
「未配置」REPL（只支持 `/setup`、`/show`、`/doctor`、`/init`、`/path`、`/exit`），
非交互环境（`-p` / `--json` / 管道）则以退出码 2 提示先跑 `liorium-cli setup`。

思考开关：`--thinking off|low|medium|high`（默认 `medium`）、`--no-thinking`
（= off）、`--hide-reasoning`（只隐藏显示）。`LIORIUM_TEMPERATURE` 只在思考关闭时生效。

models.dev：`--models-dev off|cache|refresh`（默认 `cache`）、`--models-dev-cache`、
`--refresh-models`。`cache` 不联网；`refresh` 下载目录；识别结果只改内存，不回写配置。

---

## 9. `liorium.provider`

`from liorium.provider import ...`。LLM Provider 管理：配置 schema、四种 API 格式、
思考能力/参数、模型构建、`/models` 自动发现、models.dev 目录。本包不读产品配置
路径、不读 stdin；默认配置发现属于宿主。

### 9.1 配置与注册表

| 名字 | 签名 / 语义 |
|---|---|
| `ModelProvider` | Pydantic 模型；字段与 `providers.json` 同 schema（`key`、`models`、`model_context_lengths`、`max_request_bytes`、`thinking_type`、`model_api_formats`、`format_base_urls`、`model_*_caps`、`model_input_modalities`、`model_catalog_routes`、`catalog_provider_id`、`opencode_go`、`stream_usage` …）；`api_key` 只读属性；`context_window(model, fallback)` / `max_output_tokens(model, fallback)` |
| `ModelProviders` | `providers`、`main_model`、`subagent_models`；`find(name)` |
| `loads(path)` / `dumps(providers, path)` | 读/原子写配置（0600）；未知字段保留 |
| `ProviderRegistry` | `providers`（有序 dict）、`main_model`、`source`、`model_providers`；`load/from_dict/from_env`、`resolve(label, *, fallback_window=128_000, api_format=None)`、`labels/default_label/to_dict/save`、`make_chat_model`、`refresh_models`、`enrich` |
| `ResolvedModel` | `provider/model/api_format/base_url/context_window/max_output_tokens/format_source/format_reason/thinking/input_modalities`；`label`、`describe()` |
| `ProviderConfigError` | 配置缺失/歧义/格式不可用；同时是 `LioriumError` 与 `ValueError` |

### 9.2 格式与模型构建

| 名字 | 签名 / 语义 |
|---|---|
| `API_FORMATS` | `("openai_chat", "openai_responses", "anthropic_messages", "google_gemini")` |
| `resolve_route(provider, model) -> FormatDecision` | 手动 > provider 默认 > catalog > URL > 模型族 > openai_chat |
| `normalize_format_base_url(api_format, url)` | 归一化成 SDK 根地址；非法地址返回 `None` |
| `detect_api_format/detect_url_format/family_format/normalize_format` | 通用推断 |
| `build_chat_model(provider, model, *, intensity=None, temperature=0.3, timeout=180, max_retries=2, max_tokens=8192, purpose="chat")` | 同步构建；`purpose=aux/compact` 不思考；思考开启时省略 temperature |
| `build_chat_model_from_spec(providers, spec="", intensity=None, *, purpose="chat", auto_load=True)` | 异步入口；models 为空时尝试 `/models` |
| `close_chat_model(model)` | 只关闭模型私有客户端，不碰共享客户端 |
| `describe_provider_formats/describe_all_formats` | 宿主展示用（含思考形状） |
| `build_server_tool_specs / supported_server_tools` | provider 托管工具的格式映射 |

### 9.3 思考

| 名字 | 签名 / 语义 |
|---|---|
| `ThinkingCapability` / `ThinkingOption` | `options`、`reasoning`、`source`；`option_for(api_format, model=...)` |
| `resolve_thinking_capability(provider, model)` | 手动 > `/models` > models.dev > heuristic |
| `capability_from_models_entry/capability_from_catalog_model` | 解析 `reasoning_options` / DeepSeek `effort.supported_levels` / `reasoning:false` |
| `level_for_intensity / budget_for_intensity` | 档位就近映射 / 预算钳制 |
| `resolve_thinking_dialect(provider, model)` | OpenAI Chat 方言：显式 `thinking_type` 优先，`auto` 按名字推断，回落 `openai` |
| `normalize_intensity(value)` | `off/none/""` → `None`；`low/medium/high`；非法抛 `ValueError` |
| `get_format_thinking_params / get_thinking_params` | 四格式参数翻译 |
| `ReasoningChatOpenAI` | 保留 OpenAI Chat 的 `reasoning_content` 到 `additional_kwargs` |

### 9.4 `/models` 与 models.dev

| 名字 | 签名 / 语义 |
|---|---|
| `fetch_provider_model_entries(provider, *, timeout=10, user_agent=...)` | 解析 OpenAI `data[]` / 裸数组；保留 base_url 路径前缀 |
| `auto_load_model_for_provider(provider, force=False)` | 自动填充 context/output/caps/thinking，只填空缺；force 裁剪陈旧项 |
| `ensure_catalog(*, allow_network=True, force=False, cache_path=None)` | 内存 → 磁盘 → 网络；失败回退陈旧缓存或 `{}` |
| `refresh_catalog(*, cache_path=None)` | 强制下载并原子写缓存 |
| `catalog_status(*, cache_path=None)` | 状态（来源/数量/年龄/错误/URL） |
| `match_provider / route_model / enrich_provider / enrich_all` | host + 模型重合匹配、格式路由、补全限制（不覆盖用户值） |
| `default_cache_path()` | `~/.liorium/cache/models_dev/api.json` |

不变量：

- `host_matched=False` 时只采用目录格式，端点仍用用户 `base_url`；
- 显式指定格式却没有可用端点时抛错，不静默换主机；
- 目录刷新/下载失败不阻塞启动；
- 识别结果只改内存，不写回配置。

### 9.5 `ChatModelPool`（2026-11-14）

```python
ChatModelPool(registry, *, thinking="medium", temperature=0.3, api_format=None,
              timeout=180.0, max_retries=2, max_tokens=8192)
```

| 成员 | 签名 | 语义 |
|---|---|---|
| `chat` | property `-> ModelFactoryPort` | 主对话工厂（带思考强度）：`(label) -> 模型`，`aclose()` 转发给池 |
| `compact` | property `-> ModelFactoryPort` | aux / compact 工厂：强制 `intensity=None`（不思考） |
| `__call__` | `(label, *, purpose="chat") -> Any` | 懒建并缓存；缓存键 `(label, intensity, purpose)` |
| `thinking` / `temperature` | 属性 | 运行期可改；下一次 `chat` 建新模型（旧模型仍由 `aclose` 关） |
| `aclose` | `async () -> None` | 关掉池里所有模型；**幂等**；关完再用抛 `RuntimeError` |

为什么需要它：模型能不能关，只有造它的层知道（`close_chat_model` 只关私有客户端，langchain
默认客户端在模块级缓存里，关掉会让同 base_url 的模型永久不可用）。`LioriumAgent.close()` 只认
`model_factory` / `compact_model_factory` 上的 `aclose()`，所以"谁造谁关"就落在池上。

---

## 10. `liorium.realm-base`

realm 的契约与写作 API（2026-11-07 从 `liorium-agent` 搬出）。模块路径 `liorium.realm_base`；
只依赖 `liorium-core` + `liorium-vfs`，**模块级不 import `langchain*` / `langgraph*`**。
`liorium-agent` 依赖它并 re-export：§4.6 的签名对 `from liorium.agent import ...` 同样成立，
且是**同一批对象**。

### 10.1 公开面

| 名字 | 说明 |
|---|---|
| `Realm` / `BaseRealm` / `RealmContext` / `JsonStateStore` / `RealmTaskScope` / `RealmRecord` / `RealmMessage` / `utc_stamp` | 与 §4.6 完全同一批对象（`is` 相同） |
| `TurnInfo` | `TurnInfo(index: int, id: str, origin: str = "user")`；回合身份，`index` 与 `turn_id` 的序号是同一个计数器 |
| `ContextSink` | 结构协议：`queue(items: Sequence[ContextItem]) -> None`；`RealmContext.context` 的类型，`ContextChannel` 天然满足 |
| `realm_tool` | 见 §10.3 |
| `build_realm_tools(realm)` / `marked_methods(cls)` | 自定义 `tools()` 时复用收集逻辑 |
| `Caller` / `current_caller()` / `peek_caller()` / `bind_caller()` / `set_caller()` / `reset_caller()` | 见 §10.4：tree 级 realm 感知调用者 |
| `TreeRealmContext` | tree 级实例的 ctx 代理（禁止 per-Agent 端口），见 §4.6 |

### 10.2 `BaseRealm` 的写作 API

```python
class BaseRealm:
    def __init__(self, spec: Any = None) -> None: ...   # 存 spec / config；ctx=None；带 logger

    ctx: RealmContext | None      # start() 挂上，stop() 清空
    state: JsonStateStore         # property；未 start() 抛 RealmError
    async def save(self, **values: Any) -> None    # update_many + 一定 flush
    async def on_start(self) -> None               # 默认 start() 里调用
    async def on_stop(self) -> None                # 默认 stop() 里调用
    def tools(self) -> list[Any]                   # 默认收集 @realm_tool
    async def on_message(self, message: RealmMessage) -> Any   # 宿主消息；默认抛 RealmError
```

| 行为 | 语义 |
|---|---|
| `__init__(spec)` | `self.spec` / `self.config = dict(spec.config)`（`self.params` 是同一份的别名）；类本身可直接当 `(spec) -> Realm` 工厂 |
| `start(ctx)` / `stop(ctx)` | 默认：`self.ctx = ctx` → `await self.on_start()`；`on_stop()` 之后清空 `ctx` |
| `tools()` | 按类定义顺序收集 `@realm_tool` 方法；**没有标记方法时返回 `[]`，且不 import langchain** |
| `save(**values)` | 有值先 `update_many`，然后**一定** `flush()`（补上"忘了 flush"的坑） |
| `state` | 未 `start()` 抛 `RealmError`，不返回 `None` |

### 10.3 `@realm_tool`

```python
realm_tool(fn=None, *, name=None, description=None, **tool_kwargs)
```

- 轻量标记：装饰时不 import langchain、不构建对象；
- `name` 默认取方法名，`description` 默认取 docstring；
- 其余关键字原样转给 `langchain_core.tools.tool`（`return_direct=True` 之类）；
- 子类覆盖父类同名方法 ⇒ 只留子类那份；自己重写 `tools()` ⇒ 糖完全不生效（老写法零改动）；
- 构建工具需要 `langchain-core`（`liorium-realm-base[tools]`）；缺包时抛 `RealmError` 并带安装提示，不静默返回空。

不变量：

- `import liorium.realm_base` 不加载任何 `langchain*` / `langgraph*`（守卫 `test_realm_base_stays_light`）；
- `liorium.realm_base` 不许 import `liorium.agent`（否则 agent → 它 → agent 成环，守卫 `test_liorium_dependency_direction`）；
- `liorium.agent` re-export 的名字与 `liorium.realm_base` 是同一对象（`is` 相同）。

### 10.4 `current_caller()`（tree 级工具感知调用者）

```python
Caller(agent_id: str, vfs: VirtualFileSystem, inbox_dir: Path | None = None,
       workspace_root: Path | None = None, artifacts: Any = None,
       turn: Callable[[], TurnInfo | None] | None = None)
current_caller() -> Caller      # 没有绑定 ⇒ RealmError
peek_caller() -> Caller | None
bind_caller(caller)             # 上下文管理器
set_caller / reset_caller       # 低层 token 配对（回合级绑定用）
```

tree 级实例整棵树只有一份，`ctx` 绑的是根 Agent；它的工具会被不同 Agent 的回合调用。
框架在 `TurnWorker`（整回合）与 `RealmManager.send()`（宿主消息）绑定调用者，
ContextVar 随 asyncio 子任务继承。所以：

```python
from liorium.realm_base import current_caller

vfs = current_caller().vfs       # 正在执行这个工具的那个 Agent 的树
inbox = current_caller().inbox_dir
```

不在任何回合 / 消息里调用 tree 工具 ⇒ `RealmError`，**不会**静默回落到根 Agent。

## 11. `liorium.todo_realm`

状态化待办能力包（extra `[todo]`）。模块 `liorium.todo_realm`；只依赖
`liorium-core` + `liorium-vfs` + `liorium-realm-base`（**不** import `liorium.agent`）。

### 11.1 公开面

| 名字 | 说明 |
|---|---|
| `TodoRealm` | `BaseRealm` 子类：`id="todo"`、`instance_scope="agent"`、`state_scope="agent"`、`context_every=50`、`context_first=True` |
| `MOUNT_PREFIX` / `DOC_NAME` / `DOC_TITLE` | `/todo`、`todo.md`、`# 待办` |
| `Todo` | dataclass：`id` / `text` / `state` / `created_at` / `updated_at`；`to_dict()` / `from_dict()`（严格：未知状态抛 `ValueError`） |
| `TodoState` / `STATES` / `ACTIVE_STATES` | `Literal["pending","processing","blocked","finished"]`；`ACTIVE_STATES = ("pending","processing")` |
| `parse_state(value)` | 大小写不敏感归一；非法值抛 `ValueError`（带允许值） |
| `render_document` / `parse_document` / `ParsedItem` | `todo://todo.md` 的规范渲染 / 严格解析（格式错误抛 `ValueError`，调用方保证不落盘） |
| `render_list` / `render_context` / `CONTEXT_REMINDER` | 宿主消息列表 / 注入正文 / 固定的行为提醒句 |

### 11.2 VFS 文档

没有专用工具：`todo://todo.md` 是可写 VFS 节点（`readonly=False`，不参与 `search` / `find`）。

```text
# 待办

- [processing] t2 回邮件
- [pending] t1 写周报
```

| 操作 | 语义 |
|---|---|
| `read todo://todo.md` | 规范正文（按 processing → pending → blocked → finished 排序） |
| `write todo://todo.md` | 整份替换；`#` 标题与空行忽略，其它非法行 / 未知 id / 重复 id ⇒ 抛错，状态不动 |
| `edit todo://todo.md` | 行内替换；删行 = 删待办；不存在的 id 视为错误 |
| 不带 id 的条目 | 自动分配下一个 `tN`；删除后的 id **不复用** |
| 成功 ACK | `counts_line()`：`未完成 N 条（pending … / processing … / blocked …），已完成 M 条` |

### 11.3 状态与节奏

- 状态文件：`<inbox>/realm_state/todo.json`（`state_scope="agent"`，`reset_dialog()` 不清空）；
- 键：`items`（`Todo.to_dict()` 列表）、`next_id`（下一个 id，删除后**不复用**）、
  `__context_due__`（框架保留，realm 不读写）；
- 每次 VFS 写入 `save()` 立即落盘；
- `context_items()`：只读内存；仅当存在 `pending` / `processing` 时返回一条
  `ContextItem(source="realm:todo", meta={"open": n, "ids": [...]})`，正文按
  「processing → pending → blocked」排序并附「按状态更新」提醒；否则返回 `None`（不消费周期）；
- 节奏可用 `RealmSpec(id="todo", config={"context_every": 10, "context_first": False})` 覆盖。

### 11.4 宿主便利方法

`todos(*, include_finished=False) -> list[Todo]`、`counts() -> dict[str, int]`、
`summary_line() -> str`（CLI 的 `/todo` 与 `/status` 用）。

---

## 12. `liorium.profile`（2026-11-14，第 13 个包）

`from liorium.profile import AgentProfile, ProfileBuild, build_profile`。把一份 `profile.json`
编译成运行时的三件套：`AgentSpec` + realm 工厂表 + `ChatModelPool`。本包依赖 `agent` +
`provider`，不依赖 `cli`。

### 12.1 `AgentProfile`

```python
AgentProfile(
    version: Literal[1],
    id: str | None = None,
    provider_file: str | None = None,
    model: str | None = None,
    thinking: str = "medium",
    temperature: float = 0.3,
    workspace: str | None = None,
    inbox: str = ".liorium-cli/agent",
    prompt: list[str] = [],
    boot: BootConfig = BootConfig(message=None),
    limits: LimitsConfig = LimitsConfig(),
    media: MediaConfig = MediaConfig(),
    toolsets: dict[str, list[str]] = {},
    realms: list[RealmEntry] = [],
)
```

| 成员 | 签名 | 语义 |
|---|---|---|
| `load` | classmethod `load(path, *, env=None) -> AgentProfile` | 读文件 + 全量校验（含导入 realm） |
| `from_dict` | classmethod `from_dict(raw, *, base_dir=None, env=None, default_id=None, source="<dict>")` | 已解析的 JSON；`default_id` 缺失且没写 `id` ⇒ 报错 |
| `media` | `dict` | 图片 / 视频 / 音频门控：`image`/`video`/`audio` 各自 `enabled` / `file_api` / `native`，图片另有 `detail`；旧 `images` 字段加载期报错。没有 Files API 时的请求体上限在 provider 的 `max_request_bytes`（默认 64MB） |
| `build` | `build(*, registry=None, model=None) -> ProfileBuild` | 编译；`model` > `profile.model` > `registry.default_label()` |
| `build_agent` | `build_agent(**ports) -> LioriumAgent` | `build().create_agent()` 的快捷方式 |
| `base_dir` | `-> Path` | 相对路径的基准（profile 文件所在目录） |
| `realm_factories` | `-> dict[str, Any]` | realm id → 类（内置 `subagents` 不在里面） |

不变量：

- `version` 必填且必须是 `1`；顶层 / realm / `Config` 一律 `extra="forbid"`；
- 所有**字符串值**先展开 `${VAR}`（未定义 ⇒ 报错）与 `~`，`$$` 转义成字面 `$`；键名不动；
- `realms[].source`：`pkg.mod:Class` 或 `./file.py:Class`（属性可点号链）；只有内置 `subagents`
  可以省略 `source`；文件型 realm 按 `(路径, mtime_ns, size)` 缓存，改了重新执行，**不加 `sys.path`**；
- 声明的 realm 类可以带 `Config`（pydantic 模型）：`load()` 用它校验并补默认值，`config` 落进
  `RealmSpec.config`；没声明就原样透传；
- `requires` 必须都指向本 profile 内存在的 realm；
- `load()` **会执行本地代码**（eager import）：profile 是受信任配置；只查结构用
  `setup profile validate --schema-only`。

### 12.2 `ProfileBuild`

```python
ProfileBuild(profile, spec, realm_factories, registry, pool)
```

| 成员 | 签名 | 语义 |
|---|---|---|
| `create_agent` | `create_agent(**ports) -> LioriumAgent` | 未 `start()` 的 Agent；`spec/model_factory/compact_model_factory/realm_factories` 由 build 决定，传了 `TypeError` |
| `close` | `async () -> None` | 只关模型池（幂等）；推荐顺序 `agent.close()` → `build.close()` |
| `build_profile` | `build_profile(profile, *, registry=None, model=None) -> ProfileBuild` | 模块级函数（`AgentProfile.build` 的实体） |

CLI 侧的 profile 接口见 §8.3：`--profile`、`setup profile show|path|init|validate|edit|migrate`、
以及"`config.json` 只剩 UI"的迁移规则。


## 13. `liorium.frontend`（2026-11-18，第 14 个包）

前端是**挂在一条会话上的附件**：不拥有 Agent、不改 spec；多个前端可同时加载，也可以和
宿主自己的 `agent.stream()` 并存。实现细节见 [`design/frontend.md`](design/frontend.md)。

### 13.1 协议

```python
class Frontend(Protocol):
    id: str
    Config: type[pydantic.BaseModel] | None   # 可选
    async def start(self, handle: ConversationHandle) -> None: ...
    async def stop(self) -> None: ...         # 必须幂等、可被取消
```

`FrontendBase`（`liorium.frontend.base`）是可选的骨架：`spawn(coro)` 托管后台任务，
异常写进 `state="failed"` / `error`，池的 `status()` 直接读这两个字段。子类可覆盖
`describe() -> Mapping` 提供自己的只读详情；`start` / `stop` 会把存活实例登记到
`liorium.frontend.catalog`，Monitor 通过 `list_frontends(conversation)` /
`get_frontend(conversation, id)` 读取（config 中的 token/password 等字段自动遮罩）。

`FrontendBase.add_index_link(title, url, *, description="", order=0)` 把页面登记到 Gateway
主索引；`url` 支持 `http(s)://` 或 `/` 开头的站内路径，停止 / 启动失败时自动移除。

### 13.2 主索引链接

`liorium.frontend` 同时导出进程内链接登记表，供 Gateway 根页面只读：

```python
IndexLink(conversation, frontend_id, title, url, description="", order=0)
register_index_link(*, conversation, frontend_id, title, url, description="", order=0)
unregister_index_links(conversation, frontend_id)
list_index_links() -> list[IndexLink]
```

`FrontendBase` 的生命周期自动清理本前端链接；内置页面（Avatar / Monitor / Nimble 窗口）
登记的是**带各自 token 的地址**，主索引登录后点击即可访问。

### 13.3 `ConversationHandle`

| 成员 | 签名 | 语义 |
|---|---|---|
| `conversation` | `str` | 池注入的会话键（不透明） |
| `events` | `events(*, ids=None) -> AsyncIterator[Event]` | `agent.stream()` 直通：零转换、不回放、可多订阅 |
| `outbound` | `outbound(*, sources=None, kinds=("reply","error","notice"), realms=None, streaming=False, max_chars=0, steps=False) -> AsyncIterator[Outbound]` | 带来源的信封 + 订阅期过滤；`realms=` 非空时自动允许 `kind="realm"` |
| `deliver` | `async deliver(inbound, *, origin=None) -> str` | 附件写磁盘 `<inbox>/uploads/<id>/...`；图片以 `agent://uploads/<id>/...` 传 `push(images=...)`，启动时投影到 VFS `/uploads`；**不等回合结束** |
| `send_to_realm` | `async send_to_realm(realm_id, name, data=None) -> Any` | 宿主 → realm 直达（不进历史/事件流） |
| `interrupt` | `async interrupt(*, reason="user") -> bool` | 转发 `agent.interrupt()` |
| `reset_dialog` | `async reset_dialog() -> None` | 清空对话（保留 system prompt）；转发 `agent.reset_dialog()` |
| `compact` | `async compact() -> bool` | 手动压缩一次历史；转发 `agent.compact_now()`，返回是否写回摘要 |
| `usage` | `async usage() -> UsageSnapshot` | 当前上下文 + 持久累计；转发 `agent.usage()` |
| `reset_usage` | `async reset_usage() -> None` | 清空持久累计；转发 `agent.reset_usage()` |
| `read_text` | `async read_text(path) -> str` | 读 Agent VFS 文本节点（`todo://todo.md` / `subagents://...`） |
| `list_vfs` | `async list_vfs(path="/") -> tuple[str, ...]` | 列 VFS 目录直接子节点名（穿透挂载点） |
| `tool_names` | `tool_names() -> tuple[str, ...]` | 当前工具名（装配顺序） |
| `model` | `model -> str` | `agent.spec.model` |
| `workspace` | `workspace -> Path` | Agent 工作区根（裸路径相对它解析；前端做 outbox 等文件约定用） |
| `status` | `status() -> AgentStatus` | 转发 `agent.status()` |

### 13.4 `Inbound` / `Outbound` / `Attachment`

```python
Inbound(conversation, message_id, sender, text="", data={}, attachments=(), meta={})
Outbound(conversation, id, source: "turn"|"realm", kind, text="", data={},
         realm=None, name=None, attachments=())
Attachment(kind: "image"|"file"|"audio"|"video", name=None, mime=None,
           data=None, path=None, meta={})
```

`kind`：`reply`（整回合文本，`max_chars` 可分片）/ `delta`（`streaming=True`）/
`progress`（`steps=True` 的工具/压缩进度）/ `notice`（打断）/ `error` / `realm`。
`source="realm"` 的帧**原样透传**（`realm`/`name`/`data` 不改），`id` 形如
`realm:<realm_id>:<seq>`；终态帧每回合最多一条产物。

### 13.5 配置条目与工厂

```python
FrontendEntry(id, source, config={})          # profile.frontends[]
FrontendBinding(id, factory, config).make(conversation) -> 实例
resolve_entries(entries, *, source, resolve_source, validate_config)
```

`source` 可以是类或工厂 `factory(spec: FrontendSpec)`；`Config`/`id`/`requires` 可选，
加载期校验；工厂**只在启动期调用**，并且每个会话必须返回新实例。

`AgentProfile.load(..., vars={...})` 注入的变量覆盖环境（`${inbox}` 等）；池自动注入
`conversation`，用户 `vars` 不许覆盖它；同一份 profile 的多条路由必须解析出不同
`inbox_dir`（加载期校验）。

### 13.6 `ProfileBuild.frontends`

`build.frontends: tuple[FrontendBinding, ...]` 按 profile 声明序给出；森林装配由
`liorium.pool` 在启动期按会话实例化。

## 14. `liorium.pool`（2026-11-18，第 15 个包）与两个 CLI

### 14.1 `pool.json`

```jsonc
{ "version": 1,
  "routes": [ { "conversation": "wxid_a", "profile": "personas/a.json",
                "vars": { "inbox": "agents/a" } } ],
  "limits": { "max_sessions": 8, "start_timeout": 30 },
  "index": { "password": "change-me" } }
```

`index.password` 是 Gateway 主索引密码；空字符串表示关闭索引。`reload()` 会同时更新
密码，已登录会话随密码变化失效。
`PoolFile` / `PoolRoute` / `PoolLimits` / `PoolIndex` 是 pydantic（`frozen`、`extra="forbid"`）。
加载期：profile 加载（含 `frontends` 导入与 `Config` 校验）、变量展开、`conversation`
唯一、`inbox_dir` 两两不同、路由数 ≤ `max_sessions`。

### 14.2 `AgentPool`

| 成员 | 签名 | 语义 |
|---|---|---|
| `load` | `AgentPool.load(path, *, env=None) -> AgentPool` | 只加载校验（不启动、不连网、不调工厂） |
| `start` | `async start() -> StartReport` | 逐 route 启动；失败隔离 |
| `stop` | `async stop() -> None` | 反序：前端 → Agent → 模型池 |
| `add` | `async add(route: PoolRoute) -> None` | 运行期新增（同一条启动路径） |
| `remove` | `async remove(conversation) -> None` | 停止并移除 |
| `reload` | `async reload() -> ReloadReport` | 重读文件：新增/删除/变更差量 |
| `status` | `status() -> PoolStatus` | 每会话 `ConversationStatus(agent_id, running, frontends, realms, error)` |
| `conversations` | `conversations() -> tuple[str, ...]` | 配置里声明的会话 |
| `routes` / `limits` | 属性 | 当前配置 |
| `index` / `index_password` | 属性 | 主索引配置与密码；`reload()` 后同步 |

`StartReport(started, failed)`；`ReloadReport(applied, failed)`；失败项是
`(conversation, "类名: 消息")`。`reload()` 的前端对账：条目增/删/改才停/起对应前端，
配置没变的不重启；Agent 走 `apply(new_spec, force=True)`，`model_factory` 先切到新池、
失败回滚。

### 14.3 命令行

| 命令 | 说明 |
|---|---|
| `liorium-gateway [--pool PATH] [--log-level LEVEL] [--check]` | 起停一片森林；`--check` 只校验。退出码 `0` 正常 / `1` 配置失败 / `2` 部分 route 启动失败 |
| `GET /` | Gateway 主索引：密码来自 `pool.json` 的 `index.password`；空密码返回 404 |
| `POST /index/login` | 表单密码登录，设置 HttpOnly 会话 Cookie；`POST /index/logout` 退出 |
| `liorium-wechat login\|recognize\|status\|logout --account ...` | 微信 iLink Bot 凭证（`~/.liorium/wechat/<account>.json` + `<account>/cursor.json`）；`recognize` 打印第一条入站消息的 wxid 且不推进游标 |

微信前端配置：`WechatConfig{account, base_url, peer, max_chars, typing, outbox, replay_backlog,
request_timeout, token_check_interval}`；行为见 [`design/pool.md`](design/pool.md) §8。
`outbox` 是工作区里的相对目录（默认 `outbox`）：回合结束后其中的文件会被上传发送并删除；
置空串关闭。斜杠命令 `/help` `/status` `/clear` `/compact` `/stop` 由前端本地处理。

## 15. `liorium-frontend.http`（2026-11-24，gateway 动态挂载）

`from liorium.frontend.http import ...`。顶层不 import fastapi（`mount_router` 内惰性导入），
所以 `liorium-frontend-base` 的依赖不变。

| 名字 | 签名 | 语义与不变量 |
|---|---|---|
| `ASGIApp` | `Callable[[dict, Callable, Callable], Awaitable[None]]` | 标准 ASGI 可调用；`Mount`/子应用都满足 |
| `HttpMount` | `prefix` / `owner` / `app` / `retired` / `inflight` / `enter()` / `exit()` | 一次挂载；`enter()` 在 retired 后返回 `False`（调用方按 404 处理） |
| `HttpMountRegistry` | `mount_app(prefix, app, *, owner) -> HttpMount`（async） | 启动子应用 lifespan 后才进表；同名前缀冲突抛 `ValueError`（消息带占用者 owner） |
| | `mount_router(prefix, router, *, owner) -> HttpMount`（async） | 把 `APIRouter` 包成独立 `FastAPI` 子应用再挂载 |
| | `unmount(mount)` / `unmount_owner(owner)` / `close_all()`（async） | retired → 等在途归零（`drain_timeout`，默认 5s）→ 退出 lifespan（只一次）→ 删表项 |
| | `snapshot() -> Mapping[str, HttpMount]` | `MappingProxyType` 只读快照；请求热路径无锁 |
| | `lookup(path) -> HttpMount \| None` | 最长前缀 + 段边界；跳过 retired |
| `DynamicDispatcher` | `DynamicDispatcher(registry)`，`await dispatcher(scope, receive, send)` | 改写 `path`/`root_path` 后转发；未命中 `404 {"detail":"not found"}` |
| `get_registry` / `bind_loop` / `reset_registry` | `get_registry() -> HttpMountRegistry`；`bind_loop(loop)`；`reset_registry()`（测试） | 进程单例；跨线程挂载依赖 `bind_loop` 登记 uvicorn 的 loop，未登记抛 `RuntimeError` |

前缀规则：`/` 开头、非空、无尾斜杠、无 `..` 段。gateway 的固定路由
`/`（主索引）/ `/healthz` / `/gateway/status` / `/gateway/mounts` 与 `/f` 分发器见
`liorium-gateway/http_host.py`。

## 16. `liorium.processor`（2026-11-24，第 18 个包）

从 FaustBot 迁入（MIT，见仓库 `NOTICE`）。**不依赖任何 `liorium.*`，也没有内置 Processor。**

### 16.1 定义与注册

| 名字 | 签名 | 语义 |
|---|---|---|
| `Processor` | 类属性 `NAME` / `DATA_DIR` / `SETUP_VERSION` / `SETUP_TIMEOUT=1800` / `START_TIMEOUT=300` / `STOP_TIMEOUT=15` / `INVOKE_TIMEOUT=None` / `LOG_BUFFER=500` / `STREAM_QUEUE_SIZE=8` / `STREAM_CANCEL_TIMEOUT=5.0` | 一类计算的类定义；`start`/`invoke` 必须实现 |
| | `setup(ctx)` / `start(ctx)` / `invoke(ctx, data)` / `invoke_stream(ctx, data, cancel)` / `stop(ctx)` / `setup_fingerprint(config)` | `setup` 一次性（下载/量化），指纹变化会重跑；`invoke` 在 worker 内串行执行；`invoke_stream` 是同步生成器，必须在帧/块边界检查 `cancel: threading.Event` |
| `ProcessorContext` | `name` / `data_dir` / `config`；`log(msg, level="INFO")` / `read_marker()` / `write_marker(fp)` | 子进程内上下文；`data_dir` 是该 setup 指纹专属目录；日志变成 `LogMsg` 帧回流父进程 |
| `register_processor` | `register_processor(cls, name=None, *, owner="builtin", loader=None, source_file=None) -> str` | 名字重复/类不合法立即抛 `ProcessorError`；`owner` 用于 `unregister_owner` |
| `processor` | `@processor("VAD")` | 装饰器形式 |
| `get_processor` / `list_processors` / `registered_names` / `unregister` / `unregister_owner` | — | 注册表查询与摘除（父/子进程共用） |
| `resolve_data_dir` / `resolve_setup_dir` / `safe_setup_name` / `read_setup_marker` / `write_setup_marker` / `SETUP_MARKER_NAME` / `SETUPS_DIRNAME` | `resolve_data_dir(name, override)`；`resolve_setup_dir(name, override, fingerprint)`；marker 文件 `setup.json` | 根目录默认 `<data_root>/processors/<NAME>`；setup 实际目录是 `<root>/setups/<safe fingerprint>/`，同指纹并发启动串行并在锁内重验 marker |

### 16.2 调用

| 名字 | 签名 | 语义 |
|---|---|---|
| `invoke_processor` | `await invoke_processor(name, data, *, requirer, config=None, timeout=None, wait_timeout=None)` | 借 lease → 等就绪 → `invoke` → 归还；配置冲突抛 `ProcessorConfigMismatchError` |
| `processor_status` | `processor_status(name) -> dict` | 未注册抛 `ProcessorNotFoundError` |
| `get_processor_manager` | `get_processor_manager() -> ProcessorManager` | 进程单例；`bind_loop(loop)` 决定 worker 所在 loop（未登记时退回首次调用者的 loop） |
| `ProcessorManager` | `handle(name, instance_id="shared")` / `require(name, requirer, *, config=None, instance_id="shared")` / `startRequire(...)` / `endRequire(...)` / `status()` / `await prune(timeout=37.0, whitelist=None)` / `await prune_loop()` / `await stop(name, instance_id=None)` / `await shutdown()` | 按 `(name, instance_id)` 管理独立 worker；不传实例沿用 shared；`status()` 返回每个实例一行 |
| `ProcessorLease` | `await acquire()` / `release()` / `await wait_until_ready(timeout=None)` / `await invoke(data, timeout=None)` / `invoke_stream(data, *, cancel_timeout=None)` / `await get_log(...)`；支持 `async with` | `invoke_stream` 返回异步迭代器，item 保序；提前关闭会发取消，超时才强制 kill 该实例。重复 acquire/release 抛 `ProcessorLeaseError` |
| `ProcessorHandle` | `await wait_until_ready()` / `await invoke()` / `status()` / `await get_log()` | 状态机：`starting` → `ACTIVE` → `stopping`；状态含 `instance_id`、流计数与 `setup_dir`；崩溃后下一次 `invoke` 抛 `ProcessorCrashedError` |
| `PruneReport` | `timeout` / `items` / `as_dict()` | 一次回收的结果 |

### 16.3 配置与错误

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `LIORIUM_HOME` | `~/.liorium` | 数据根的上层 |
| `LIORIUM_PROCESSOR_DATA` | `$LIORIUM_HOME/data` | ProcessorData 根 |
| `LIORIUM_PROCESSOR_PRUNE_INTERVAL` | `300` | 闲置扫描间隔（秒；`0` 关闭） |
| `LIORIUM_PROCESSOR_IDLE_TIMEOUT` | `600` | 无引用多久后回收 |
| `LIORIUM_PROCESSOR_WORKER_CWD` | `Path.cwd()` | worker 子进程的工作目录 |

错误层级：`ProcessorError` → `NotFound` / `StartError(last_error, logs)` / `NotReady` /
`TimeoutError(phase)` / `CrashedError(exit_code)` / `ConfigMismatch` /
`InvokeError(error_type, traceback_text)` / `LeaseError` / `FrameError`。

## 17. `liorium.speech`（2026-11-24，第 19 个包）

只依赖 `liorium.core` 与 `liorium.processor`；**不** import agent / realm_base / frontend。

| 名字 | 签名 | 语义 |
|---|---|---|
| `AudioResult` | `tuple[bytes, str]` | `(音频字节, MIME)` |
| `Transcript` | `Transcript(text, language=None, raw=None, *, segments=None)` | ASR 结果；无语音时 `text=""`。`segments=None` 表示 Provider 无时间能力，`()` 表示有能力但本次无片段 |
| `TranscriptSegment` | `TranscriptSegment(start_ms, end_ms, text)` | 不可变句段时间；校验 `0 <= start_ms <= end_ms` 且 `text: str`，时间相对本次输入音频 |
| `load_config` / `save_config` / `config_path` | `load_config(path=None) -> SpeechConfig`；`save_config(cfg, path=None)`；`config_path() -> Path` | 默认 `$LIORIUM_HOME/speech.json`（`LIORIUM_SPEECH_CONFIG` 覆盖）；保存是原子写 + 0600 |
| `synthesize` | `await synthesize(text, lang=None, *, config=None) -> AudioResult` | 按 `config.tts.provider` 分派；`lang` 缺省回落 `tts.gpt_sovits.prompt_language` |
| `transcribe` | `await transcribe(audio, *, filename, mime, config=None, provider=None) -> Transcript` | 空音频抛 `SpeechConfigError`；本地引擎走 `ASR` Processor；显式 `provider` 覆盖配置且不改写配置。无可靠时间的 Provider 返回 `segments=None` |
| `get_tts` | `get_tts(name, config=None) -> TTSProvider` | `TTSProvider` 只需 `name` + `await synthesize(text, lang)` |
| `register_asr_processor` | `register_asr_processor()` | 幂等注册 `ASRProcessor`（`NAME="ASR"`） |

provider 名：TTS `gpt-sovits|edge|openai|mimo|deepseek|faustbot_cloud`；ASR
`funasr|whisper|openai|mimo|deepseek|faustbot_cloud`。配置字段与默认值见 `config.py`（各小节
`extra="forbid"`）；`masked_view()` 给 CLI 用，密钥打码。

错误：`SpeechError` → `SpeechConfigError`（配置缺失/非法）/ `SpeechNetworkError`（连不上或
非 2xx）/ `SpeechRateLimitError`（429 重试耗尽）/ `SpeechUnavailableError`（可选依赖未装、
服务未跑）。

CLI `liorium-speech`：`config show|set`、`doctor [--json]`、`gpt-sovits
status|install|upgrade|verify|remove`、`tts start|stop|status`；退出码 0/1/2/3。

## 18. `liorium.avatar_interact`（2026-11-24，第 20 个包）

Live2D 语音交互：表演 realm、VAD Processor、live 页面前端与独立进程入口。契约细节见
[`design/avatar-live-speech.md`](design/avatar-live-speech.md) §5–§8。

### 18.1 `AvatarRealm`

| 成员 | 值 / 签名 | 说明 |
|---|---|---|
| `id` | `"avatar"` | realm id 与 WS `avatar.*` 消息前缀一致 |
| `state_scope` / `instance_scope` | `"agent"` / `"agent"` | 每个 Agent 一份 |
| `mounts()` | `{"/avatar": VfsMount(readonly=True), "/docs/avatar": VfsMount(readonly=True)}` | `/avatar` 两个只读节点：`capabilities.json` / `interactions.json`（不参与搜索）；`README.md` 在 `/docs/avatar` |
| `DOCS_PREFIX` / `DOC_URI` | `"/docs/avatar"` / `"agent://docs/avatar/README.md"` | 使用说明的挂载点与 URI |
| `on_message(message)` | `async on_message(RealmMessage) -> str` | 认 `avatar.report_capabilities` / `avatar.interaction` / `avatar.get_state`；未知动作抛 `RealmError` |
| 工具 | `listAvatarCapabilities()` / `setAvatarEmotion(emotion, intensity=0.6)` / `setAvatarExpression(name, hold_seconds=3.0)` / `playAvatarMotion(name, hold_seconds=None)` / `setAvatarParameters(facs, hold_seconds=3.0)` / `clearAvatarPerformance(scope="all")` | 返回 `{"status":"ok","command","applied","clamped","hold_ms"}` 或 `{"status":"error","error",...}`；名字与 FaustBot 一致 |

不变量：能力缓存 120s 过期（缺失/过期时 `ctx.emit("avatar.request_capabilities")`，5s 节流）；
hold 夹到 `[0, 30]` 秒；FACS 值夹到 `[-1, 1]`；交互 ring buffer 50 条、TTL 120s；
light（`tap`/`hover`）只 `ctx.inject`，heavy（`multi_tap`/`long_press`/`stroke`）先
`ctx.interrupt("avatar_interaction")`（有回合时）再 `ctx.push(bucket="major")`。

### 18.2 `VadProcessor`

`NAME="VAD"`；`invoke({"audio": bytes})` → `{"probability": float, "is_speech": bool}`；
帧长 512 samples @16k（小端 float32）；threshold 默认 0.5，`config["threshold"]` 可覆盖；
模型缓存位于 Manager 传入的 `<ProcessorData>/VAD/setups/<fingerprint>/`（`ctx.data_dir`）；
`DATA_DIR` / `LIORIUM_PROCESSOR_DATA` 可重定位 ProcessorData 根。运行参数不参与 setup 指纹。
`register_vad_processor() -> str` 幂等注册；缺 torch/torchaudio 时 `setup`/`start` 报
`pip install 'liorium[vad]'`。VAD 不可用时 WS 连接保持，逐帧回
`{"probability":0,"is_speech":false,"error":...}`，每 30s 退避重试（与 Faust 一致）。

### 18.3 `AvatarFrontend`

`AvatarConfig`（`extra="forbid"`）：`http_prefix="/avatar/${conversation}"`、`public_url`、
`token`、`models_dir="~/.liorium/models/live2d"`、`default_model`、`cubism_core_path`、
`tts_provider`、`asr_provider`、`vad=VadConfig{enabled=True,threshold=0.5}`、
`max_message_bytes=65536`、`allowed_origins=[]`、`background=""`、`ptt_mode=False`、
`tts_refer_wav` / `tts_prompt_text` / `tts_prompt_language`（空串不覆盖 `speech.json`）、
`attachments_max_files=10`、`attachments_max_bytes=25MiB`、`attachments_ttl_seconds=600`。

生命周期：`on_start` 生成/读取 token → `register_vad_processor()` →
`get_registry().mount_router(prefix, build_router(self), owner="avatar:<conversation>")` →
`spawn` 事件泵、realm 泵与附件清理（每 60s）；`on_stop` 通知客户端（notice + close 1001）
→ 取消未决 ack → 清空附件暂存 → `unmount_owner`。
`page_url(origin=None)` 给页面地址（`public_url` > `LIORIUM_GATEWAY_PORT` > 相对地址）；
`cubism_core_url(root_path)` 在配置了本地 Core 时返回 `<root_path>/api/cubism-core`。

| 路由 | 认证 | 说明 |
|---|---|---|
| `GET /` | token | 成功时写 cookie `liorium_avatar_token`（`SameSite=Lax`）；缺构建产物返回构建指引 |
| `GET /assets/*` / `GET /models/*` | cookie / token | 路径 `resolve()` 后必须在根内（`..`、绝对路径、符号链接越界都拒绝） |
| `GET /api/models` | token | `{"models":[...相对路径], "default": ...}` |
| `GET /api/cubism-core` | token | 配置了本地 Core 才 200，否则 404 |
| `POST /api/quick/{action}` | token | 广播 `avatar.command` 等首个页面回执（3s）；无客户端/超时 → 409 `{ok:false,reason:"no_client"}` / `"timeout"`；未知 action 404；PTT 未开启 409 `ptt_disabled` |
| `GET /api/commands?q=` | token | 斜杠补全：命令 + `/skill:`（`handle.list_vfs("/skills")`，未挂 realm 时空）+ 模型项 |
| `GET /api/usage` | token | `{model,context_tokens,context_window,compact_threshold,context_ratio,context_stale,totals}`；无会话 503 |
| `POST /api/attachments` | token | multipart `file`（可多个）→ 暂存 + 元数据；超过数量/单文件上限 413 |
| `POST /api/message` | token | `{text, attachment_ids?, message_id?}` → 直接投递（`/skill:` 与外部脚本用）；附件缺失 410 |
| `GET /api/status` | token | `{agent, tools, usage}`（`/status` 的等价 REST） |
| `POST /api/session/clear` | token | 清空对话（`/clear` 的等价 REST） |
| `POST /api/session/compact` | token | 压缩上下文，返回 `{ok}`（`/compact` 的等价 REST） |
| `GET /healthz` | 无 | `{"status":"ok","conversation":...}` |
| `WS /ws` | token + Origin | 协议 v1；首帧必须 `hello{version:1}`；客户端新增 `command`（`id/name/args`）与 `user_message.attachment_ids`，服务端新增 `command_result` |
| `POST /tts` | token | `{"text","lang"}` → 音频 bytes；`SpeechError` → 502 |
| `POST /asr` | token | multipart `file` → `{"status":"ok","text":...}` |
| `WS /vad` | token | 2048 字节帧 → `{"probability","is_speech"}`；坏帧 close 1003；关闭时释放 lease |

`build_router(frontend) -> APIRouter`；`ClientConn(queue, name, stop_code)` 是广播出口
（队列 256，满时丢最旧）。`AvatarFrontend.request_command(command, payload, timeout=3.0)`
给 REST 用（注册 future → 广播 → 等首个回执）；WS `command` 走 `broadcast_command` +
`ws_acks` 映射，避免在收帧循环里等回执。

quick action 表（`quick.py`，`/api/quick`、斜杠命令共用）：`asr.toggle|on|off`、`stop`、
`motion.random`、`ptt.down|up`、`model.set`、`emotion.set`、`expression.set`、`motion.play`、
`facs.set`、`say`、`md`。斜杠命令表在 `commands.py`：`/help /clear /compact /session
/status /stop /asr /model /motion /expression /emotion /facs /say /md /skill:`。

附件生命周期：`POST /api/attachments` 写 `<home>/tmp/attachments/<conversation>/<uuid>__<name>`
（`LIORIUM_AVATAR_TMP` 可覆盖 tmp 根）；发送时按 id 读回、包成 `Attachment(kind,name,mime,data)`
交给 `deliver`（正文不再拼附件提示，`deliver` 自己追加 `[附件] <uri>`），投递成功即删；
超过 TTL 由后台任务清理。多会话前缀唯一性在 `AgentPool.load` 阶段校验
（`_check_http_prefixes`，重复/非法字符直接 `PoolConfigError`）。

### 18.4 CLI `liorium-avatar`

```
liorium-avatar --profile PATH [--conversation NAME] [--host 127.0.0.1] [--port 8090]
               [--log-level LEVEL] [--check]
```

`--check` 用临时 pool 校验 profile 并打印会话/前端/模型路径（不联网、不起服务）。
运行态自建 `HttpMountRegistry` + 根 FastAPI（`/healthz` + `/f` 分发器）+ uvicorn
（`workers=1`），不依赖 `liorium.gateway`。

## 19. `liorium.monitor`（2026-12-06，第 21 个包）

单 Agent 的调试控制台：Realm 提供 RPC，Frontend 在 Gateway 下托管页面与事件 WS。
完整设计见 [`plans/2026-12-06-agent-monitor.md`](plans/2026-12-06-agent-monitor.md)。

### 19.1 公开面

```python
from liorium.monitor import (
    ACTIONS, MonitorConfig, MonitorFrontend, MonitorRealm, MonitorRealmConfig,
)
```

`MonitorRealm`：`id="monitor"`、`instance_scope="agent"`、`state_scope="agent"`；
不实现 `tools()` / `mounts()` / `prompt_fragment()`。`on_message(RealmMessage)` 按
`message.name` 分派，未知 action 抛 `RealmError`。

`MonitorRealmConfig`（`extra="forbid"`）：`max_jobs=200`、`max_concurrent_jobs=8`、
`job_result_max_chars=2_000_000`、`max_read_bytes=8MiB`、`max_write_bytes=8MiB`。

`MonitorConfig`（frontend，`extra="forbid"`）：`http_prefix="/monitor/${conversation}"`、
`public_url=""`、`token=""`、`realm_id="monitor"`、`allowed_origins=[]`、
`event_buffer=2000`、`event_buffer_bytes=64MiB`、`client_queue=256`、
`max_body_bytes=16MiB`、`rpc_timeout=30.0`、`job_poll_ms=500`。

### 19.2 RPC action 表

`POST /api/rpc` body：`{"action": "...", "params": {...}}`；成功
`{"ok":true,"result":...}`，realm 错误 `{"ok":false,"error":{"type","message"}}`（HTTP 200）。

| action | params | result |
|---|---|---|
| `harness.info` | `{}` | `harness.info()` + `inbox_dir` / `conversation` |
| `harness.status` | `{}` | `AgentStatus` 的 JSON 形态 |
| `harness.usage` | `{}` | `UsageSnapshot` |
| `harness.realms` | `{}` | `{realms: RealmStatus[]}` |
| `harness.realm` | `{id}` | `{realm: RealmDetail}`：配置（遮罩 token/password）、工具、挂载、钩子、prompt fragment |
| `harness.queues` | `{}` | `{queue_depth,pending_context,buckets,items,queue_max,env_interval,env_remaining,batch_window}`；items 带 `age_seconds` / `deadline_in_seconds` |
| `harness.prompts` | `{}` | `{text,fingerprint,parts:[{source,label,kind,text}]}`；按 prompt 文件 / realm / 内置段拆分 |
| `harness.frontends` | `{}` | `{frontends: FrontendInfo[]}`；由 MonitorFrontend 直接返回，不经 realm |
| `harness.frontend` | `{id}` | `{frontend: FrontendInfo}`；配置遮罩、`describe()` 详情、HTTP 挂载 |
| `tools.list` | `{}` | `{tools:[{name,description,schema,invokable}]}`；Monitor 是受信 realm，`execute` 也可调用 |
| `tools.invoke` | `{name,args}` | `{job_id}`；后台 job；受信 realm 以 `allow_execute=True` 调用 `execute`；未知工具 / 并发上限直接报错 |
| `tools.job` | `{id}` | `{job:Job}` |
| `tools.jobs` | `{limit?}` | `{jobs:Job[]}`，最近优先 |
| `vfs.mounts` | `{}` | `{mounts:[{prefix,readonly,description,owner_id}]}` |
| `vfs.list` | `{path?}` | `{path,nodes:Node[]}` |
| `vfs.stat` | `{path}` | `{node}` |
| `vfs.read` | `{path}` | `ReadResult`（text / image / binary；超限只给元数据） |
| `vfs.write` | `{path,text}` | `{path,bytes,ack?}`；全量写入，last-write-wins |
| `vfs.mkdir` | `{path}` | `{path}` |
| `vfs.remove` | `{path,recursive?}` | `{ok,message}` |
| `vfs.find` | `{pattern,root?}` | `{paths[]}` |
| `stream.overview` | `{}` | `{available,root,watches,results,profiles,counts}`；读取 `stream://` 投影，未挂载时 `available=false` |
| `stream.detail` | `{kind,id,limit?}` | 轻量时间轴：`{available,kind,id,status?/manifest?,segments:[{segment_id,vfs,metadata_uri,start_ms,end_ms,duration_ms,frame_count,full_resolution_count,degraded,missing}],segment_total,config,profiles,summary}`；watch 用 VFS `list().meta`、result 直接用 `manifest.segments`，不逐个读 metadata，不返回帧 / ASR 正文 |
| `stream.segment` | `{kind,id,segment_id}` | `{segment}`：按需读取单个 `metadata.json`，补 `contact_sheet_uri/summary_uri/frames[].uri/frames[].full_resolution_uri` |

`Node`：`name/path/is_directory/is_symbolic/is_lazy/is_mount_point/writable/removable/
readonly/description/meta/content_kind/size`；`content_kind` / `size` 只对已物化内容给出。

`RealmDetail`：`id/state/error/shared/class/module/config/requires/state_scope/instance_scope/
context_every/context_due/context_injections/context_first/started_at/tools/mounts/hooks/
prompt_fragment`。`FrontendInfo`：`id/conversation/state/error/type/source/requires/config/
details/http`；`config` 与 `details` 中的 token/password/api_key 等字段显示为 `"***"`。

### 19.3 页面与 WS

| 路由 | 认证 | 说明 |
|---|---|---|
| `GET /` | token | `index.html`；写 cookie `liorium_monitor_token`，`Path=<挂载前缀>` |
| `GET /assets/{path}` | 无 | 构建产物；路径逃逸拒绝 |
| `POST /api/rpc` | token + Origin | 上面的 action 表；body 上限 `max_body_bytes` |
| `GET /api/health` | token | `{ok,agent_id,realm_id}` |
| `WS /ws` | token + Origin | 首帧 `hello{seq,conversation,agent_id,job_poll_ms,events}`，之后 `{type:"event",seq,ts,event}`；客户端只发 `ping`，服务端回 `pong` |

token 候选：cookie / `Authorization: Bearer` / `?token=`。`allowed_origins` 为空时要求
Origin 的 `host:port` 与请求 Host 一致；没有 Origin 放行。frontend 启动时确认
`handle.status().realms` 里 `realm_id` 为 `running`，否则前端启动失败（池状态可见）。

### 19.4 构建

页面源码在 `packages/liorium-monitor/web`（npm workspace `liorium-monitor-web`），
`npm run build -w liorium-monitor-web` 后把 `web/dist` 复制到
`packages/liorium-monitor/src/liorium/monitor/web/`，随 wheel 分发。开发期可设置
`LIORIUM_MONITOR_WEB_DIST` 指向 `web/dist`。

## 20. `liorium.video`（2026-12-09）

实时视频流与有限视频文件理解。Realm id 为 `stream`，依赖 `core.execute` 能力；重计算全部在
受管 `VIDEO` Processor 中，本包不依赖 `liorium.agent`。

### 20.1 `StreamRealm` 与 execute 模块

| 名字 | 签名 / 字段 | 语义 |
|---|---|---|
| `StreamRealm` | `id="stream"` / `requires=["core"]` / `Config=HostPolicy` / `state_scope="agent"` / `instance_scope="agent"` | 注册 execute 模块 `stream`，挂载只读 `stream://`（VFS `/stream`） |
| `HostPolicy` | `allowed_schemes=("file","camera","screen")` / `allowed_asr_providers` / `max_active_watches=4` / `max_analysis_fps=16` / `max_collage_pixels=4_000_000` / `max_frame_budget=16` / `max_queue_items=64` / `max_retention_seconds=7200` / `max_segments_per_operation=500` / `disk_quota_bytes=2 GiB` / `start_timeout_s=30` / `cancel_timeout_s=10` / `allowed_process_root_pids=None` | 宿主硬上限与旁路策略；Agent 只能往下调 |
| `StreamAPI` | `methods()` | execute 模块方法白名单，不提供 `configure` / `read` |
| | `await watch(uri, profile="generic", options=None) -> dict` | 持续性源；校验、启动独立 `VIDEO` 实例并等 Source ready 后返回，不等首段。有限文件返回用法错误 |
| | `await process(uri, profile="generic", options=None) -> dict` | 本地有限可 seek 文件；等待全部处理与已调度 ASR，返回 `process_id` / `manifest_uri` / `segment_count` / `manifest` / `result`；不调用 `push` |
| | `await unwatch(watch_id) -> dict` | 停止采集、取消流式调用、回收该实例；已发布片段保留到过期 |
| | `await status(watch_id) -> dict` | 活动或已停止 watch 的状态；高频进度只在 `status.json` / metadata |
| | `await list() -> list[dict]` | 本 Agent 的活动 watch |
| | `await profiles() -> dict` | 内置 Profile 默认树、宿主上限与合并/不可变规则 |

同一 Agent、同一标准化源已有活动 watch 时，`watch` 整次拒绝并返回现有 `watch_id`；配置在创建后
不可变，改参必须先 `unwatch`。实时通知固定走内部 `MAJOR + AUTO`，不经过 Agile 裁决。

### 20.2 `stream://` 只读投影

```text
stream://profiles/{screen,generic}.json
stream://watches/<watch_id>/status.json
stream://watches/<watch_id>/segments/<segment_id>/{contact_sheet.webp,metadata.json,summary.md,frames/*.webp,full_resolution/*.png}
stream://results/<process_id>/manifest.json
stream://results/<process_id>/summary.md
stream://results/<process_id>/segments/<segment_id>/...
```

总摘要按 60 秒聚合成章节，列出代表帧与 ASR 文本，`manifest.summary_uri` 指向它。
离线片段首尾相接；视觉活动稳定开始/结束时切段，静止段 1 帧，动态段最多 4 帧。
选帧先裁掉 `frames.subtitle_band` 再比较灰度/饱和度；只换字幕的帧归并，真实运动
使用更严格的 `frames.near_duplicate_motion_distance` 保留。拼图最多 4 格并尽量接近 1:1。
`full_resolution/*.png` 与拼图每格一一对应，是解码帧的无损原图；`manifest.segments[].full_resolution`
给出各原图的 URI，`metadata.frames[].full_resolution` 给出相对路径。Monitor 只在用户切换
“原图”时按需读取当前帧，离开视图立即从内存释放。
`asr.concurrency` 控制单次 process / watch 并发；process 所有片段共享同一并发池，
不逐段串行。未显式设置时 DeepSeek 为 40，其它 Provider 为 4。ASR 日志输出开始、
10% 节流进度和最终完成/失败数。

目录由磁盘 SegmentStore 惰性读取；`manifest.json` 只引用拼图、summary、原帧与时间范围，不内联
图片。图片 `read` 返回 `image_refs`，由 `mm_bridge` 在模型请求期解析，不进 OutputStore /
checkpoint。TTL、段数与配额清理只删除已发布的旧 segment，staging 不暴露。

### 20.3 Profile、配置与公开算法面

`profiles()` 内置 `screen`（2 fps、OCR 开、光流关、最多 9 帧）与 `generic`（4 fps、光流开、
OCR 关、最多 6 帧）。`options` 与 Profile 深合并：字典逐层合并，数组与标量整体替换；未知字段、
越界或超过宿主上限整次拒绝。`ResolvedConfig` 是不可变快照，含稳定指纹。

P3 纯算法/存储还公开：`VideoFrame` / `AudioBlock` / `StageStats` / `AnalysisRecord` /
`MotionEstimate` / `QualityScore` / `FrameAnalyzer` / `SparseOpticalFlow` / `TesseractOcr` /
`VideoPipeline` / `OfflineVideoPipeline` / `plan_collage_layout` / `select_candidates`；
`SegmentStore` / `StoredSegment` / `CleanupReport` / `Timeline` / `SegmentMetadata` /
`ProcessManifest` / `WatchStatus`。所有 metadata 与 manifest 可序列化，不含图片或音频 bytes。

### 20.4 错误

`VideoConfigError`（配置/pydantic 校验）、`StreamRealmError` / `StreamUsageError` /
`StreamDuplicateWatchError(watch_id)` / `StreamNotFoundError`、`StoreError` /
`UnsafePathError` / `SegmentNotFoundError` / `SegmentExistsError` / `InvalidMetadataError`、
`PipelineError` / `PipelineInputError` / `PipelineCoreError` / `CollageLayoutError` /
`FlowUnavailableError`。可选阶段缺失时显式降级并记录，不用全屏截图/静音成功冒充支持。

## 21. npm 四个包（浏览器端）

| 包 | 导出 | 说明 |
|---|---|---|
| `liorium-avatar-render` | `AvatarStage`（Vue 组件）、`createAvatarStage`、`Live2DAdapter`、`WebSocketTransport`、`createCustomTransport`、`createPerformanceLayer`、`MotionTokenStream`、`parseMotionTokens`、`loadCubismCore`、`DEFAULT_CUBISM_CORE_URL`、`deriveFallbackProfile`、`loadProfile`、`PERFORMANCE_LIMITS`、`clampHoldMs` + 类型 | 自包含入口把 pixi / soullink 打进包；`liorium-avatar-render/peer` 同名导出但依赖全部 external；`style.css` 单独导出。舞台新增 `getModelBounds` / `isPointOnModel` / `getModelPosition` / `setModelPosition` / `getModelScale` / `setModelScale(0.1–2)` / `resetModelPosition` / `enableModelDrag({persistKey, storage, minVisibleRatio=0.6})` |
| `liorium-chat-ui` | `Composer`、`QuickBar`、`ResultBubble`、`StatusDock`、`SlashAutocomplete` + `formatUsage` / `formatTokenCount` / `clampToViewport` / `createSessionStore` / `attachDrag` / `ICONS` + 类型 | Vue 3 组件（`peerDependencies: vue ^3.5`），纯展示 + 事件，不碰网络；保留 Faust 的 `#textChatBar` / `#modelQuickController` / `#asrBubble` / `#statusDock` ID，每页单实例；`style.css` 含 `--faust-*` 令牌 |
| `liorium-speech-web` | `TtsSplitter` / `createChunker` / `demoSplit` / `tokenLength`、`createTtsQueue`、`createAudioPlayer`、`createMicCapture` / `DEFAULT_VAD_CONFIG` / `encodeWav` / `resampleFloat32`、`createSpeechController` / `useSpeech` / `setVueLifecycleHooks`、`createMotionTokenExtractor` / `extractMotions` / `stripMotionTokens` + 类型 | 端点 `tts` / `asr` / `vad` 默认相对路径；不直接连聊天 WS |
| `liorium-msg-render` | `renderEntryHtml`、`renderEntriesHtml`、`patchEntryNode`、`entryKey`、`entryHash`、`formatBubbleText`、`formatToolValue`、`summarizeToolCall`、`renderMarkdown`、`sanitizeHtml`、`hydrateMermaid`、`summarizeToolArgs`、`escapeHtml` + 类型 | 条目渲染内核（无 Vue 组件）：条目 `{id, role, type, text?, meta?, ts?, pending?}`；`type` 是 `text` / `md` / `reasoning` / `tool` / `compact` / `error` 之一；`style.css` 只含代码复制与 mermaid 占位 |

页面装配：`liorium-avatar-interact/web` 的 `App.vue` 用 `WebSocketTransport` +
`createAvatarStage` + `createSpeechController`，把状态以 props 传给 chat-ui 四件套；
舞台**不订阅** transport，所有 `avatar.command` 由页面执行并回 `command_result`
（快捷栏按键走 `POST /api/quick/<action>`，PTT 走本地即时路径）。

`createSpeechController` 的关键选项：`endpoints`、`lang`、`chunkIdealTokens=30`、
`vad{threshold,silenceMs,minSpeechMs,prerollMs}`、`mic`、`tts`、`abortStopsMic` 与回调
`onUserText` / `onAssistantDelta` / `onChunkStart({motions,text,index})` / `onAnalyser` /
`onState` / `onVadProbability` / `onError`。终态必须 `await endTurn()`（内部
`TtsSplitter.flush()`），用户打断用 `abort()`。

## 附录：`liorium.agile`（2026-12-04）

Agile 是**运行期自建模块**的能力包，作者 API 与 FaustBot 的 `agile_base` 兼容。
完整行为（目录布局、worker 协议、`onPush` 决策、muted 摘要、迁移工具）见
[`AGILE.md`](AGILE.md)；这里只列公开名字。

```python
from liorium.agile import (
    AgileRealm, AgileRuntime, AgileWorker,
    AgileModule, AgileContext, AgileStorage,
    AgileHookBase, AgileHookType, build_invoker,
    Continue, Mute, Escalate, PushEntry, NodeView,
    BUCKETS, format_digest,
)
```

- `AgileRealm`：`id="agile"`、`requires=["core"]`、`instance_scope="agent"`；
  `mounts()` 提供只读 `/docs/agile`（完整作者文档 `AGILE.md`）；`prompt_fragment()`
  描述管理入口与 `agent://docs/agile/AGILE.md`；`tools()` 提供 `agileOperate`。
  `on_message` 未实现（不接受宿主消息）。
- `AgileRealm.ctx.capability("core.execute")`：core realm 提供的
  `ExecuteModuleRegistry`；注册表在 core 停用后清空，调用明确失败。
- `AgileRuntime`：`start()` / `close()`、`install(name, source)`、`load` / `reload` /
  `unload` / `enable` / `disable`、`set_limit(name, value)`、`list_status()`、
  `format_status(name)`、`format_overview()`、`logs_text(name, level)`。
  配置：`dir` / `max_inflight` / `max_restarts` / `start_timeout` /
  `digest_interval` / `max_escalate_bucket`。
- `AgileModule` 装饰器：`vfsContentFunc(path, cacheStrategy="cache@10", description="")`、
  `vfsWriteHook(path)`、`vfsEditHook(path)`、`registerInterval(seconds)`、
  `onloadHook()`、`onunloadHook()`、`onPush()`、`onEvent()`；每个模块必须导出
  `get_agile_module() -> AgileModule`。
- `EventView`：`onEvent` 收到的只读快照（`type` / `payload` / `turn_id` / `get()`）；
  覆盖全部事件类型，返回值忽略，慢监听按每模块 4096 条有界队列丢最旧。
- `AgileContext`（worker 内）：`vfs_write` / `vfs_read_text` / `vfs_write_symbolic` /
  `vfs_set_write_handler` / `vfs_set_edit_handler` / `vfs_delete` / `push` /
  `event_fire` / `log` 家族 / `processor` / `processor_status` / `storage`（同步 KV）。
- `Continue` / `Mute(reason="", group="muted")` / `Escalate(bucket="major", reason="")`：
  `onPush` 的三种决策；`Escalate` 只升不降，默认上限 `MAJOR`。
- `equeue`（execute 代理，注册到 core 的 `execute` 注册表）：
  `await equeue.list()`、`await equeue.mute(id, reason=..., group=...)`。
- `agent.set_push_gateway()` / `agent.push_internal()` / `agent.queues` /
  `agent.on_mute()` / `agent.add_queue_source()`：宿主端口（`RealmHostPort` 上同名方法），
  能力包不需要直接 import agent。
- `agent.subscribe_events()`（`RealmHostPort`）：只读事件流订阅（等效 `agent.stream()`）；
  `EventHub` 保证独立队列、不阻塞、不改事件、不回放。
