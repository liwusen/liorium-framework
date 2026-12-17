# Araya 维护器改为 Liorium Agent 封装及多模态记忆读取计划

日期：2026-12-16
状态：待批准执行
范围：`packages/liorium-memory/src/liorium/memory/araya/` 及其测试、`docs/API.md`、`docs/MEMORY.md`。不修改 `liorium-agent` 核心、`RealmManager`、`MemoryRealm` 主流程、provider、profile 与其他 realm。

## 1. 目标

1. 把 Araya 当前自己维护的 `bind_tools + LangChain LLM` 工具循环替换为 **Liorium Agent 封装**。
2. 每次自动 / 手动维护运行创建一个隔离、短生命周期的 `LioriumAgent`，由完整 Liorium 回合运行时执行。
3. 接入 Liorium 正常 Artifact 机制：
   - 工具输出走正常 `OutputStore` / `ArtifactStore` 包装；
   - 子 Agent 获取正常 `/artifacts` 投影；
   - 新增内部 `artifact(artifact_id, begin_line, end_line)` 工具按行读取 artifact。
4. 让 Araya 具备多模态记忆库读取能力：
   - 读取记忆图片附件时返回标准多模态工具结果及 `memories://` 引用；
   - 子 Agent 通过只读 `/memories` VFS 投影让 `mm_bridge` 在模型请求期解析图片/音视频引用；
   - 不把图片、音频、视频字节内联到工具结果、checkpoint、artifact store 或日志。
5. 保持现有 Araya 外部语义不变：空闲触发、单飞、`pending_trigger` 合并、水位推进、失败/取消不推进水位、运行日志、`araya` execute API、`/araya/*` 不索引、`/auto_index.md` 正常索引。

## 2. 非目标

- 不修改 `LioriumAgent`、`LangGraph`/`LangChain` 核心实现。
- 不把 Araya 改造成常驻用户对话 Agent；仍每轮创建并关闭。
- 不修改 `MemoryRealm.tools()`，内部 `araya_*` / `artifact` 工具不进入父 Agent 工具表。
- 不修改记忆库 SQLite schema、写入管线、实体抽取、索引策略。
- 不修改 `MemoryConfig.maintenance_enabled`、CLI、profile 格式、`core.execute` 模块 API。
- 不支持在 Araya 内部递归创建子代理或执行 `execute`。

## 3. 当前问题

- `araya/loop.py` 直接调用 `chat_model.bind_tools`，手工构造 `SystemMessage` / `HumanMessage` / `AIMessage` / `ToolMessage`，绕过 `LioriumAgent` 的回合调度、事件流、工具节点、OutputStore、Artifact、多模态桥和 checkpoint。
- Araya 自己构造的是临时 LangChain 工具表，不受 LioriumAgent 的 `/artifacts` 投影和 `OutputStore` 正常机制保护。
- `araya_read_file` 对图片附件只返回 `text: null`、`bytes`、`line_count`，模型看不到图片；子 Agent 也没有 `/memories` 挂载，`mm_bridge` 无法解析 `memories://` 引用。
- Araya 没有读取工具输出 artifact 的内部工具，长输出被截断后无法按行取回。

## 4. 目标架构

```mermaid
flowchart TD
    M[ArayaMaintainer] --> R[run_araya_agent]
    R --> A[临时 LioriumAgent]
    A --> RMs[ArayaToolRealm]
    RMs --> T[araya_* 工具 + artifact 工具]
    RMs --> MM[只读 /memories 投影]
    A --> VFS[子 Agent 私有 VFS]
    A --> ART[共享父 ArtifactStore / OutputStore]
    A --> MMW[mm_bridge]
    MMW --> MEMVFS[父 MemoryRealm VFS 投影]
    T --> STORE[MemoryStore / EntityGraph]
    T --> ART
    T --> MEMVFS
```

### 4.1 `ArayaToolRealm`

