# Liorium 扩展指南

Liorium 只有**一个**能力扩展机制：realm。中间件、调度参数、模型工厂、工具都是围绕它
的固定插槽。本文按「写什么 → 放哪里 → 有什么约束」组织，每个示例都能跑。

```mermaid
graph TD
    host["调用方（你的应用）"]
    agent["LioriumAgent"]
    host -->|"push(bucket, flags) / stream()"| agent
    host -->|"model_factory(label)"| agent
    agent --> chain["中间件链"]
    chain --> base["基座（顺序固定）<br/>context_merge → mm_bridge → tool_repair → compact → model_retry"]
    chain --> rmw["realm 中间件（只能加在外层）"]
    agent --> realms["RealmManager"]
    realms --> realm["Realm<br/>tools() / mounts() / 状态 / prompt_fragment()"]
    realm --> tools["工具（LangChain BaseTool）"]
    realm --> vfs["VFS 挂载（VfsMount）"]
    realm --> state["JsonStateStore"]
    realm --> kit["写作 API（liorium.realm_base）<br/>@realm_tool / save() / on_start"]
```

| 想加的东西 | 放在哪 | 关键约束 |
|---|---|---|
| 一种能力（读写外部系统、带自己的工具/数据） | `Realm` 子类 | 优先 `from liorium.realm_base import BaseRealm`（只依赖 core + vfs，不背 langchain）；也可以 import `liorium.agent`（re-export 同一批名字）；能力包之间互不依赖 |
| 请求/响应级的横切逻辑 | `Realm.middleware()` 返回的 `AgentMiddleware` | 只能追加在基座**外层**；顺序不可重排 |
| 何时投递 / 能不能被抢 / 满了丢不丢 | `push(bucket=..., flags=...)` | 库只保证**同一个 Agent** 内串行（单执行位）；跨 Agent 并发由调用方 semaphore 包住 |
| 模型实例的构造与缓存 | `model_factory` | `(label) -> BaseChatModel`；实例不进 spec |
| 新工具 | `Realm.tools()` 返回 `@tool` | 名字全局唯一；输出会被 `OutputStore` 包装 |
| 主动通知宿主 / 叫停回合 | `ctx.emit` / `ctx.push` / `ctx.interrupt` | `emit` 不开回合；`push` 默认 `environment` 不开回合，显式 `major` 才开；没有宿主时后两者抛 `RealmError`；**tree 级实例禁用**（绑根 Agent） |
| tree 工具感知调用者 | `current_caller()`（`liorium.realm_base`） | 每个回合 / 宿主消息绑定；给 `agent_id` / `vfs` / `inbox_dir` / `artifacts` / `turn` |
| 回合/模型/工具的观测 | `BaseRealm` 的六个 `on_*` 钩子 | **只读**：进入声明序、退出反序，无 `nxt()`、无返回值、抛异常只记日志；不许改写请求 |
| 外部事件/命令直接给 realm | `agent.send_to_realm(...)` + `on_message()` | 立即执行、等结果；不进模型、不排队；handler 里别调维护操作（会互锁） |
| 外部通道（微信 / Web / 小游戏渲染…） | `Frontend`（`liorium.frontend`）+ `pool.json` | **不在 Agent 内部**：1 个实例 = 1 条会话；不拥有 Agent；见 §8 |

---

## 1. 写一个自定义 Realm

一个 realm = **工具 + VFS 挂载 + 状态 + `prompt_fragment()`**。下面是最小可运行版本
（天气查询：只读 `weather://` 挂载 + 一个工具 + 计数状态 + dirty 刷新）：

```python
# custom_realm.py
import asyncio
from pathlib import Path
from typing import Any, Iterator, Sequence

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import tool

from liorium.agent import AgentSpec, BaseRealm, Limits, RealmSpec, LioriumAgent
from liorium.core.types import Text
from liorium.vfs import VirtualFileSystem, VfsMount, VfsNode


class EchoModel(BaseChatModel):
    """离线假模型（真实场景换成你的 ChatModel）。"""

    @property
    def _llm_type(self) -> str:
        return "liorium-echo"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "EchoModel":
        return self

    def _reply(self, messages: Sequence[BaseMessage]) -> str:
        last = next((m for m in reversed(messages) if m.type == "human"), None)
        return f"收到：{last.content}" if last is not None else "收到。"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content=self._reply(messages)))]
        )

    def _stream(self, messages, stop=None, run_manager=None, **kwargs) -> Iterator[ChatGenerationChunk]:
        text = self._reply(messages)
        for i in range(0, len(text), 4):
            yield ChatGenerationChunk(message=AIMessageChunk(content=text[i : i + 4]))


class WeatherRealm(BaseRealm):
    """最小可用 realm：只读挂载 + 一个工具 + 计数状态 + dirty 刷新。"""

    id = "weather"
    requires: list[str] = []
    state_scope = "agent"          # "agent" 跨对话保留；"conversation" 按 thread 分桶

    def __init__(self, spec: Any = None) -> None:
        self.config = dict(getattr(spec, "config", {}) or {})
        self.rows = {"beijing": "晴 26C", "shanghai": "小雨 21C"}
        self.queries = 0
        self._vfs: VirtualFileSystem | None = None
        self._tools: list[Any] | None = None
        self._dirty = False

    # -- 生命周期 -------------------------------------------------------
    async def start(self, ctx) -> None:
        self._vfs = self._build_vfs()
        # realm 状态：可 JSON 化，落在 <inbox>/realm_state/weather.json
        await ctx.state.update_many({"rows": len(self.rows), "queries": self.queries})

    async def stop(self, ctx) -> None:
        self._vfs = None
        self._tools = None

    # -- 四件套 ---------------------------------------------------------
    def mounts(self) -> dict[str, VfsMount]:
        assert self._vfs is not None
        return {
            "/weather": VfsMount(
                prefix="/weather", vfs=self._vfs, readonly=True, description="weather"
            )
        }

    def prompt_fragment(self) -> str:
        return (
            "天气（`weather://`，只读）：`read weather://<city>` 查当前天气；"
            "需要结构化结果时用 `weather_lookup`。"
        )

    def tools(self) -> list[Any]:
        if self._tools is None:
            realm = self

            @tool
            async def weather_lookup(city: str) -> str:
                """查一个城市的当前天气。"""
                realm.queries += 1
                return realm.rows.get(city.strip().lower(), f"没有 {city} 的数据")

            self._tools = [weather_lookup]
        return list(self._tools)

    def middleware(self) -> list[Any]:
        return []

    # -- v1.1 可选钩子：真相源变了 --------------------------------------
    def dirty(self) -> bool:
        return self._dirty

    def mark_dirty(self, flag: bool = True) -> None:
        self._dirty = bool(flag)

    def clear_dirty(self) -> None:
        self._dirty = False

    async def refresh(self) -> None:
        """重连 / 重建投影（在重挂载之前执行）。"""
        self._vfs = self._build_vfs()

    # -- 内部 -----------------------------------------------------------
    def _build_vfs(self) -> VirtualFileSystem:
        fs = VirtualFileSystem(owner_id="weather")
        for city, report in self.rows.items():
            fs.root.add_child(VfsNode(name=city, content=Text(report), writable=False))
        return fs


