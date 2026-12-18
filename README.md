<h1 align="center">Liorium</h1>

<p align="center">
  <b>面向持续运行与混合实时输入场景的嵌入式 Python Agent 框架</b>
</p>

<p align="center">
  <a href="https://github.com/liwusen/liorium-framework/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/liwusen/liorium-framework/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python ≥ 3.11" src="https://img.shields.io/badge/python-%E2%89%A5%203.11-3776AB?logo=python&logoColor=white">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-00A870"></a>
</p>

<p align="center">
  <a href="#特性">特性</a> ｜
  <a href="#快速开始">快速开始</a> ｜
  <a href="#核心架构">核心架构</a> ｜
  <a href="#内建能力与前端">内建能力与前端</a> ｜
  <a href="#文档">文档</a>
</p>

**Liorium** 是一个面向持续运行、混合实时输入场景的嵌入式 Python Agent 框架，适用于桌面伙伴、AI 主播、角色扮演与日常陪伴等应用。它以虚拟文件系统（VFS）与事件流为核心机制，既可以作为轻量后端嵌入桌面或图形应用，也可以通过自带的命令行与网关独立运行。

**简单来说，Liorium 是为虚拟角色打造的“AI 大脑”**——它让 AI 跳出“一问一答”的局限，能够感知环境变化、记住长期经历、定闹钟主动开口、动手执行代码，并同时在桌面、终端、微信或网页小窗口中与你互动。

## 特性

1. 👀 **能随时插话，也能默默留意环境**：支持在 AI 说话中途实时打断或插话；同时能把“正在听的歌”、“当前时间”等环境变化悄悄告诉 AI，不打断它正在做的事。
2. 🗂️ **像管理文件一样管理一切**：无论是读写记忆、修改待办清单、派发子代理任务，还是控制后台程序，AI 都用统一的“读、写、改、删文件”方式来完成，简单直观。
3. 🧠 **记得住事，还能把记忆连成网**：自带长期记忆系统，同时支持按字面关键词、按语义换个说法、以及顺着人物和事件的关系联想来找回记忆；写下新记忆时会在后台自动整理关联。
4. ⏰ **会自己定闹钟、按条件主动开口**：支持按指定时间、固定间隔、特定事件或自定义条件唤醒 AI，让它在合适的时候主动找你或自己检查任务。
5. 🪟 **现场写网页小窗口和你玩**：AI 可以当场写出五子棋、猜词等 HTML 互动小页面并生成链接发给你，你在页面里的每一步操作都能实时和它双向互动。
6. 💻 **能动手写代码、跑长线任务**：内置保持状态的命令行与 Python 运行环境，AI 写的代码可以直接调用自身工具；耗时的任务可以丢到后台跑，跑完了自动通知。
7. 💬 **一个内核，多种互动方式**：既能作为后台引擎嵌入桌面应用，也能直接在终端里对话，或扫码接入微信与多个联系人独立聊天；运行中修改模型和配置无需重启。

## 快速开始

需要 Python 3.11+。

### 1. 安装与命令行运行

```powershell
# 安装完整功能（包含向量记忆、MCP、多模型、微信与灵动窗口依赖）
pip install "liorium[all]"

# 也可以按需安装：
# pip install liorium           # 仅核心运行时与 CLI
# pip install "liorium[wechat]" # 微信媒体加解密与终端二维码
# pip install "liorium[nimble]" # 灵动窗口 HTTP 服务
# pip install "liorium[speech]" # Edge TTS / 本地音频解码（GPT-SoVITS 安装器也在里面）
# pip install "liorium[avatar]" # Live2D live 页面（FastAPI + 子进程监控）
# pip install "liorium[vad]"    # VAD（silero-vad 需要 torch + torchaudio，CPU 轮子约 200MB）

liorium-cli setup               # 交互式配置模型服务与记忆系统
liorium-cli setup show          # 查看当前配置（密钥自动打码）
liorium-cli setup profile show  # 查看 Agent 装配（模型 / 能力模块 / 工具集）
liorium-cli setup doctor        # 环境体检：配置文件 / 目录 / 依赖
liorium-cli                     # 启动交互式终端对话（也可在对话中用 /setup 配置）
```