新增 Araya 专用内部 realm（放在 `araya/agent.py` 或 `araya/tools.py`）：

- `id = "araya"`，`requires = ()`，`instance_scope = "agent"`，`state_scope = "agent"`；
- 持有本轮 `ArayaToolContext`；
- `tools()` 返回 `build_araya_tools(tool_ctx)`；
- `prompt_fragment()` 返回空串（稳定提示由 `system_prompt_override` 提供）；
- `mounts()` 返回只读 `/memories` 挂载，复用父 `MemoryRealm.mounts()` 的 VFS 投影，不共享父 Agent 其他 VFS 或 Agent 资源；
- 每次维护运行只存在于临时子 Agent 内部，不注册到父 `RealmManager`。

### 4.2 子 Agent 装配 `run_araya_agent`

新增 `araya/agent.py`（或 `loop.py` 重写后的实现）：

- Agent id：`f"araya-{run_id}"`；
- 临时目录：每轮创建 `tempfile.mkdtemp(prefix=f"liorium-araya-{run_id}-")`，用于 `inbox_dir`、checkpoint、fallback artifacts；运行结束后关闭 Agent 并清理；
- `AgentSpec`：
  - `inbox_dir=run_dir`
  - `model=model_label`（父 `ctx.agent_spec.model` 优先，缺省 `"araya"`）
  - `prompt_sources=()`
  - `realms=(RealmSpec(id="araya"),)`
  - `limits=Limits(max_turns=max_steps, context_window=0)`，保留默认 `max_tool_output_chars=120`，让正常 OutputStore 包装生效；不使用高阈值绕过 artifact；
  - `images=父 ctx.agent_spec.images`（若存在），否则 `ImageOptions()`，继承图片缩放 / Files API / `native_audio` / `native_video`；
  - `boot=None`；
- 模型：
  - 优先使用父 `ctx.chat_model_factory`；
  - 兼容只有 `ctx.chat_model` 的测试/独立上下文；
  - 包装成普通零参 lambda 传入 `LioriumAgent(model_factory=...)`，保证子 Agent 关闭时不关闭父模型或 `ChatModelPool`；
- ArtifactStore：
  - 优先使用父 `ctx.artifacts`（真实 Agent 的 `OutputStore`）；
  - 父 `ctx.artifacts is None` 时，在临时 run 目录创建正常 `OutputStore(root=run_dir / "artifacts")`；
  - 同一个 store 同时传给子 `LioriumAgent(artifacts=...)` 和 `ArayaToolContext.artifacts`；
  - 子 Agent 的 `LioriumAgent._mount_artifacts()` 正常挂载 `/artifacts`；关闭子 Agent 不调用 `reset()` / `clear()`；
- 父子输入：
  - `system_prompt_override=MAINTENANCE_SYSTEM_PROMPT`；
  - 每轮 `instruction = build_instruction(...)` 通过 `agent.push(instruction, id=entry_id, bucket=Bucket.MAJOR, origin="araya")` 送入；
- 执行顺序：
  1. `await agent.start()`；
  2. `subscription = agent.stream(ids=[entry_id])`，先取迭代器；
  3. `agent.push(...)`；
  4. 迭代事件直到 `done` / `error` / `interrupted`；
  5. 收集最终回答文本；
  6. `finally` 关闭订阅、关闭 Agent、清理临时目录。

### 4.3 事件、超时和错误映射

- 最终回答：累加 `delta` 事件文本；收到 `tool_start` 时清空当前文本累积，只保留最后一次工具调用之后模型的最终文本（与旧 `run_tool_loop` 返回最终 `AIMessage.content` 对齐）。
- 终态事件：
  - `done`：正常结束，返回最终文本；
  - `error`：无错误上下文时抛出 `ArayaLoopError`；错误文本包含 LioriumAgent 的模型调用上限标记时抛出 `ArayaStepLimitError`；错误文本映射逻辑集中在一个函数中；
  - `interrupted` / 流提前结束：抛出 `ArayaLoopError`（外部任务取消时让 `asyncio.CancelledError` 正常传播）；
  - 整体超时由 `asyncio.timeout(timeout)` 包裹，抛出 `ArayaTimeoutError(f"维护循环超时（{timeout:.1f} 秒）")`；
