# liorium-agent

Liorium Agent 运行时：一个 `LioriumAgent` 类 + realm 系统 + 固定顺序的基座中间件 +
单执行位调度 + checkpoint。Agent 之间只有三个正交维度的差别（身份 / 关系 / 权限），
生命周期收敛成 `start` / `close` / `push` / `stream` / `apply`（+ `reset_dialog`）。

## 职责

- **装配与热重载**：`AgentSpec`（可序列化）+ ports（实例覆盖）→ `apply()` 按部件指纹
  差量替换；失败保留旧部件（降级但可用）；
- **回合循环**：自持 `TurnWorker` + `Inbox` + `EventHub`（2026-11-12 起，`run()` 已删除）：
  `push()` 投递、`stream()` 观察（可多个、不回放）、`inject()` 永不打断；叫停 = `interrupt()`；
  事件共 14 种，每个回合以**恰好一条**终态帧（`done` / `interrupted` / `error`）收尾；
- **realm**：唯一扩展机制（工具 + VFS 挂载 + 状态 + `prompt_fragment()`）；契约与写作 API
  在 `liorium-realm-base`（本包依赖并 re-export），本包只负责装配：`requires` 拓扑排序、
  工具名冲突报错、起不来就 `failed` 降级；
- **第五拍**：`RealmManager.context_for_turn(TurnInfo)` 按 `context_every` / `context_first`
  问运行中的 realm；返回非空的排进 `ContextChannel`，在安全点物化成独立 `<context>` 消息
  （返回空不消费周期）；`ctx.inject()` 是 realm 自己的推送入口；
- **第六拍（2026-11-14）**：realm 主动出口 `ctx.emit`（非终态 `realm` 帧）/ `ctx.push`（默认
  `environment`，显式 `major` 才开回合）/ `ctx.interrupt` / `ctx.turn`，由 `realm/host.py` 的
  `RealmHostPort` 接到 hub / `Agent.push` / worker；另有六个只读钩子
  （`on_turn_*` / `on_model_*` / `on_tool_*`），由 `realm/hooks.py` 的
  `RealmHooksMiddleware` 逐 realm 适配，进入声明序、退出反序，**没有任何改写请求的通道**；
- **第七拍（2026-11-14）**：宿主 → realm 的 `send_to_realm()`（构造 `RealmMessage` →
  `RealmManager.send()` → `BaseRealm.on_message()`）：**立即执行、等返回值**，同 realm 由
  `RealmRecord.send_lock` 串行（`start`/`stop` 共用），状态不是 `running` 就抛 `RealmError`，
  树级 realm 落到根实例；`CURRENT_REALM_MESSAGE` 挡住 handler 里的维护操作（防互锁）；
- **回合边界 reconcile**：realm 自报 `dirty()` 就重挂载/重取工具/重建运行时；spec 变更走显式
  `apply()`（2026-11-08 删掉 `spec_provider()` 拉模式）；
- **中间件链**：`context_merge → mm_bridge → tool_repair → server_tools → compact →
  model_retry`，顺序由库固定，realm 只能加外层；
- **checkpoint**：`AsyncSqliteSaver`（默认 `<inbox>/checkpoint.db`，表结构冻结，
  能加载旧库继续对话）；realm 状态不放 checkpoint；
- **调度**：同一 Agent 内 `ExecSlot` 单执行位 + Inbox 的 bucket 队列（`IMMEDIATE` 先于
  `MAJOR`，同档 FIFO；`BATCHED` 合批窗口到期后开自己的回合，忙时排队；`ENVIRONMENT` 永不开
  回合，只在回合开始搭车、回合进行中按 `env_interval` 节流补投）；跨 Agent 的并发由调用方
  自己用 semaphore 包住"投递 + 消费"循环。

## 公开面

`from liorium.agent import ...`（都在 `liorium.agent.__all__`）：

| 分组 | 名字 |
|---|---|
| 装配 | `AgentSpec`、`RealmSpec`（`config`）、`Limits`、`BootSpec`；配置驱动的装配见 `liorium-profile` |
| 运行时 | `LioriumAgent`、`ContextChannel` |
| realm | `Realm`、`BaseRealm`、`RealmContext`、`TurnInfo`、`realm_tool`、`RealmManager`、`SubagentRealm` |
| 钩子 / 推送（第六拍） | `ModelCall`、`ToolCall`、`HookOutcome`、`TurnOutcome`、`RealmHost` |
| 宿主消息（第七拍） | `RealmMessage`（+ `LioriumAgent.send_to_realm`、`RealmManager.send`） |
| 事件流 | `EventHub`、`Subscription`、`Inbox`、`Entry`、`Bucket`、`Flag`、`BatchWindow` |
| 状态 | `AgentStatus`、`UsageSnapshot`、`UsageTotals`、`ApplyResult`、`CacheEpoch`、`RealmStatus` |