配置文件存放在 `~/.liorium/` 下：`providers.json`（模型服务与密钥）、`profile.json`（Agent 装配配方）与 `config.json`（界面偏好）。新机器首次运行时若配置文件不存在，会自动生成默认骨架并进入「未配置」模式，不会因为缺少配置而报错退出。详见 [`packages/liorium-cli/README.md`](packages/liorium-cli/README.md)。

### 2. 接入微信与多会话网关（可选）

```powershell
liorium-wechat login --account bot1      # 微信扫码登录（基于官方 iLink Bot 接口）
liorium-wechat recognize --account bot1  # 打印首条消息发送者的 wxid（用于配置路由）
liorium-gateway --check                  # 校验 pool.json 路由表与所有 profile
liorium-gateway --pool ~/.liorium/pool.json --host 127.0.0.1 --port 8080
```

`liorium-gateway` 自 0.4 起是 FastAPI/uvicorn 宿主：`/` 是主索引（密码在
`pool.json → index.password`，按 conversation 汇总各前端带 token 的页面），
`/healthz`、`/gateway/status`、`/gateway/mounts` 是固定路由，前端（例如 Live2D live
页面）把自己的子应用挂到 `/f` 下面。监听进程固定单 worker（pool/Agent/registry 都是
进程内单例）。`--no-http` 保留旧行为（只起森林，不开端口）。

### 3. Live2D 语音对话（可选）

```powershell
liorium-speech doctor                        # 依赖 / 端点 / GPT-SoVITS 安装自检
liorium-speech gpt-sovits install            # 下载并解压 GPT-SoVITS（Windows）
liorium-speech tts start                     # 启动 GPT-SoVITS 服务（只停自己拉起的）
liorium-avatar --profile personas/alice.json # 独立进程模式（不需要 gateway）
```

`liorium-avatar` 与 gateway 挂载共用同一套路由：`GET /`（live 页面）、`/assets/*`、
`/models/*`、`/api/models`、`/api/quick/{action}`、`/api/commands`、`/api/usage`、
`/api/attachments`、`/healthz`、`WS /ws`、`POST /tts`、`POST /asr`、`WS /vad`。
页面是 Faust 同款的 Chat-Composer + 快捷控制栏 + 单浮动结果气泡 + 状态栏；支持的斜杠命令：
`/help /clear /compact /session /status /stop /asr /model /motion /expression /emotion
/facs /say /md /skill:<slug>`，与 `POST /api/quick/{action}` 共用同一份执行逻辑
（外部脚本 / Stream Deck / OBS 可走 REST）。

模型与 Live2D Cubism Core 不随包分发：Core 默认从官方 CDN 加载，`cubism_core_path`
可指向本地文件。浏览器前端四个 npm 库（`liorium-chat-ui` / `liorium-avatar-render` /
`liorium-speech-web` / `liorium-msg-render`）独立构建，默认页面已构建进 Python 包。

同一 Gateway 上多个 avatar 互不干扰：`http_prefix` 在加载期校验唯一；
浏览器存储、音色、VAD 租约都按会话隔离（见 `docs/design/avatar-live-speech.md` §10）。

### 4. 作为 Python 库嵌入应用

通过 `AgentProfile` 加载 `profile.json` 即可构建并启动 Agent：

```python
import asyncio
from liorium.agent import Bucket
from liorium.core.types import ContextItem
from liorium.profile import AgentProfile


async def main() -> None:
    profile = AgentProfile.load("~/.liorium/profile.json")
    agent = profile.build_agent()
    await agent.start()
    try:
        stream = agent.stream(ids=["hello"])          # ① 订阅事件流（不回放历史）
        iterator = stream.__aiter__()
        agent.push("今天出门要带伞吗？", id="hello")   # ② 同步投递消息，入队即返回
        async for event in iterator:                  # ③ 消费流式输出直至终态帧
            if event.type == "delta":
                print(event.get("content"), end="")
            elif event.type in ("done", "interrupted", "error"):
                break
        await stream.aclose()
    finally:
        await agent.close()


asyncio.run(main())
```

常用运行时操作：