- `finally` 关闭顺序：
  1. 关闭 stream subscription；
  2. `await asyncio.shield(agent.close())` 防止取消路径打断 checkpoint 关闭；
  3. 清理临时目录；Windows 下 SQLite 句柄释放延迟时做有限重试和 `gc.collect()`，失败只记录 warning；
  4. 确保不留下 `TurnWorker` 后台任务、SQLite 句柄或订阅任务。

### 4.4 兼容入口

- 保留 `ArayaLoopError`、`ArayaStepLimitError`、`ArayaTimeoutError`、`MAX_STEPS=80`、`MAX_TIMEOUT_SECONDS=900` 及模块导出。
- 保留 `run_tool_loop(chat_model, tools, system_prompt, instruction, max_steps=..., timeout=...)`，但内部改为构造临时 `LioriumAgent`：
  - 静态工具 realm 返回传入工具；
  - `system_prompt_override=system_prompt`；
  - `model_factory=lambda _label: chat_model`；
  - 不再 import/调用 `langchain_core.messages` 或直接 `bind_tools`；
- `ArayaMaintainer._run_round` 使用新的 `run_araya_agent(...)`，不经过兼容函数；
- `araya/loop.py` 只保留错误类型、常量、兼容入口和错误映射 helper，避免顶层导入 `LioriumAgent` / `OutputStore`；实际运行入口懒导入 `liorium.agent`。

## 5. 正常 Artifact 机制

1. 所有 Araya 工具输出继续经过子 `LioriumAgent` 的 `wrap_tools` / `OutputStore`：
   - 短且单行结果原样返回；
   - 长结果或带换行的结果按 Liorium 正常规则写入 shared/fresh `ArtifactStore`，模型看到摘要或 `artifact://<id>`；
   - Araya 不再通过 `max_tool_output_chars` 禁用或弱化包装。
2. `ArayaToolContext` 增加 `artifacts` 字段：
   - 由 runner / `run_araya_agent` 注入；
   - 未注入时 `artifact` 工具返回 JSON error，不静默创建隐藏 store。
3. 子 Agent 的 `LioriumAgent(artifacts=artifact_store)` 挂载 `/artifacts`；`artifact://` / `artifacts://` 两种写法均可用。
4. 工具输出错误保持 Araya 的 JSON 约定：`build_araya_tools` 的每个工具在边界捕获异常并返回 `{"status":"error","error":"..."}`；同时覆盖 `artifact` 的所有非法输入。
5. 父子共享 artifact store 时：
   - Araya 可以读取父 Agent 生成的 artifact；
   - 父 Agent 可以用正常 `read artifact://...` 读取 Araya 运行期间生成的 artifact；
   - 关闭子 Agent 不重置、不清空共享 store。

## 6. `artifact(artifact_id, begin_line, end_line)` 工具

放置于 `araya/tools.py`，由 `build_araya_tools` 暴露；不进入 `MemoryRealm.tools()`。

### 6.1 输入

- `artifact_id: str`：必填；接受裸 id、`artifact://<id>`、`artifacts://<id>`；
- `begin_line: int`：1-indexed 起始行；支持与 `read` 一致的负值倒数语义；
- `end_line: int`：1-indexed 结束行；支持与 `read` 一致的负值倒数语义；
- 非法类型、空 id、非法范围返回 JSON error，不抛异常到模型外层。

### 6.2 读取规则

- 通过 `ArtifactStore.get(artifact_id)` 取回，不直接拼磁盘路径；
- 兼容 `Artifact` 对象（有 `.content` / `.content_type` / `.metadata`）及映射形态；
- 文本内容按 `\n` 分行；行范围语义与 `read` 的 `apply_selector` 对齐：
  - 1-indexed 闭区间；
  - 负数从末尾计数；
  - 越界 clamp 到 `[1, total_lines]`；
  - `begin_line > end_line` 时交换；