def make_realm(spec: Any) -> WeatherRealm:
    return WeatherRealm(spec)


async def main() -> None:
    inbox = Path(".liorium-custom-realm")
    inbox.mkdir(exist_ok=True)
    (inbox / "AGENT.md").write_text("你是天气助手。", encoding="utf-8")

    agent = LioriumAgent(
        spec=AgentSpec(
            id="weather-demo",
            inbox_dir=inbox,
            model="local::echo",
            prompt_sources=("AGENT.md",),
            realms=[RealmSpec(id="weather", config={"unit": "c"})],
            limits=Limits(context_window=0, max_turns=4),
        ),
        model_factory=lambda label: EchoModel(),
        realm_factories={"weather": make_realm},
    )
    await agent.start()
    try:
        print("工具:", [tool.name for tool in agent.tools])
        print("挂载:", await agent.vfs.read_text("/weather/beijing"))
        print("状态文件:", (inbox / "realm_state" / "weather.json").is_file())
        print("realm:", [(r.id, r.state, r.mounts) for r in agent.status().realms])

        stream = agent.stream(ids=["weather-check"])
        iterator = stream.__aiter__()
        agent.push("北京天气如何", id="weather-check")
        async for _event in iterator:
            if _event.type in ("done", "interrupted", "error"):
                break
        await stream.aclose()

        # 宿主知道真相源变了：主动刷新（不必等下一个回合边界）
        realm = agent.realms.record("weather").instance
        realm.mark_dirty()
        print("刷新:", await agent.refresh_realms(force=False))
        print("epoch:", agent.epoch.value)
    finally:
        await agent.close()


asyncio.run(main())
```

注册方式：`AgentSpec.realms=[RealmSpec(...)]` + `realm_factories={"<id>": 工厂}`。
工厂签名是 `(RealmSpec) -> Realm`，类的 `__init__(self, spec=None)` 正好能直接当工厂用。

### 1.1 Realm 契约

| 成员 | 必须 | 语义 |
|---|---|---|
| `id` | 是 | 必须等于 `RealmSpec.id`（不一致 `RealmError`） |
| `requires` | 否 | 依赖的 realm id；`RealmManager` 拓扑排序，成环/缺依赖 `RealmDependencyError` |
| `state_scope` | 否 | `"agent"`（默认，跨对话）或 `"conversation"`（按 thread 分桶，`reset_dialog()` 清空）；其它值 `RealmError` |
| `instance_scope` | 否 | `"agent"`（默认：每个 Agent 一份、状态在各自 inbox；挂载只进自己的 VFS）或 `"tree"`（整棵树一份实例、一个状态文件；挂载下发到每棵树，子 Agent 只借工具）；见 [design/realm-scope.md](design/realm-scope.md) |
| `tools()` | 否 | 返回 LangChain 工具；默认实现收集 `@realm_tool` 方法（§1.3）；同名工具与别的 realm/基座冲突 ⇒ **整个装配报 `ToolNameConflictError`** |
| `mounts()` | 否 | 返回 `dict[prefix, VfsMount]`；非 `VfsMount` 抛 `RealmError`；挂载冲突会回滚已挂的部分 |
| `prompt_fragment()` | 否 | 进 system prompt 的「realm 片段」段（按启动顺序，`<!-- realm:<id> -->` 包裹） |
| `middleware()` | 否 | 追加到基座**外层**的中间件（顺序不可重排） |
| `start(ctx)` / `stop(ctx)` | 否 | 默认实现挂 `self.ctx` 并调 `on_start()` / `on_stop()`；起不来 ⇒ 该 realm 标 `failed`，撤工具与挂载，其它 realm 照常（降级但可用） |
| `dirty()` / `mark_dirty()` / `clear_dirty()` / `async refresh()` | 否 | v1.1 运行期刷新；Agent 在回合边界（或 `refresh_realms()`）统一处理 |
| `skills()` | 否 | 预载进 prompt「技能清单」段的条目 |
| `context_every` / `context_first` / `context_origins` | 否 | 第五拍节奏（§1.4）：每 N 回合问一次 / 第 1 回合先问 / 只对哪些 `origin` 计时 |
| `context_items(turn)` | 否 | 第五拍：返回 `None` / `str` / `ContextItem` / 序列；返回空**不消费周期** |
| `on_turn_start(turn)` / `on_turn_end(turn, outcome)` | 否 | 回合级**只读**通知（2026-11-14，§1.5）；`on_turn_end` 在终态帧**之前**，取消路径不保证 |
| `on_model_start(call)` / `on_model_end(call, outcome)` | 否 | 每次模型调用前后的只读通知；失败也调 `on_model_end` |
| `on_tool_start(call)` / `on_tool_end(call, outcome)` | 否 | 每次工具执行前后的只读通知；工具抛异常也调 `on_tool_end(ok=False)` |

### 1.2 `RealmContext` 能拿到什么

| 成员 | 用途 |
|---|---|
| `ctx.vfs` | 本 Agent 的 `VirtualFileSystem`（读别的挂载点、做投影）；**tree 级禁用**（ctx 绑根 Agent），改用 `current_caller().vfs` |
| `ctx.state` | `JsonStateStore`：`async get/set/delete/all/update_many`，同步 `load()/flush()`；值必须可 JSON 化 |
| `ctx.config` | `RealmSpec.config` 的副本（已校验可指纹化）；`ctx.params` 是只读别名 |
| `ctx.inbox_dir` | Agent 根目录（能力包用它定位 `<inbox>/memory`、`<inbox>/skill.d`） |
| `ctx.workspace_root` | 裸路径基准（`AgentSpec.effective_workspace_root`），可能与 `inbox_dir` 不同 |
| `ctx.artifacts` | `ArtifactStore` 端口（Agent 的 `OutputStore`）；工具长输出回读用 |
| `ctx.agent_spec` | 装配进 Agent 时的 `AgentSpec`（只读；`core` realm 用它读 `toolsets`） |
| `ctx.conversation_id` | `state_scope="conversation"` 的分桶键 |
| `ctx.spawn(coro, name=...)` | **唯一**允许的后台任务入口；`stop()` 时统一取消 |
| `ctx.inject(text, source=..., meta=...)` | 推一条 Context 到下一个安全点（同步、永不打断）；与第五拍的"拉"共用同一条管道 |
| `ctx.emit(name, data=None)` | 往事件流推一帧 `realm`（2026-11-14）：不开回合、非终态；**没装进 Agent 时是空操作** |
| `ctx.push(text, bucket="environment", ...)` | 投入站条目（复用 `Agent.push`）：默认 `ENVIRONMENT` 永不开回合，显式 `"major"` 才开；返回条目 id |
| `ctx.interrupt(reason="realm")` | 叫停当前回合；从工具里调用会连带取消工具自身 |
| `ctx.turn` | 当前回合 `TurnInfo`；没有回合为 `None` |
| `ctx.model` | 宿主的 aux 模型（compact 工厂：不思考、无工具），**每次访问新建**、归工厂关；独立使用时为 `None`（2026-11-14） |
| `ctx.agent_id` / `ctx.realm_id` / `ctx.log` | 标识与 logger |

**tree 级实例的 ctx**（`instance_scope="tree"`）：`vfs` / `host`（emit / push / interrupt /
turn）/ `inject*` 一律抛 `RealmError` —— 它们绑的是根 Agent，工具服务整棵树。按调用者
做事用 `current_caller()`：

```python
from liorium.realm_base import current_caller