- **投递与观察**：`agent.push(..., id="...")` 同步入队，`agent.stream()` 异步消费；每个回合以恰好一条终态帧（`done` / `interrupted` / `error`）收尾。
- **实时插话**：`agent.push(..., bucket=Bucket.IMMEDIATE)`，在同一回合的安全点接管当前模型轮（发出非终态 `round_aborted`），无需重开回合。
- **静默补充环境信息**：`agent.inject([ContextItem(source="desktop", text="开始下雨了")])` 或 `bucket=Bucket.ENVIRONMENT`，永不打断当前动作，在下一个安全点汇入上下文。
- **打断叫停**：`await agent.interrupt(reason="user_stop")`，立即终止当前回合。
- **免重启热重载**：`await agent.apply(new_spec)`，按结构指纹只重建发生变化的部件，失败时自动保留旧部件。
- **清空对话**：`await agent.reset_dialog()`，重置当前对话历史与会话级模块状态。

## 核心架构

Liorium 发布为单个 PyPI 包 `liorium`，内部由 26 个职责边界清晰的模块组成：

| 层级 | 核心职责 | 对应模块 |
|---|---|---|
| **Agent 核心** | 管理单会话的事件流、入站队列调度（插话 / 排队 / 合批 / 环境感知）、上下文压缩与回合生命周期。 | `liorium.agent` / `liorium.core` |
| **VFS（虚拟文件系统）** | Agent 统一的感知与操作界面。将记忆、待办、技能、子代理与后台任务映射为 `scheme://` 路径，通过标准的读写与删除协议交互。 | `liorium.vfs` |
| **Realm（能力模块）** | 唯一的能力扩展机制。每个 Realm 独立封装工具、VFS 挂载点、持久化状态、提示词片段与周期 / 主动事件推送。 | `liorium.realm_base` |
| **Frontend（对话前端）** | 非侵入的外部交互通道。将终端、微信或网页小窗口的收发翻译为标准消息，与 Agent 核心解耦，同一会话可同时挂载多个前端。 | `liorium.frontend` |
| **Profile 与 Pool（装配与多会话）** | `Profile` 负责从 JSON 配置编译出完整 Agent 与模型池；`Pool` 与 `Gateway` 负责按路由表管理多用户 / 多会话实例。 | `liorium.profile` / `liorium.pool` / `liorium.gateway` / `liorium.provider` |

## 内建能力与前端