- 返回 JSON：
  ```json
  {
    "status": "ok",
    "artifact_id": "read_1",
    "content_type": "text",
    "total_lines": 120,
    "begin_line": 10,
    "end_line": 20,
    "text": "...",
    "truncated": false
  }
  ```
- `text` 截断到 `MAX_TEXT_CHARS`（20,000 字符）；超过时 `truncated=true`；
- 不存在的 artifact 返回 `{"status":"error","error":"找不到 artifact: <id>"}`；
- 图片 / 多模态 artifact 只返回 `content_type`、描述、图片数量等元数据，不把 base64 或二进制放入工具结果；需要显示图片时由模型上下文中的正常 `artifact://` 引用 / `mm_bridge` 机制处理。

## 7. 多模态记忆库读取

### 7.1 只读 `/memories` 挂载

- `ArayaToolRealm.mounts()` 从父 `MemoryRealm.mounts()` 取 `/memories` 的 `VfsMount`，在子 Agent 私有 VFS 上安装**只读**挂载：
  ```python
  VfsMount(prefix="/memories", vfs=parent_mount.vfs, readonly=True, description=...)
  ```
- 仅共享记忆投影用于读取；不共享父的 `agent://`、`/skills`、`/uploads` 等 VFS；
- 子 Agent 的写操作仍走 Araya 工具（`araya_write_file` / `araya_edit_file` / store API），不通过该挂载写入；
- 挂载失败使子 Agent 启动失败，由维护器记为本轮 error，不静默降级为“看不到图片”。

### 7.2 `araya_read_file` 行为

- 文本记忆：保持现有处理与返回字段，`text` 截断到 `MAX_TEXT_CHARS`；
- 图片附件（`entry.is_image` 或 `content_type` 为 `image/*`）：
  - 返回标准多模态工具结果 JSON：
    ```json
    {
      "kind": "multimodal_tool_result",
      "text": "记忆图片: /images/cat.png\n描述: ...",
      "image_refs": ["memories://images/cat.png"],
      "path": "/images/cat.png",
      "content_type": "image/png",
      "description": "...",
      "bytes": 12345
    }
    ```
  - 不返回 base64 / bytes；
  - `wrap_tools` 识别 `multimodal_tool_result` 且只有引用、无 inline 媒体，不写入 OutputStore；
  - 子 Agent `mm_bridge` 在模型请求期按 `memories://...` 通过只读 `/memories` VFS 读取图片，按父 `ImageOptions` 校验/缩放/转换，不修改 ToolMessage、checkpoint 或 artifact store；
- 音频/视频附件（`audio/*` / `video/*`）：
  - 返回 `kind=multimodal_tool_result`，分别带 `audio_refs` / `video_refs` 的 `memories://...` 引用；
  - 是否原生支持由子 Agent 继承的 `ImageOptions` 和模型能力决定，不支持时按 `mm_bridge` 既有规则降级为文本提示；
- 其他二进制：
  - 返回 JSON metadata：`status=ok`, `path`, `content_type`, `description`, `bytes`, `text=null`, `truncated=false`，不内联二进制；
- `araya_list_tree` 返回项增加 `content_type`，让模型识别图片、音频、视频、普通二进制；
- 更新 `MAINTENANCE_SYSTEM_PROMPT`：
  - 读取记忆内容用 `araya_read_file`；
  - 图片/音视频会作为多模态上下文进入后续模型请求，不要尝试把二进制写进正文；
  - 工具结果出现 `artifact://` 或截断提示时，用 `artifact(artifact_id, begin_line, end_line)` 按行继续读取；不要编造 artifact id；
  - 继续遵守 `/araya` 不建索引、`/auto_index.md` 固定格式等现有规则。