@realm_tool
def where(self) -> str:
    caller = current_caller()      # 正在执行这个工具的 Agent（父 / 某个子代理）
    return f"{caller.agent_id} → {caller.vfs.owner_id}"
```

`TurnWorker` 每回合、`RealmManager.send()` 每条消息绑定调用者；不在回合里直接调 tree 工具
⇒ `RealmError`（不回落根 Agent）。树级资产（`ctx.state` / `ctx.spawn` / `ctx.model` /
`ctx.inbox_dir`）仍是**树级**语义。

### 1.3 写作 API：把脚手架删掉（2026-11-07）

`liorium-realm-base` 提供一套可选糖，**只减样板、不改语义**：

| 糖 | 省掉什么 |
|---|---|
| `BaseRealm.__init__(spec)` | 手写 `__init__` 解析 `config`；类本身就能当 `(spec) -> Realm` 工厂 |
| `on_start()` / `on_stop()` | 手写 `start/stop` 只为存 `ctx` |
| `self.state` / `await self.save(**values)` | 每次 `ctx.state.set(...)` 之后还要记得 `flush()` |
| `@realm_tool` + 默认 `tools()` | 手写 `tools()` 里那一串 `@tool` 闭包 |

同一个 WeatherRealm，用糖之后（业务代码 20 行，没有空方法）：

```python
from liorium.realm_base import BaseRealm, realm_tool
from liorium.vfs import VfsMount, VirtualFileSystem


class WeatherRealm(BaseRealm):
    id = "weather"

    async def on_start(self) -> None:
        self.rows = await self.state.get("rows", {"beijing": "晴 26C"})

    @realm_tool
    async def weather_lookup(self, city: str) -> str:
        """查一个城市的当前天气。"""
        return self.rows.get(city.strip().lower(), f"没有 {city} 的数据")

    def prompt_fragment(self) -> str:
        return "天气（`weather://`，只读）：用 `weather_lookup` 查当前天气。"

    def mounts(self):
        fs = VirtualFileSystem(owner_id="weather")
        return {"/weather": VfsMount(prefix="/weather", vfs=fs, readonly=True)}
```

边界与约定：

- `@realm_tool` 只打标记；`tools()` 默认实现按**类定义顺序**收集，子类覆盖父类同名方法只留子类那份。
  **自己重写 `tools()` 就完全绕过糖**，老 realm 零改动；
- 工具名默认取方法名、描述默认取 docstring；要指定就 `@realm_tool(name=..., description=..., return_direct=True)`
  （其余关键字原样转给 `langchain_core.tools.tool`）；
- `save()` 一定 `flush()` —— 这是它存在的主要理由（`JsonStateStore.set` 只标 dirty，不 flush 等于没存）；
- **内存态不等于状态**：构造时算出来的 `self.items` 之类，重启后没人给你重算。要么每次改动就
  `save()`，并在 `on_start()` 里读回；要么像 `SubagentRealm` 那样把大正文放文件、名册放 state
  （见 [`design/subagent-state.md`](design/subagent-state.md)）；
- 糖要在 `tools()` 里构建工具，所以需要 `langchain-core`：装 `liorium-realm-base[tools]`
  （`liorium-agent` 已经带了）。**只做挂载/状态的 realm 不必装**，`import liorium.realm_base` 不碰 langchain；
- 不用糖也完全合法：`Realm` 是鸭子类型协议，`liorium-memory/skills/mcp` 三个 realm 就是自己实现的。

### 1.4 第五拍：按回合节奏注入 Context（2026-11-07）

四件套描述"这个能力提供什么"，只在装配/刷新时读一次。第五拍补的是运行期：
realm 每 N 个回合说一句"现在有这些事"。框架管**什么时候**，realm 只管**是什么**。

```python
from liorium.realm_base import BaseRealm, TurnInfo, realm_tool