子模块导出（不在顶层 `__all__`）：`liorium.agent.realm.JsonStateStore`、
`RealmTaskScope`、`RealmRecord`、`RealmFactory`；`liorium.agent.runtime` 下的
`CheckpointStore`、`OutputStore`、`wrap_tools`、`build_chain` 等实现者接口。
完整签名见 [API](../../docs/API.md)。

## 最小示例

```python
import asyncio
from pathlib import Path

from liorium.agent import AgentSpec, Limits, LioriumAgent


def make_chat_model(label: str):
    from langchain_openai import ChatOpenAI

    _provider, model = label.split("::", 1)
    return ChatOpenAI(model=model, temperature=0.3)


async def main() -> None:
    inbox = Path("agents/main")
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "AGENT.md").write_text("你是 Liorium。", encoding="utf-8")

    agent = LioriumAgent(
        spec=AgentSpec(
            id="main",
            inbox_dir=inbox,
            model="deepseek::chat",
            prompt_sources=("AGENT.md",),
            limits=Limits(context_window=128_000, max_turns=200),
        ),
        model_factory=make_chat_model,
    )
    await agent.start()          # 不调模型
    try:
        stream = agent.stream(ids=["q1"])       # 先订阅（__aiter__ 才注册，不回放）
        iterator = stream.__aiter__()
        agent.push("今天出门要带伞吗？", id="q1")   # 同步投递，入队即返回
        async for event in iterator:
            print(event.to_dict())              # start / delta / tool_* / input / done
            if event.type in ("done", "interrupted", "error"):
                break
        await stream.aclose()
    finally:
        await agent.close()


asyncio.run(main())
```

离线跑（假模型）的完整版本见 [GUIDE](../../docs/GUIDE.md)。

入站语义按次给（`bucket` 决定"何时投递"，`flags` 决定"能不能被抢 / 满了丢不丢"）：

```python
from liorium.agent import Bucket, Flag

# 插话：现在就说；会在安全点接管在途模型轮（补非终态 round_aborted，turn_id 不变）
agent.push("先回答我", id="user-42", bucket=Bucket.IMMEDIATE)

# 独占：本条开启的回合拒绝被 IMMEDIATE 抢占（不挡 interrupt() / close()）
agent.push("跑完整检查", id="audit-1", flags=Flag.EXCLUSIVE)

# 环境快照：不开回合、顺路带上；10 秒没被消费就作废
agent.push("在线人数 42", id="viewers", bucket=Bucket.ENVIRONMENT, timeout=10.0)
```

`Bucket`：`IMMEDIATE` / `MAJOR` / `BATCHED` / `ENVIRONMENT`（只有 `ENVIRONMENT` 永不开回合：
`BATCHED` 在合批窗口到期后开自己的回合，忙时排队；`ENVIRONMENT` 在回合开始搭车，回合进行中
还能每 `env_interval`（默认 30 s）至多补投一次，物化成独立 `<context>` 消息）；
`Flag`：`AUTO` / `EXCLUSIVE` / `DROPPABLE`（`DROPPABLE` 在队列深度 ≥ `QUEUE_MAX=50` 时丢弃并
发 `input.dropped`）。完整语义、四相位表与 bucket 使用指南见
[`docs/design/event-stream.md`](../../docs/design/event-stream.md)。

## 多模态入站

`push(..., images=[], videos=[], audios=[])`、`Entry` 与 `ContextItem` 只携带 URI：图片落成
私有 `image_ref` 块，视频/音频落成 `video_ref` / `audio_ref` 块。`read` 的图片与音视频结果
分别返回 `image_refs` / `video_refs` / `audio_refs`，不内联 base64。`mm_bridge` 在每次模型
请求发出前读取 VFS 并解析成 provider 原生块，media bytes 不写入 checkpoint、OutputStore 或
事件帧；ToolMessage 需要额外消息时，该消息只存在于本次请求。

能力边界是显式的：Gemini 原生图片/视频/音频（优先 Files API，失败回退 inline）；OpenAI
Responses/Anthropic 图片走 Files API，OpenAI 音频（WAV/MP3）走 inline、不支持视频；
OpenAI 兼容网关（如 `glm-5.3-flash`）按 `/models` 的 `modalities.input` 判定，视频用
`{"type":"video_url","video_url":{"url":"data:<mime>;base64,..."}}`；音频无能力时降级为
显式文本。未知 provider 默认仅图片，不按模型名猜能力。