### 7.3 媒体配置继承

- 子 `AgentSpec.images` 使用父 `ctx.agent_spec.images`（存在时）；
- 子 `LioriumAgent` 的 `api_format` 使用 `getattr(parent_ctx, "api_format", None)`（当前 `RealmContext` 不暴露时可为 `None`，由 `image_transport` 按模型类型推断）；不修改 `RealmContext`；
- 子 Agent 的 `build_image_transport` / `mm_bridge` 正常工作，父 Agent 的 Files API 缓存路径使用子临时目录，避免并发冲突；不向父 Agent 的 checkpoint 写图片字节。

## 8. 文件级修改清单

| 文件 | 修改 |
|---|---|
| `araya/tools.py` | `ArayaToolContext` 增加 `artifacts`；新增 `artifact` 工具；`araya_read_file` 支持文本/图片/音视频/二进制；`araya_list_tree` 增加 `content_type`；工具异常边界统一返回 JSON error |
| `araya/agent.py`（新增） | `ArayaToolRealm`、`run_araya_agent`、临时 `LioriumAgent` 生命周期、事件收集、错误映射、临时目录清理、共享 ArtifactStore 注入 |
| `araya/loop.py` | 保留错误类型、常量和兼容 `run_tool_loop`；移除直接 `bind_tools`/`AIMessage`/`ToolMessage` 循环 |
| `araya/runner.py` | `_run_round` 解析 `model_factory` / `artifacts` / `images`，设置 `tool_ctx.artifacts`，调用 `run_araya_agent`；保留水位/日志/取消语义 |
| `araya/prompt.py` | 系统 prompt 增加 artifact 与多模态记忆读取规则；保持稳定文本，动态 run 信息仍在 `build_instruction` |
| `araya/__init__.py` | 导出新增内部符号；保留原异常/常量/`run_tool_loop` 导出 |
| `araya/state.py` | 不改 |
| `araya/api.py` | 不改 execute API、状态字段与参数校验 |
| `memory/realm.py` | 不改；只使用既有 `mounts()` / `ctx.artifacts` |
| `memory/graph.py` | 不改；保持现有原子合并/删除事务 |
| `tests/araya_helpers.py` | 为启用维护的测试注入 `OutputStore` 作为 `RealmContext.artifacts`；提供 artifact/memory image 测试辅助 |
| `tests/test_araya_*.py` | 见第 9 节 |
| `docs/API.md`、`docs/MEMORY.md` | 更新 Araya 内部运行方式、artifact 工具、多模态记忆读取和共享 ArtifactStore 说明 |

明确不修改：`packages/liorium-agent/**`、`packages/liorium-realm-base/**`、`packages/liorium-core-tool/**`、`packages/liorium-memory/src/liorium/memory/realm.py`、`config.py`、`packages/liorium-cli/**`。

## 9. 测试计划

### 9.1 既有 Araya 行为回归

- `test_araya_state.py`：
  - 默认/重启恢复；
  - 空闲触发；
  - 同一空闲期不重复；
  - 无变更时推进水位且不启动子 Agent；
  - 手动触发无变更仍执行；
  - 失败 / 超时不推进水位；
  - 运行中合并一个 `pending_trigger`；
  - stop 取消并记录 `interrupted`。
- `test_araya_api.py`：
  - disabled 时 `araya` execute 模块仍注册、`status.enabled=false`、`trigger()` 拒绝、`configure()` 不能改总开关；
  - 启用时 `status/changes/runs/log/trigger/configure` 行为不变；
  - 非法 `run_id` / 未知参数被拒绝。
- `test_araya_concurrency.py`：
  - 维护写入与主 store 写入并发后 SQLite `integrity_check` / `foreign_key_check` 正常；
  - `changed_nodes(offset=...)` 与 `/araya` 过滤保持；
  - 子 Agent 取消后无残留任务/临时目录（可检查运行目录或进程内任务数）。