class TodoRealm(BaseRealm):
    id = "todo"
    state_scope = "agent"
    context_every = 50      # 每 50 个回合给一次机会（0 = 不参与）
    context_first = True    # 第 1 回合先问一次，再进入 50 的节奏

    def context_items(self, turn: TurnInfo):
        pending = [item for item in self.items if item["state"] in ("pending", "processing")]
        if not pending:
            return None     # ← 返回空 = 不消费周期：下一回合继续问
        body = "\n".join(f"- [{item['state']}] {item['text']}" for item in pending)
        return f"待办提醒：\n{body}\n\n请按进度用 `todo` 更新状态。"
```

| 规则 | 行为 |
|---|---|
| `context_every = 0` | 一次都不问（默认；现有能力包零成本） |
| 计时 | 每个 origin 匹配的回合 `due -= 1`；归零那一回合调用 |
| 返回空 | 不消费周期 —— 清单空着不浪费额度，内容一出现立刻注入 |
| 返回非空 | 相位重置为 N 并写进 realm 自己的 state（保留键 `__context_due__`）⇒ 跨重启保留 |
| 落点 | 安全点物化成独立 `<context source="realm:<id>">` user 消息；前面的历史前缀照常命中缓存 |
| 参数 | `RealmSpec.config["context_every"]` / `["context_first"]` 覆盖类属性 |

三条必须知道的坑：

1. **必须廉价**：`context_items()` 在持有执行位时执行，只读内存/状态；检索、网络、LLM
   一律放 `ctx.spawn(...)` + `ctx.inject(...)`（推送侧，永不打断）；
2. **返回空 ≠ 出错**：空字符串 / 空列表 / `None` 都表示"这回合没内容"，不要让框架跳过整个周期；
3. **一个节奏一个 realm**：要「待办每 50 轮 + 日程每 10 轮」就拆成两个 realm（与 C2 一致），
   不在 API 里塞 `schedules=[...]`。

现成例子见 [`liorium-todo-realm`](../packages/liorium-todo-realm/README.md)：`context_every=50`、
只在有 `pending`/`processing` 时提醒、注入正文里带"按状态更新"的行为约束。

### 1.5 第六拍：推送事件 + 只读钩子（2026-11-14）

前五拍都是「框架问你」——装配时读四件套、按节奏问 `context_items()`。
第六拍给 realm 两个**主动**出口，再加上一圈**只能看不能改**的观测钩子。

#### 主动出口（写）

`RealmContext` 多了四个成员，realm 因此能在回合之外说话：

| 成员 | 作用 | 语义 |
|---|---|---|
| `ctx.emit(name, data=None)` | 往事件流里塞一帧 `realm` | 非终止帧，**不开回合**、不改历史；没有宿主时静默 no-op（广播没人听） |
| `ctx.push(text, *, bucket="environment", origin=None, timeout=None)` | 复用 `Agent.push` 投递一段消息 | 默认 `environment`：排队到下一个安全点，不打断；显式 `bucket="major"` 才**开一个新回合**；id 自动生成为 `realm:<id>:<n>` |
| `ctx.interrupt(reason="realm")` | 打断当前回合 | 同步生效，事件流里落 `interrupted(reason="realm")`；没有回合时返回 `False` |
| `ctx.turn` | 当前 `TurnInfo` 或 `None` | 空闲时为 `None`；在钩子里等于正在跑的回合 |

```python
from liorium.realm_base import BaseRealm, HookOutcome, ModelCall, ToolCall, TurnInfo, TurnOutcome


class TodoRealm(BaseRealm):
    id = "todo"
    state_scope = "agent"

    async def _persist(self) -> None:
        await self.save(items=self._items)      # 先落盘（save() 内部 flush）
        # 再广播：前端只关心"变没变"，不该为此开一个回合
        self.ctx.emit("todo.changed", {"ids": [item["id"] for item in self._items]})

    async def on_turn_start(self, turn: TurnInfo) -> None:
        self._failures = 0

    async def on_model_start(self, call: ModelCall) -> None:
        self._calls = call.index                 # 只读快照，拿不到请求对象

    async def on_tool_end(self, call: ToolCall, outcome: HookOutcome) -> None:
        if not outcome.ok:
            self._failures += 1
            self.ctx.emit("todo.tool_failed", {"tool": call.name, "error": outcome.error})