| 模块 | 类型 | 功能说明 |
|---|---|---|
| **核心工具** (`liorium.core_tool` / `core_tool_realm`) | Realm | 提供文件读写编辑、搜索、通用 `remove`，以及带本地回环桥接的常驻 Shell / Python 会话（`execute`）与后台任务管理（`job` / `jobs://`）。 |
| **长期记忆** (`liorium.memory`) | Realm | 挂载 `memories://`，提供关键词（FTS5）、向量语义与知识图谱（SQLite 递归 CTE）三路融合检索，写入时后台自动抽取实体关系。 |
| **定时与条件触发器** (`liorium.trigger_realm`) | Realm | 支持按指定时间、固定间隔、事件或 Python 条件表达式触发，按四档优先级唤醒 Agent。 |
| **灵动窗口** (`liorium.nimble`) | Realm + Frontend | 允许 AI 现场编写 HTML/JS 互动小页面，通过本地 HTTP/WS 与 Cloudflare 隧道生成链接，实现页面与 AI 双向通信。 |
| **待办清单** (`liorium.todo_realm`) | Realm | 挂载可写的 `todo://todo.md` 管理四状态待办事项，并在长对话中按回合周期自动提醒未完成事项。 |
| **技能与 MCP** (`liorium.skills` / `liorium.mcp`) | Realm | 挂载 `skills://` 发现并加载 `SKILL.md` 技能包；接入 MCP 服务端并在运行期动态发现与重连工具。 |
| **联网搜索** (`liorium.deepseek_websearch`) | Realm | 接入 DeepSeek 搜索与网页正文抓取接口（`Search` / `Fetch`）。 |
| **命令行与微信通道** (`liorium.cli` / `frontend_wechat`) | Frontend / 宿主 | `liorium-cli` 提供交互式终端 REPL；`frontend_wechat` 基于官方 iLink Bot 接口提供微信扫码登录、长轮询与多媒体收发。 |
| **Agile 模块** (`liorium.agile`) | Realm | Agent 运行期为自己编写的单文件模块：VFS 内容 / 写 / 编辑节点、定时任务、事件、日志、模块级 KV 与 Processor；**每模块一个常驻子进程**，可编程 `agent.push()` 裁决（`Continue` / `Mute` / `Escalate`）与 `equeue` 队列撤回。见 [`docs/AGILE.md`](docs/AGILE.md)。 |
| **子进程计算** (`liorium.processor`) | 运行时 | 把模型加载、重计算等放进受管子进程：握手、lease 引用计数、setup marker 与配置指纹、超时/崩溃隔离、闲置回收；**不带任何内置 Processor**。 |
| **语音** (`liorium.speech`) | 库 / CLI | TTS（GPT-SoVITS / Edge / OpenAI 兼容 / MiMo / DeepSeek / FaustBot Cloud）与 ASR（FunASR / Whisper 子进程，或云端 HTTP）统一接口；`liorium-speech` 负责配置、自检与 GPT-SoVITS 安装/升级/服务管理。 |
| **视频理解** (`liorium.video`) | Realm | `execute` 的 `stream` 模块提供实时 `watch` 与离线 `process`：内容自适应分段、多信号代表帧、规则拼图、声学事件与可选 ASR 时间戳；结果经只读 `stream://` 查看，重计算在独立 `VIDEO` Processor；图片/视频/音频按请求期能力解析、不常驻 OutputStore。见 [`docs/STREAM.md`](docs/STREAM.md)。 |
| **Agent Monitor** (`liorium.monitor`) | Realm + Frontend | 单 Agent 调试控制台：14 类事件流的回合 / 原始帧视图、工具 schema 与后台调用 job、VFS 目录树 / 文本编辑 / 删除 / 查找 / 下载，以及 Overview / Realms / Usage / Mounts / CacheEpoch 面板；token + 同源校验，不改变 Agent 能力面。 |
| **Live2D 交互** (`liorium.avatar_interact`) | Realm + Frontend | 六个表演工具（情绪 / 表情 / 动作 / FACS / 能力查询 / 清除）、交互分级回传、VAD Processor，以及带 token 认证的 live Web 页面（Faust 同款 Composer / 快捷栏 / 单气泡 / 状态栏）、`/ws` `/tts` `/asr` `/vad` 与 `/api/quick` `/api/commands` `/api/usage` `/api/attachments` 端点。 |

## 文档

完整文档导航与术语表请参阅 [`docs/README.md`](docs/README.md)。

| 文档 | 内容索引 |
|---|---|
| [`docs/GUIDE.md`](docs/GUIDE.md) | 从零上手：安装、最小 Agent、事件表、中断与注入、上下文压缩与多 Agent 并发 |
| [`docs/API.md`](docs/API.md) | 26 个模块全部公开接口的签名、参数默认值与行为约束 |
| [`docs/STREAM.md`](docs/STREAM.md) | 视频理解：实时 `watch` / 离线 `process`、`stream://`、拼图/原帧、ASR、Windows 捕获与过期清理 |
| [`docs/AGILE.md`](docs/AGILE.md) | Agile 模块入口；完整作者文档随包发布（运行时 `agent://docs/agile/AGILE.md`） |
| [`docs/EXTENDING.md`](docs/EXTENDING.md) | 扩展开发指南：编写自定义 Realm、主动事件推送、生命周期钩子、中间件与入站调度 |
| [`docs/MEMORY.md`](docs/MEMORY.md) | 记忆子系统：磁盘布局、三路检索流水线、后台抽取机制与内存预算 |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 架构实现视角：包依赖方向、单回合执行时序、模块职责与热刷新流程 |
| [`docs/design/event-stream.md`](docs/design/event-stream.md) | 事件流设计规范：`push` / `stream` 契约、四个入站桶（Bucket）、安全点抢占与终态帧约定 |
| [`docs/design/frontend.md`](docs/design/frontend.md) | Frontend 扩展规范：非侵入会话句柄、入站 / 出站信封、按模块过滤与工厂模式 |
| [`docs/design/pool.md`](docs/design/pool.md) | 多会话池与网关：`pool.json` 路由配置、`AgentPool` 生命周期、差量重载与微信通道实现 |