### 9.2 Liorium Agent 封装测试

- 确认 `run_araya_agent` 通过真实 `LioriumAgent` 运行（不是直接 `bind_tools` 循环）：
  - 用一个记录型工具 / `ScriptedChatModel` 验证工具调用、工具结果回填、最终文本；
  - 验证模型工厂从父 `ctx.chat_model_factory` 获取，父模型未被关闭；
  - 验证系统提示来自 `system_prompt_override=MAINTENANCE_SYSTEM_PROMPT`，动态 `run_id` / 时间在指令消息中；
  - 验证 `run_tool_loop` 兼容入口也走同一 Liorium Agent 封装。
- 步数超限映射为 `ArayaStepLimitError`，整体超时映射为 `ArayaTimeoutError`；
- 工具返回错误 JSON 后模型继续调用，不能因工具异常终止整个维护；
- 最终文本只取最后一次工具调用后的回答；
- 子 Agent 关闭时 `model_factory` / 父模型未被关闭。

### 9.3 Artifact 机制测试

- 父 `RealmContext` 注入 `OutputStore`：
  - Araya 工具输出长文本时正常进入共享 store，生成 `artifact://<id>`；
  - `artifact(artifact_id, begin_line, end_line)` 按行读回正确内容；
  - 裸 id、`artifact://`、`artifacts://` 均可用；
  - 1-indexed、负行号、越界 clamp、起止反向和空内容行为与 `read` 行选择器一致；
  - 缺失 artifact、非法 id、非法行参数返回 `{"status":"error"...}`；
  - 图片/多模态 artifact 只返回元数据，不内联字节；
  - 子 Agent 关闭后共享父 `OutputStore` 内容保留且未 `reset`；
  - 父 Agent 能读取 Araya 运行期间产生的 artifact。
- 默认 `max_tool_output_chars` 不被调高绕过，验证长结果确实经过正常 OutputStore 包装；
- 独立无 `ctx.artifacts` 时验证 fallback store 可正常使用，且临时目录清理。

### 9.4 多模态记忆读取测试

- 用 `write_attachment("/images/cat.png", PNG, content_type="image/png", description="一只猫")` 写入真实图片：
  - `araya_read_file` 返回 `kind=multimodal_tool_result` 和 `image_refs=["memories://images/cat.png"]`；
  - 工具结果不含 base64 / 原始字节；
  - `/memories` 只读挂载存在；
  - 子 Agent 的 `mm_bridge` 在模型请求中解析图片为图片块（若环境无 Pillow / 坏图，验证遵循既有降级文案）；
  - checkpoint、日志、artifact store 不保存图片字节。
- 音频 / 视频附件：返回 `audio_refs` / `video_refs`，由 `mm_bridge` 按模型能力处理；
- 普通二进制附件：返回 metadata、无内联内容；
- 文本记忆 `araya_read_file` 行为保持不变；
- `araya_list_tree` 返回 `content_type`；
- 只读挂载不能被 Araya 子 Agent 当作可写 VFS 使用（工具写操作仍通过 store，且挂载对象 readonly）。

## 10. 验收命令

在 `D:\dev\faustbot\liorium` 下执行，清理可能污染 CLI 测试的环境变量：

```bash
env -u LIORIUM_MODEL -u LIORIUM_PROVIDER_CONFIG -u LIORIUM_MEMORY_DIR \
  -u LIORIUM_WORKSPACE -u LIORIUM_EMBED_BASE_URL -u LIORIUM_EMBED_KEY \
  -u LIORIUM_EMBED_MODEL \
  uv run python -m pytest \
  packages/liorium-memory/tests \
  packages/liorium-agent/tests/test_ctx_model.py \
  packages/liorium-cli/tests/test_cli_setup.py \
  tests/test_architecture.py -q
```

补充检查：