```

`ctx.push` 与 `ctx.interrupt` 会**改变 Agent 的行为**，所以没有宿主时抛 `RealmError`；
`ctx.emit` 只是广播，没宿主就当没人听（故意不对称：一侧是通知，一侧是副作用）。

两条容易踩的时序事实：`realm` 帧**只保证非终态且在 `done` 之前**，与 `tool_start` /
`tool_result` 的相对顺序**不保证**（emit 直接 `hub.put_nowait`，工具帧来自事件翻译器，
两条路径独立调度，实测能排到 `tool_start` 前面）；`ctx.push` 的默认 bucket 要等下一个
安全点，**别在工具里 push 完就期待本回合能看见**。

#### 只读钩子（看）

六个钩子，全是 `async def`、默认空实现、**只能观察**：

| 钩子 | 时机 | 参数 |
|---|---|---|
| `on_turn_start(turn)` | 回合开始、输入帧之后 | `TurnInfo(index, turn_id, origin)` |
| `on_turn_end(turn, outcome)` | 回合结束、**终止帧之前** | `TurnOutcome(kind, error, elapsed_ms)` |
| `on_model_start(call)` | 每次模型请求前 | `ModelCall(turn, model, messages, index)` |
| `on_model_end(call, outcome)` | 模型响应后 | 同上 + `HookOutcome(ok, error, elapsed_ms)` |
| `on_tool_start(call)` | 每个工具执行前 | `ToolCall(turn, name, args, call_id)` |
| `on_tool_end(call, outcome)` | 工具执行后 | 同上 + `HookOutcome`；工具报错时 `ok=False`（连 `wrap_tools` 吞掉的错误也认得出） |

顺序契约：

1. **进入**按 realm 声明序、**退出**反序（`on_turn_start` → … → `on_turn_end` 也是反序）；
   同一 realm 内部模型/工具钩子成对包裹，像洋葱；
2. 同一 realm 的 `middleware()` 在**外**、钩子适配器紧随其后；多个 realm 依次排在外层；
3. `on_turn_end` 在终止帧**之前**跑 ⇒ 它 `emit` 的 `realm` 帧一定排在 `done` 前面；
4. 取消路径（`interrupt` / `close`）**不**触发 `on_turn_end`（回合没正常收尾）；
5. 钩子里抛异常只记日志，**不影响**本回合任何行为；
6. 没覆写任何模型/工具钩子的 realm 不装适配器，静默 realm 零成本。

#### 为什么钩子不给 `nxt()`

realm **不允许改写模型请求**。这不是约定，是机制上的保证：

- 钩子拿不到 `ModelRequest` / 工具请求对象，也拿不到 return 通道 —— `ModelCall.messages`
  是不可变 `tuple` 快照，`ToolCall.args` 是 `MappingProxyType`，想改只会 `TypeError`；
- 没有 `nxt()`、没有返回值、没有短路/拒绝工具/替换响应的入口；
- 想影响下一回合？用**写**出口：`ctx.inject(...)`（内容进 Context）、`ctx.push(...)`
  （投递消息）、工具里 `apply()` 改状态、或 `reset_dialog()`。请求拼装始终只有一条路径。

要真做请求级横切（改 system prompt、改工具列表），那是
[`Realm.middleware()`](#2-写一个-middleware) 的事：显式、可审查、只能挂外层。

### 1.6 第七拍：宿主向 realm 发消息（2026-11-14）

前六拍的方向都是「realm 说话、宿主听」。第七拍反过来：**外部主程序（GUI / webhook / cron）
把一条消息直接交给某个 realm**，不经过模型、不等回合、立刻拿结果。

```python
reply = await agent.send_to_realm("todo", "todo.add", {"text": "写 demo"})
# → "已添加 t1 [pending] 写 demo"
```

realm 侧就一个方法（`BaseRealm.on_message`，可 sync 可 async）：

```python
from liorium.realm_base import BaseRealm, RealmMessage


class TodoRealm(BaseRealm):
    id = "todo"

    async def on_message(self, message: RealmMessage) -> str:
        verb = message.name.rsplit(".", 1)[-1]      # "todo.add" → "add"
        if verb == "add":
            self._items.append({"text": message.data["text"]})
            await self.save(items=self._items)
            self.ctx.emit("todo.changed", {"ids": [i["id"] for i in self._items]})
            return f"已添加：{message.data['text']}"
        raise RealmError(f"不认识消息 {message.name!r}")
```

| 成员 | 语义 |
|---|---|
| `RealmMessage.realm_id` / `.name` / `.data` / `.origin` | 目标 realm、消息名（约定 `<领域>.<动作>`）、载荷**副本**、来源（`"host"` / `"webui"` / …） |
| `agent.send_to_realm(realm_id, name, data=None, *, origin="host", timeout=None)` | 唯一公共入口；返回 handler 的返回值 |
| `BaseRealm.on_message(message)` | 落点；**默认抛 `RealmError`**（"不接受消息"），不会静默丢弃 |

规则（写进契约）：

1. **立即执行**：在调用方的 task 里直接跑，与正在跑的回合**并发**，不等它结束；
   所以 handler 必须廉价 —— 慢活放 `ctx.spawn(...)`；
2. **等结果**：`await` 拿 handler 的返回值；纯事件通知返回 `None` 即可；
3. **同 realm 串行**：`RealmRecord.send_lock` 让消息彼此排队，`stop` / `restart` 也会等
   手上那条消息跑完；树级 realm 的锁是**全树共用**的（record 就是根的那条）；
4. **状态不对就报错**（不静默）：未装配 `RealmNotFoundError`；停用 / 启动失败 `RealmError`；
   agent 未 `start` / 已 `close` `TurnError`；handler 抛的异常**原样上抛**；`timeout` 到期
   `RealmError`；
5. **不进事件流**：不新增事件类型、不自动发帧；想广播就让 handler 自己 `ctx.emit(...)`
   （那会落成 `realm` 帧，和第六拍同一条管道）；
6. **树级 realm 落在树根**：子 Agent 上发送也由根的那份实例处理；它的 `ctx.vfs` /
   `ctx.emit` / `ctx.push` 因此是**禁用**的（绑定在根 Agent 上）—— 要按调用者做事，
   用 `current_caller()`（那里会绑定发消息的那个 Agent）；
7. **不许互锁**：handler 里调 `refresh_realms` / `set_realm_enabled` / `reset_dialog` /
   `close` 会抛 `TurnError`（那些操作要维护队列，而消息正持着 realm 锁）；也不要向同一个
   realm 递归 `send_to_realm`。

怎么选（都是"让 realm 做点事"，区别在谁触发、谁等）：

| 想做的事 | 用哪个 |
|---|---|
| 外部程序让 realm 改数据 / 查数据，**立刻**要结果 | `agent.send_to_realm(...)`（本节） |
| 让模型知道一件事（下一个安全点可见） | `ctx.inject(...)`（realm 侧）/ `agent.inject(...)`（宿主侧） |
| 让 Agent 主动开口（开回合） | `agent.push(bucket="major")` |
| 让宿主 UI 立刻知道 realm 变了 | `ctx.emit(...)`（`realm` 帧） |

---

### 1.7 realm 自组装：`Config` 模型 + `ctx.model`（2026-11-14）

宿主不再替 realm 组装服务（"塞一个 store 进来"），而是 **realm 按自己的 `Config` 自组装**。
`Config` 是可选类属性：有它，`AgentProfile.load()` 就用它校验 `realms[].config` 并补默认值，
`RealmSpec.config` 里拿到的已经是规范化结果；没有它，`config` 原样透传。

```python
from pydantic import BaseModel, ConfigDict


class WeatherConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")   # 拼错的键要报错，不能静默忽略

    unit: str = "c"
    timeout: float = 10.0
    extraction: bool = True


