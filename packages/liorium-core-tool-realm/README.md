# liorium-core-tool-realm

Liorium 的**核心工具能力包**：把 `liorium-core-tool` 里的核心工具
（`read` / `write` / `edit` / `search` / `find` / `execute` / `remove` / `job`）装成一个 realm。

两个包都保留，职责分开：

| 包 | 负责 |
|---|---|
| `liorium-core-tool` | 工具实现、`ToolRuntime`（路径解析 / VFS 读写 / 进程端口） |
| `liorium-core-tool-realm` | realm 外壳：装配进 Agent、工具子集、prompt 段、生命周期 |

**Agent 自己不添加任何工具**：工具全部来自用户装配的 realm。不装这个包，Agent 就是零工具；
装了它并写 `RealmSpec(id="core")`，模型才看得到核心工具。

## 用法

```python
from liorium.agent import AgentSpec, RealmSpec, LioriumAgent
from liorium.core_tool_realm import CoreToolRealm

spec = AgentSpec(
    id="demo",
    inbox_dir=inbox,
    model="provider::model",
    prompt_sources=("AGENT.md",),
    realms=(RealmSpec(id="core"),),          # ← 用户自己加
    toolsets={"default": ("read", "find")},  # ← 可选：只给两个工具
)

agent = LioriumAgent(
    spec=spec,
    model_factory=make_model,
    realm_factories={"core": CoreToolRealm},  # ← 用户自己注册工厂
)
```

CLI 里等价于 profile 的 `toolsets.default = ["read", "find"]`；profile 里删掉 core 条目则不装这个 realm。

## API

`from liorium.core_tool_realm import CORE_REALM_ID, CoreToolRealm`

| 名字 | 说明 |
|---|---|
| `CORE_REALM_ID` | `"core"`（realm id，装配时 `RealmSpec(id=...)` 与工厂键都用它） |
| `CoreToolRealm` | `BaseRealm` 子类；类属性 `id="core"`、`instance_scope="agent"`、`state_scope="agent"`、`context_every=0` |
| `DEFAULT_MAX_OUTPUT_CHARS` | `120`，与 `Limits.max_tool_output_chars` 一致 |

工具子集来源（先到先得）：

1. `RealmSpec.config["tools"]`（字符串或字符串序列；未知名字抛 `ValueError`，realm 标 `failed`）；
2. `AgentSpec.toolsets["default"]`；
3. 都没有 ⇒ 全部核心工具；`job` 自动附带 `wait_for_job`。

其它 `params`：`max_tool_output_chars`（默认 120）。运行时依赖由框架提供：
`RealmContext.vfs` / `workspace_root` / `artifacts` / `agent_spec` / `model_input_modalities` / `api_format`；
独立使用时可以在构造器里传 `CoreToolRealm(spec, artifacts=...)`。
`prompt_fragment()` 与 `read` 描述按当前模型可用模态动态生成：支持视频时说明
**视频理解系统（`stream://`）用于长视频和实时视频的预处理（分段、关键帧/拼图、音频分析等），
`read` 直接读取原始视频可能成本更高**；音频/图片可用时提示直接用 `read` 读取。
`job` 在子集里时挂 `/jobs`，终态按 `reminder` 调 `ctx.push`（`auto_major` → `Flag.AUTO`，
`environment` → 不开回合）。

## 实例作用域

`instance_scope="agent"`：本 realm 只有文档挂载和按需 `jobs://`、无外部连接，每个 Agent（含子代理）各建一份
是安全的。子代理因此可以用 `subagents://<name>/toolsets.md` 拿到不同的子集，
而父 Agent 仍可持有全部核心工具。

## 测试

```bash
git clone https://github.com/liwusen/liorium-framework.git
cd liorium-framework
.\.venv\Scripts\python.exe -m pytest -q packages/liorium-core-tool-realm
```