`AgentSpec.media` 按模态配置 `enabled`（关闭后引用仍保存但请求期替换为
`（图片/视频/音频输入已在配置中关闭）`）、`file_api`、`native`，图片另有 `detail`。
旧 `images` 字段已删除且加载报错。没有 Files API 或上传失败回退 inline 时受
`max_request_bytes` 请求体预算兜底；文件过期、删除、签名不符、格式不支持、超出预算或
provider 不支持时，保留原文本并插入明确替代提示，回合继续。

## 依赖方向

```mermaid
graph LR
    core["liorium-core"]
    vfs["liorium-vfs"]
    coretool["liorium-core-tool"]
    coretoolrealm["liorium-core-tool-realm"]
    realmbase["liorium-realm-base"]
    agent["liorium-agent"]
    memory["liorium-memory"]
    skills["liorium-skills"]
    mcp["liorium-mcp"]
    todo["liorium-todo-realm"]

    agent --> core
    agent --> vfs
    agent --> realmbase
    realmbase --> core
    realmbase --> vfs
    coretoolrealm --> coretool
    coretoolrealm --> realmbase
    agent -.->|extra core| coretoolrealm
    agent -.->|extra| memory
    agent -.->|extra| skills
    agent -.->|extra| mcp
    agent -.->|extra| todo
```

- 依赖 `liorium-core` / `liorium-vfs` / `liorium-realm-base` + `langchain` / `langgraph`；
  **不依赖 `liorium-core-tool`**（2026-11-08）：核心工具由 `liorium-core-tool-realm` 的
  `CoreToolRealm` 装配，`Agent._prepare_runtime()` 只做 `tools = realms.tools()`；
- `BaseRealm` / `RealmContext` / `JsonStateStore` / `@realm_tool` 的实体在
  `liorium-realm-base`（2026-11-07 搬出，只依赖 core + vfs，模块级不碰 langchain）；
  `from liorium.agent import BaseRealm` 仍可用，是同一个对象；
- realm 能力包是可选 extra（`[core]` / `[memory]` / `[skills]` / `[mcp]` / `[todo]`），`agent`
  **不**在导入期依赖它们；`liorium-todo-realm` 连 `liorium.agent` 都不 import；
- 能力包（含 `liorium-core-tool`）**可以** import `liorium.agent` 的 realm 契约；写 realm 时
  更推荐轻量的 `liorium.realm_base`（2026-11-06 起允许，2026-11-07 起有更轻的入口）；
  能力包之间仍然互不依赖，只借 `liorium.vfs` 的挂载面。

## 测试

```powershell
# 本包
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider packages/liorium-agent/tests

# 跨包契约（事件金样、架构守卫、reconcile、v1.1 集成）
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests
```

重点覆盖：事件流原生（`test_event_hub.py` 扇出/不回放、`test_inbox.py` bucket/替换/过期、
`test_worker.py` 四相位/终态帧、`test_buckets.py` Agent 级 bucket/flags）、
压缩（`test_compact_*.py`）、悬空 tool_call 修复（`test_tool_call_repair.py`）、
realm 装配与 conversation scope（`test_realm_manager.py` / `test_realm_v11.py`）、
checkpoint 兼容旧库（`test_checkpoint.py`）、子代理（`test_subagent_realm.py`）、
子代理状态持久化与重启续聊（`test_subagent_state.py`）。

## 子代理的状态

`SubagentRealm` 自己 `state_scope="agent"`、`instance_scope="tree"`，并把状态拆成两处
（详见 [design/subagent-state.md](../../docs/design/subagent-state.md)）：

```
<inbox>/realm_state/subagents.json                  # 名册：名称 / 工具集 / 状态 / 时间戳
<inbox>/subagents/<name>/TASK.md                    # 任务说明
<inbox>/subagents/<name>/output.md                  # 本次转录
<inbox>/subagents/<name>/finalResult.md             # 结论：finalResultTool 写（漏调时退化为 output）
<inbox>/subagents/<name>/checkpoint.db        # 子代理自己的对话
```

先写正文、后写名册；重开进程后名册与 `subagents://` 投影都会回来，上次在跑的标
`interrupted`，再次写 `subagents://<name>/input.md` 会接着它自己的 checkpoint 继续对话。

子代理的结论由它自己的 `SubagentResultRealm`（`finalResultTool`）写入：每个子代理一份
实例、绑定自己的 `ChildRecord`，调用即落盘并发 `finalResult` 事件；模型没调用时
`done` 退化为全文输出。