class WeatherRealm(BaseRealm):
    id = "weather"
    Config = WeatherConfig

    async def on_start(self) -> None:
        config = WeatherConfig.model_validate(self.ctx.config)
        self.unit = config.unit
        self.extraction = config.extraction

    async def summarise(self, text: str) -> str:
        # ctx.model：宿主给的 aux 模型（compact 工厂：不思考、无工具）。
        # 需要时再取 —— 每次访问都是新实例，apply() 换模型后自然拿到新的；
        # 归工厂关，realm 不要缓存、不要关闭它。
        model = self.ctx.model
        if model is None or not self.extraction:
            return text                     # 没有 aux 模型 ⇒ 降级，不报错
        reply = await model.ainvoke(text)
        return str(getattr(reply, "content", reply))
```

写作规则：

- `Config` 必须是 `pydantic.BaseModel` 子类（不是的话 `ProfileSourceError`）；
- `ctx.config` 是 canonical 名字，`ctx.params` 只是只读别名（老代码零改动）；
- `ctx.model` 可能为 `None`（独立使用 realm、宿主没给 aux 工厂）：依赖模型的能力必须降级，
  不能假定它存在；
- 需要 embedding key 之类**不属于主 provider** 的凭据时，只能写在自己的 `Config` 里
  （realm 看不到 `ProviderRegistry`）；
- 服务在 `start()` 里建、在 `stop()` 里关：谁造谁关，和 `ChatModelPool` 同一条原则。

在 profile 里写出来就是：

```json
{
  "version": 1,
  "realms": [
    {"id": "weather", "source": "./weather_realm.py:WeatherRealm",
     "config": {"unit": "f", "extraction": false}}
  ]
}
```

`source` 是 `pkg.mod:Class` 或相对 profile 目录的 `./file.py:Class`；文件型 realm 按 mtime
缓存，改了会重新执行（**不要**指望相对 import：单文件必须自包含）。详见
[API §12](API.md) 与 [plans/2026-11-14-agent-profile.md](plans/2026-11-14-agent-profile.md)。

---

## 2. 写一个 Middleware

基座链的顺序由库固定（`runtime/middleware/__init__.py::BASE_ORDER`）：

```mermaid
graph LR
    rmw["realm 中间件<br/>（按声明序，最外层）"] --> cm["context_merge<br/>安全点物化 Context"]
    cm --> mm["mm_bridge<br/>artifact 引用还原成图片块"]
    mm --> tr["tool_repair<br/>不允许悬空 tool_call"]
    tr --> st["server_tools<br/>（有 specs 才装）"]
    st --> cp["compact<br/>保命压缩"]
    cp --> mr["model_retry<br/>最内层，只重放模型请求"]
```

规则（违反即破坏正确性前提）：

1. **realm 只能追加在外层**：`build_chain()` 把 `realm_middlewares` 放在最前面，
   任何"重排基座"的写法都没有入口；
2. `model_retry` 必须最内层（重试只该重放模型请求，不该重放工具与压缩）；
3. `tool_repair` 必须永远打开（否则一次中断就能让下一回合的请求非法）；
4. 中间件是普通的 `langchain.agents.middleware.AgentMiddleware`，可以持有自己的状态
   （realm 实例持有它，重建运行时不会丢）。

```python
# 接第 1 节的 WeatherRealm
from langchain.agents.middleware import AgentMiddleware


class CountMiddleware(AgentMiddleware):
    """统计本 Agent 的模型调用次数（只读，不改请求）。"""

    def __init__(self) -> None:
        super().__init__()
        self.model_calls = 0

    def before_model(self, state, runtime):
        self.model_calls += 1
        return None       # 返回 dict 才会写 state；这里只做观察


class WeatherRealmWithCounter(WeatherRealm):
    def __init__(self, spec=None) -> None:
        super().__init__(spec)
        self.counter = CountMiddleware()

    def middleware(self):
        return [self.counter]
```

把工厂换成 `WeatherRealmWithCounter` 后，`agent.realms.record("weather").instance.counter.model_calls`
就是本回合的模型调用次数。异步钩子（`abefore_model` / `awrap_model_call`）同样可用。

> 不要用中间件做「工具注册」「realm 装配」「并发上限」——那是 realm / 调度参数 /
> 调用方 semaphore 的职责。

---

## 3. 调度：bucket 与三个 flag

同一个 Agent 只有一个执行位（`TurnWorker` 串行）。轻重缓急用**入站条目**表达，而不是改 spec：
`bucket` 决定"何时投递"，`flags` 决定"能不能被抢 / 满了丢不丢"。

```python
from liorium.agent import Bucket, Flag

# 用户插话：现在就要说，允许在安全点切掉在途模型轮
agent.push("先回答我", id="user-42", bucket=Bucket.IMMEDIATE)

# CLI 的一行 / 子代理请求：等这句说完
agent.push("确认一下日程", id="reminder-7", bucket=Bucket.MAJOR)

# 多条环境信息该攒一攒：窗口到期后整批开一个回合（回合在跑就排队等它结束）
agent.push("两封新邮件", id="mail-batch", bucket=Bucket.BATCHED)

# 一次审计：别被 IMMEDIATE 打断（不挡 interrupt() / close()）
agent.push("跑完整检查", id="audit-1", flags=Flag.EXCLUSIVE)

# 后台高频状态：晚了就没意义，队列满了就直接丢
agent.push("在线人数 42", id="viewers", bucket=Bucket.ENVIRONMENT, timeout=10.0, flags=Flag.DROPPABLE)
```

| 参数 | 语义 |
|---|---|
| `bucket` | `IMMEDIATE`（立刻，可接管在途模型轮）/ `MAJOR`（等当前回合结束）/ `BATCHED`（合批窗口到期后开自己的回合）/ `ENVIRONMENT`（顺路带上、永不开回合；回合进行中还在安全点按 `env_interval` 至多每 30 秒投递一次）。**只有 `ENVIRONMENT` 不开回合**，桶之间没有优先级阶梯 |
| `Flag.EXCLUSIVE` | 本条开启的回合拒绝被 `IMMEDIATE` 抢占；不挡 `interrupt()` / `close()` |
| `Flag.DROPPABLE` | Inbox 深度 `>= QUEUE_MAX`（50）时立即丢弃，发 `input.dropped`（不抛异常） |
| `Flag.AUTO` | 运行时决定形态：idle 开回合、busy 直接注入当前回合的 context；只对 `MAJOR` 有意义，与 `IMMEDIATE` 互斥 |
| `timeout` | 消费截止时间（秒）：物化前到期即作废并发 `input.expired`，永不说过期内容 |

**跨 Agent 的并发不归库管**：同一时刻最多几个 Agent 在跑，是调用方的产品策略，
最典型的就是 `async with semaphore:` 包住"投递 + 消费到终态帧"的循环：

```python
semaphore = asyncio.Semaphore(2)

