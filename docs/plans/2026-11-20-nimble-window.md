# 灵动窗口迁移到 Liorium（2026-11-20）

> 来源：faust 的 `integrations/nimble.py` / `tools/nimble.py` / `api/chat/hil_nimble.py` /
> `frontend/libs/nimble-window.js` 与三份游戏模板。本文件记录已确认的设计决策，实现以
> 源码为准。

## 1. 形态

一个功能 = **一个 frontend + 一个 realm**，同属发行包 `liorium-nimble`：

- `NimbleFrontend`（`liorium.nimble:NimbleFrontend`）：配置并认领进程级 hub；
- `NimbleRealm`（`liorium.nimble:NimbleRealm`）：窗口会话、`nimble://` VFS、工具、唤醒；
- `NimbleHub`：进程级 HTTP / WebSocket 传输、token、出站序号、console、Quick Tunnel。

CLI 与 gateway 都启动 `profile.frontends`（CLI 之前忽略 `build.frontends`，本次补齐）。

## 2. 页面与链接

- 窗口是独立全页卡片：标题栏 + 关闭按钮 + 内容区；不再有宿主桌面拖拽 / scale / coord。
- `html` 只接受 **body 片段**；服务端包固定 shell，并在片段脚本前注入 `window.nimble`。
- URL 只含 32 字节 urlsafe token：`/n/<token>`；WS `/n/<token>/ws`，历史
  `/n/<token>/api/console`。
- 工具结果永远包含链接：有 tunnel 用 `https://*.trycloudflare.com`，否则本地
  `http://127.0.0.1:<port>`；`public_url` 可覆盖。
- 页面是亮的卡片主题；外链与 iframe 嵌入都允许（不设 CSP / X-Frame-Options），
  仅保留 `no-store` / `no-referrer` / `nosniff`。

## 3. console / 唤醒

- VFS：`nimble://<id>/{summary,console,code-readonly}`；`summary`/`console` 可写。
- 页面消息 → frontend `send_to_realm("nimble","nimble.message", {window_id,payload,wake})`
  → realm 追加 `Frontend>` 行；`wake=true` 时 `ctx.push(bucket="major")`。
- Agent 写 `console` → 追加 `You>` 行 → `ctx.emit("nimble.message", …)` → frontend
  → hub WS；写 console 不开新回合。
- 用户点 × → realm 关闭并 `ctx.push` 一次；Agent 工具/命令关窗不再唤醒自己。
- 500ms 唤醒合并（`wake_debounce_ms`）；单条消息上限 64 KiB。
- `lifespan` 到期关闭窗口、链接 404、页面显示已结束，并唤醒 Agent 一次。
- **不做持久化窗口**：进程结束即结束；tunnel 重启必换域名，旧链接无法恢复。

## 4. 出站重放

- hub 为每个窗口保留 200 条出站消息，带单调 `seq`；页面用 `localStorage` 记录最后
  `seq`，连接时 `?after=<seq>` 只重放更新的消息。
- 首次打开重放全部出站消息；模板 handler 能按序重建棋盘 / 词局。
- 客户端在 `setMessageHandler` 注册前本地排队 15 秒，解决「创建 + 立刻写 console」的
  同轮并行工具调用。

## 5. Cloudflare Quick Tunnel

- 进程级单例，所有 conversation 共用一个域名；第一次创建窗口时懒启动。
- 解析顺序：`cloudflared_path` → `CLOUDFLARED` 环境变量 → PATH →
  `~/.liorium/bin/cloudflared-2026.11.1[.exe]` → `auto_download` 时的 GitHub release。
- `github_proxy`（或 `GITHUB_PROXY`）作为前缀拼接下载 URL；固定版本 2026.11.1。
- 等待地址最长 `tunnel_timeout`（默认 20s）；失败/超时退回本地地址，不抛工具异常。
- 进程意外退出不自动重启（Quick Tunnel 重启换 URL，静默换链会让已告诉用户的链接失效）；
  后续新建窗口会触发一次重启。
- `tunnel=false` 时始终本地地址；`public_url` 非空时使用该基址且不启 cloudflared。

## 6. 配置

`frontends[].config`：`tunnel`、`public_url`、`cloudflared_path`、`auto_download`、
`github_proxy`、`tunnel_timeout`、`host`、`port`、`max_message_bytes`、
`wake_debounce_ms`。

`realms[].config`：`default_lifespan`、`max_windows`（默认 16，超出时工具报错）。

首个 frontend 的配置生效；后续不同配置只 warning，不换端口/域名。

## 7. 文档与模板

- 只读文档：`nimble://docs/NIMBLE/README.md`（包内 `docs/NIMBLE/README.md`）；
- 模板：`nimble://docs/NIMBLE/templates/{tictactoe,gomoku,wordle}.html`，从 faust 原样迁入；
- `prompt_fragment()` 只给简短指引并指向 README，不复制完整协议。

## 8. CLI 并发事件泵

原 `run_turn()` 独占常驻事件流，页面回合会抢走 CLI 的终态帧。改为：

- `_pump_events()` 常驻消费 `agent.stream()`，统一渲染所有回合；
- `run_turn()` 以入站 id 注册 future，只等待自己的 `done` / `interrupted` / `error`；
- 输入改用 `prompt_toolkit` 的 `PromptSession` + `patch_stdout`，后台输出可重绘输入行；
  非 TTY / JSON / 注入 `input_fn` 时退回 `asyncio.to_thread(input)`。
- 架构守卫白名单新增 `cli/session.py`（宿主泵）与 `nimble/cloudflared.py`（子进程监管）。

## 9. 验收

- 单测：hub（页面/WS/重放/关闭/503）、realm（VFS/wake/关窗/到期/上限）、
  frontend（认领与帧转发）、cloudflared（平台/代理/URL 解析/超时）。
- CLI：泵不抢帧、错误终态、流结束、frontend 启停与差量重启。
- 手工：`tunnel=false` 在浏览器打开窗口并与模板交互；网络允许时验证真实 Quick Tunnel。
- `pytest` 全量 + `tests/test_architecture.py` + `tests/test_distribution.py`。