```bash
# Araya 内不得再直接调用 bind_tools / 直接 import LangChain message
rg -n "bind_tools|AIMessage|ToolMessage|from langchain_core.messages" \
  packages/liorium-memory/src/liorium/memory/araya

# 检查是否存在残留临时目录 / 禁用维护不创建子 Agent（由测试断言）
```

验收通过条件：

- 上述相关测试全部通过；
- `tests/test_architecture.py` 通过；
- 新增测试覆盖 Artifact、共享 store、多模态图片/音视频/二进制、取消清理、错误映射；
- 禁用 `maintenance_enabled` 时不会导入/创建 `LioriumAgent`，execute API 行为不变；
- 所有临时 `LioriumAgent` 资源在正常、超时和取消路径均关闭；
- 父 `MemoryRealm.tools()` 中不出现 `artifact` 或任何 `araya_*` 工具。

## 11. 风险与处理

| 风险 | 处理 |
|---|---|
| 每轮创建完整 `LioriumAgent` 有启动开销 | 仅在实际维护运行（有变更/手动触发）时创建；保持单飞和 15 分钟超时；不改变默认空闲阈值 |
| Windows 上 SQLite checkpoint 句柄清理失败 | `shield(agent.close())` 完成后清理；有限重试 + `gc.collect()`；失败记录 warning，不掩盖水位收尾 |
| LioriumAgent 工具节点可能并行执行多个 tool calls | `ArayaToolRealm` 工具通过每轮共享 `asyncio.Lock` 串行化（或确认核心顺序执行并加测试），避免记忆写入/操作记录乱序 |
| 正常 OutputStore 包装改变长 JSON 可见性 | 接受正常机制；`artifact` 工具提供按行读取；测试确保摘要与引用可读，模型能继续读取 |
| `mm_bridge` 依赖子 VFS 的 `/memories` 挂载 | `ArayaToolRealm.mounts()` 在子 Agent 启动时挂载；挂载失败使本轮失败并写日志，不静默丢图片 |
| 父 `ctx.artifacts` 为空 / 独立运行 | 在临时 run 目录创建正常 `OutputStore` 并注入 `ArayaToolContext` 和子 Agent |
| 子 Agent 错误只以事件字符串返回 | 集中映射到 `ArayaStepLimitError` / `ArayaLoopError`；无法识别统一作为本轮 error，水位不推进 |
| 模型看到 artifact/多模态引用后编造 id | prompt 明确禁止猜测 id，工具缺失返回 JSON error；测试工具错误继续路径 |
| `api_format` 未从 `RealmContext` 暴露 | 读取 `getattr(ctx, "api_format", None)`；图片传输按模型类型推断，显式 `AgentSpec.images` 配置继续继承；不修改核心契约 |
| 仅安装 `liorium-memory` 时导入 `LioriumAgent` 失败 | `liorium.agent` / `OutputStore` 在启用维护且运行时懒导入，disabled 启动路径不导入；错误信息指向安装/配置问题 |

## 12. 实施顺序

1. 在 `tools.py` 扩展 `ArayaToolContext.artifacts`，加入 `artifact` 工具，并更新 `araya_read_file` / `araya_list_tree` 与异常 JSON 边界。
2. 新增 `agent.py`：`ArayaToolRealm`（工具、只读 `/memories` 挂载）、`run_araya_agent`、临时 `LioriumAgent` 装配、事件收集、错误映射、超时/取消清理。
3. 重写 `loop.py` 为错误类型/常量/兼容 `run_tool_loop`，移除直接 LangChain 消息循环。
4. 修改 `runner.py` 接入 `run_araya_agent`，传入共享 `artifacts` / 模型工厂 / `images`，保留运行日志、水位和取消语义。
5. 更新 `prompt.py` 与 `__init__.py` 导出。
6. 更新 `araya_helpers.py` 与 Araya 测试，补齐 Artifact、多模态、取消、共享 store、工具错误和兼容入口测试。
7. 更新 `docs/API.md`、`docs/MEMORY.md`，执行第 10 节验证命令。