async def drain(agent, text, *, id):
    stream = agent.stream(ids=[id])
    iterator = stream.__aiter__()
    async with semaphore:
        agent.push(text, id=id)
        async for event in iterator:
            if event.type in ("done", "interrupted", "error"):
                break
    await stream.aclose()
```

调度语义、`IMMEDIATE` 四相位与安全点见 [`design/event-stream.md`](design/event-stream.md)；
执行位与删除清单见 [`design/scheduler.md`](design/scheduler.md)。

---

## 4. 写一个 model_factory

契约只有一条：`(label: str) -> BaseChatModel`。`label` 就是 `AgentSpec.model`，是**不透明**
字符串（例如 `"deepseek::chat"`），库只把它放进指纹和日志。

```python
from typing import Any


def make_chat_model(label: str) -> Any:
    provider, model = label.split("::", 1)
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(model=model, temperature=0.3)   # 端点 / key 由宿主环境提供
```

规则：

- **不要**把模型实例放进 `AgentSpec` / `RealmSpec.config`——spec 必须能被
  `fingerprint()` 序列化，实例会直接 `TypeError`；
- 同一个 label 可以复用实例（宿主自己缓存）；`apply()` 改 `model` 会重新调工厂；
- 工厂自己造的东西自己关：`LioriumAgent.close()` 会调 `model_factory.aclose()` 与
  `compact_model_factory.aclose()`（幂等，同一个对象只关一次）。用现成的
  `liorium.provider.ChatModelPool` 就不用自己写这份关闭逻辑（见 API §9.5）；
- 假模型必须实现 `bind_tools(tools, **kwargs)`（`create_agent` 建图时会调；不实现会
  `NotImplementedError`）；
- 不实现流式的模型也能用：`on_chat_model_end` 会补一条 `delta`（`runtime/stream.py`）。

---

## 5. 写一个工具并注册

工具是普通的 LangChain `BaseTool`，注册点只有一个：**某个 realm 的 `tools()`**。

```python
from langchain_core.tools import tool

from liorium.agent import BaseRealm


@tool
async def word_count(path: str) -> str:
    """统计一个文件的词数（示例工具）。"""
    from pathlib import Path

    text = Path(path).read_text(encoding="utf-8")
    return f"{len(text.split())} words"


class WordCountRealm(BaseRealm):
    id = "wordcount"
    requires: list[str] = []
    state_scope = "agent"

    def tools(self):
        return [word_count]

    def prompt_fragment(self) -> str:
        return "需要字数统计时用 `word_count`。"
```

装配：`realms=[RealmSpec(id="wordcount")]` + `realm_factories={"wordcount": WordCountRealm}`。

注意：

- **工具名必须全局唯一**（所有 realm 之间）：冲突 ⇒ `ToolNameConflictError`，
  不会静默跳过；
- `AgentSpec.toolsets["default"]` 只筛**核心工具**（由 `core` realm 读取，
  `build_core_tools(names=...)`），不会隐藏 realm 工具；未知核心工具名在装配时 `ValueError`；
- **`instance_scope` 要先想清楚**：默认 `"agent"` = 每个 Agent（含子代理）一份，状态落在
  各自 `inbox/realm_state/` 下，挂载只进自己的 VFS；持有全树唯一资源（全局库 / 外部连接）
  才用 `"tree"`（一份实例、一个状态文件，挂载下发到每棵树；`mounts()` 必须返回稳定 VFS，
  `ctx.vfs` / `ctx.host` / `ctx.inject*` 被禁用）—— 见
  [design/realm-scope.md](design/realm-scope.md)；
- 工具返回 `str` / `dict` / `list` 都可以：Agent 的包装层把长结果（超过
  `limits.max_tool_output_chars` 且含换行）存进 `OutputStore`，模型只看到摘要 +
  artifact 引用；工具抛异常会变成 `工具执行出错\n[完整输出: artifact://<id>]`；
- 需要多模态结果时返回 `{"kind": "multimodal_tool_result", "text": ..., "images": [...]}`
  （`read` 的图片路径就走这个协议，`mm_bridge` 负责还原）。

---

## 6. 常见坑

| 坑 | 现象 | 正确做法 |
|---|---|---|
| `RealmSpec.config` 里塞模型/回调/连接 | `SpecError: config 不可序列化` | 实例走工厂闭包（`realm_factories={"mcp": lambda spec: McpRealm(spec, client_factory=...)})` |
| 裸 `asyncio.create_task` | 架构守卫失败；任务在 `stop()` 后泄漏 | 一律 `ctx.spawn(coro)`（`RealmTaskScope` 是唯一白名单） |
| `mounts()` 返回 `dict[str, VfsNode]` | `RealmError: 返回了非 VfsMount` | 返回 `VfsMount(prefix=..., vfs=...)` 或 `VfsMount(prefix=..., node=...)` |
| 在 `child_provider` 里写 `async def` | `VfsError: child_provider 必须是同步函数` | 懒加载 provider 必须同步；异步内容放 `provider`（节点内容） |
| 用 `vfs.write()` 调 async `write_handler` | `VfsError: write_handler 是异步的，请使用 write_async` | 同步 handler 用 `write`；异步 handler 用 `write_async` |
| 在 VFS 里"顺便"建投影节点 | 重启即丢、`search` 读到幽灵数据 | 投影只由 realm 生成；realm 状态投影置 `should_be_included_in_search=False` |
| 用 `dirty()` 做重活 | 每个回合边界都会被调一次 | `dirty()` 只做廉价比对（mtime / revision）；重活在 `refresh()` |
| 期望 `apply()` 改 `id` / `inbox_dir` | `SpecError: 身份不可变` | 身份不进指纹；换身份 = 新建 Agent |
| 期望 `limits` 变化让 `CacheEpoch +1` | epoch 不动 | epoch 只看工具 schema + system prompt；这是记账，不是缓存失效信号 |
| 在 realm 里缓存全量投影 | 库变大后内存爆炸、外部写入看不到 | 用 `child_provider` / `children_provider` 懒加载（`liorium-memory` P0 的做法） |

## 7. 测试与调试

```powershell
# 单包测试
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider packages/liorium-agent/tests

# 架构守卫（依赖方向 / 禁词 / 命名空间包 / 裸 create_task）
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_architecture.py

# 真模型端到端（默认跳过；需要 OPENCODE_GO_KEY 等环境变量）
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider -m live
```

- 假模型与工作区夹具在 `tests/liorium_testkit.py`（`ScriptedChatModel`、`write_workspace`），
  跨包测试共用；pytest 根 `conftest.py` 负责路径注入；
- 打印 `agent.status()` 能看到每个 realm 的 `state` / `error` / `tools` / `mounts`，
  这是排查"能力装上了但没生效"的第一站；
- 日志走 `liorium.*` 命名空间：`liorium.core.log.configure(level="DEBUG")` 或环境变量
  `LIORIUM_LOG_LEVEL`。


## 8. 写一个 Frontend（外部通道）

Frontend 是**挂在一条会话上的附件**：把外部通道的收发翻译成 `Inbound` / `Outbound`。
它不拥有 Agent、不改 spec，因此可以和别的前端组合（例如“聊天天前端 + 只渲染
`create_game` realm 帧的 HTML 小游戏前端”）。完整契约见
[`design/frontend.md`](design/frontend.md)。

```python
# my_frontend.py
from pydantic import BaseModel
from liorium.frontend import FrontendBase, Inbound


class Config(BaseModel):
    account: str


class MyFrontend(FrontendBase):
    id = "mine"
    Config = Config

    async def on_start(self, handle):
        self.spawn(self._pump(handle))         # 异常自动写进 state/error
        self._inbound = handle                 # 外部通道的收消息回调里 await self._inbound.deliver(...)

    async def _pump(self, handle):
        async for msg in handle.outbound(kinds=("reply", "error", "notice"), max_chars=2000):
            await self._send(msg.text)         # 你自己的传输

    async def on_stop(self):
        return None
```

三种组合方式，都只是订阅过滤器：

```python
async for msg in handle.outbound(realms=("create_game",)):   # 只要某个 realm 的帧
async for msg in handle.outbound(kinds=("reply",)):          # 只要人话
async for event in handle.events():                          # 原始 14 类帧，自己处理
```

profile 里声明：

```jsonc
"frontends": [
  { "id": "mine", "source": "./my_frontend.py:MyFrontend", "config": { "account": "a" } }
]
```

工厂模式（共享客户端时用）：

```python
def make(spec):                      # spec = FrontendSpec(id, conversation, config)
    return MyFrontend(spec)
make.id = "mine"
make.Config = Config                 # 加载期校验，工厂只在启动期调用
```

约束：

- 共享资源（HTTP 客户端、长轮询）放在**前端包自己的模块级缓存**里，按引用计数启停；
  框架不提供缓存原语；
- 工厂每个会话必须返回**新实例**（池会检查实例重复）；
- 入站去重（游标 / message_id）是前端的责任；`deliver()` 只提供 Inbox 的“同 id 原位替换”；
- `handle.deliver()` 把所有附件写到磁盘 `<inbox_dir>/uploads/...`；图片以
  `agent://uploads/...` 传给 `push(images=...)`，由 `mm_bridge` 还原成多模态块，文本里留
  同一路径指针。Agent 启动时把 `uploads/` 投影到 VFS `/uploads`，跨重启仍可读；**非图片**
  （文件 / 音频 / 视频）文本里给绝对磁盘路径；
- 用 `agent.send_to_realm(...)` 的等价物（`handle.send_to_realm`）做“结构化输入直达 realm”，
  不要让所有输入都变成回合。

装配与启停由 `liorium.pool` 负责（`pool.json` → `AgentPool`），命令行外壳是
`liorium-gateway`。单测可以用假的 `ConversationHandle`（只需要 `events` / `outbound` /
`deliver` 三个方法），不需要起真 Agent。

### 8.1 HTTP 前端：挂到 gateway 的 `/f` 分发器（2026-11-24）

需要网页/WS 的前端**不要**自己起 uvicorn（会和 gateway 抢端口、reload 时重启监听）。
把 `APIRouter` 交给进程级挂载表，由 gateway 的固定分发器转进来：

```python
from fastapi import APIRouter
from liorium.frontend.http import get_registry


class MyFrontend(FrontendBase):
    id = "mine"

    async def on_start(self, handle):
        router = APIRouter()

        @router.get("/healthz")
        async def healthz():
            return {"status": "ok"}

        self._mount = await get_registry().mount_router(
            "/mine/alice", router, owner=f"mine:{handle.conversation}"
        )

    async def on_stop(self):
        await get_registry().unmount_owner(f"mine:{self.spec.conversation}")
```

- 对外地址是 `<分发器前缀><挂载前缀>`（gateway 的分发器前缀是 `/f`）；
  `get_registry().url_path(prefix)` 会帮你补上这一段；
- `mount_app` 会启动子应用自己的 lifespan，`unmount` 会等在途请求排空（默认 5s）后关闭；
- 挂载/卸载必须在 uvicorn 的 loop 上：宿主启动期调用 `bind_loop(loop)` 之后，其它线程里的
  调用会被 `run_coroutine_threadsafe` 投过去；
- 不要改根应用的路由表（启动期冻结），也不要 import gateway——只依赖
  `liorium.frontend.http`。参考实现：`liorium.avatar_interact.frontend`。
