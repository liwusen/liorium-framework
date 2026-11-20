# 灵动窗口（Nimble Window）

灵动窗口是一个由 **HTTP 托管**的 HTML 交互页：Agent 用工具创建窗口，工具结果里带着
页面链接（默认走 Cloudflare Quick Tunnel），Agent 把链接告诉用户；用户在任意浏览器
（含手机）打开，页面与 Agent 通过 console 双向通信。

文档位置：`nimble://docs/NIMBLE/README.md`（本文件）。游戏模板在
`nimble://docs/NIMBLE/templates/`。

## 1. 创建窗口

```text
show_nimble_window(
    html="<div>…</div>",                 # body 片段；或 path:{URI}
    title="确认一下",
    recall_text="用户在确认是否继续",
    lifespan=1800,
)
```

- `html` 只接受 **body 片段**，不接受完整文档（`<!doctype html>` / `<html>` 会直接报错）。
  服务端会用固定外壳包一层，并在片段脚本之前注入 `window.nimble`。
- `html="path:nimble://docs/NIMBLE/templates/gomoku.html"` 可直接使用内置模板；
  也支持 `path:相对路径`（相对 Agent 工作区）与 `path:file:///绝对路径`。
- 工具结果包含：页面链接、`window_id`、console URI、到期时间、远程/本地状态。
  **把链接原样告诉用户**；这是用户唯一的入口。
- 同一 Agent 最多同时打开 `max_windows` 个窗口（默认 16）；超出时工具报错。
- 窗口只活在进程内：进程退出后链接失效，不恢复持久化窗口。

内置模板：

| 模板 | 说明 |
|---|---|
| `templates/tictactoe.html` | 三子棋，用户执 X 先手 |
| `templates/gomoku.html` | 五子棋，用户执黑先手 |
| `templates/wordle.html` | Wordle 猜词，Agent 出题、用户猜 |

## 2. VFS 节点

每个窗口暴露三个节点：

| 路径 | 说明 |
|---|---|
| `nimble://<window_id>/summary` | 概览（含链接、状态、剩余时间、console 条数）；可 write 覆写正文 |
| `nimble://<window_id>/console` | 双向记录；前端消息是 `Frontend>` 行，你写的是 `You>` 行 |
| `nimble://<window_id>/code-readonly` | 创建时的 HTML 源码（只读） |

`write nimble://<id>/console` 的文本会：

1. 追加一行 `You><内容>`；
2. 内容能解析成 JSON 就按 JSON 推给页面，否则按字符串推；
3. 实时送达已连接的页面；页面未连接时进入出站重放缓冲（见 §4）。

## 3. 唤醒语义

- 页面调用 `nimble.sendMessage(true, payload)` ⇒ console 记录 `Frontend>` 行，并唤醒
  Agent 开一个回合（`bucket="major"`）。
- `nimble.sendMessage(false, payload)` ⇒ 只记录，不唤醒。
- 同一窗口 500ms 内的多次唤醒合并（配置 `wake_debounce_ms`），避免连点刷回合。
- 用户点右上角 × ⇒ 窗口关闭，并唤醒 Agent 一次（payload 为
  `{"type":"window-closed","reason":"closed_by_user"}`）。
- Agent 用 `close_nimble_window` 或写 `{"type":"command","command":"close-window"}` 关闭
  ⇒ **不再唤醒自己**；关闭前该说的话要先说完。
- 到期（`lifespan`）⇒ 窗口关闭、链接失效、页面显示「窗口已结束」，并唤醒 Agent 一次。

收到唤醒后先读 `nimble://<id>/console` 确认最新状态，再写回；不要凭记忆下棋。

## 4. 页面出站与重连

- 每个出站消息带单调 `seq`；页面把最后收到的 `seq` 存进 `localStorage`。
- 页面连接时带 `?after=<seq>`，服务端只重放更新的消息；首次打开会重放该窗口的
  全部出站消息（模板的 handler 能按序重建状态）。
- 出站缓冲每窗口最多 200 条；超出丢最旧。
- 页面脚本在 `setMessageHandler` 注册前收到的消息会本地排队 15 秒，注册后补投。
  因此「创建窗口 + 立刻写 console」可以在同一轮工具调用里完成。

## 5. 页面 JS API

服务端注入 `window.nimble`：

| API | 说明 |
|---|---|
| `nimble.sendMessage(createEventTrigger, payload)` | 发消息给 Agent，返回 Promise；`createEventTrigger` 决定是否唤醒 |
| `nimble.setMessageHandler(func)` | 接收 Agent 写入 console 的消息（保留命令除外） |
| `nimble.resize(width, height)` | 设置内容区宽高（模板用它固定棋盘尺寸） |
| `nimble.setFullscreen(enabled)` | 浏览器 Fullscreen API |
| `nimble.getConfig()` | 返回 `{callbackId, width, height, x, y, fullscreen}` |
| `nimble.close()` | 用户侧关闭窗口（等价于点 ×） |

保留命令（客户端拦截，不交给 messageHandler）：

```json
{"type":"command","command":"close-window"}
```

页面是独立文档，没有宿主桌面：拖拽、`set-scale`、`set-coord` 已移除。

## 6. 配色与片段

窗口外壳是亮色主题（`#f4f6fa` 背景、白色卡片、`#1a2433` 主文字）。自定义 HTML 请用
深色文字与浅色块：

| 用途 | 取值 |
|---|---|
| 主文字 | `#1a2433` |
| 次要文字 | `#647086` |
| 描边/分隔 | `rgba(190,201,217,0.9)` |
| 主色（按钮/强调） | `#3f6be8` |
| 浅色块底 | `#eef1f6` |
| 警示/强调红 | `#e54447` |

不要写 `color:#fff` 之类的浅色文字，在白底卡片里会看不见。

## 7. 配置

`profile.frontends` 条目：

```jsonc
{
  "id": "nimble",
  "source": "liorium.nimble:NimbleFrontend",
  "config": {
    "tunnel": true,
    "github_proxy": "",          // 如 https://gh-proxy.com/；空 = 直连 GitHub
    "cloudflared_path": "",      // 空 = 环境变量 / PATH / ~/.liorium/bin 缓存
    "auto_download": true,
    "tunnel_timeout": 20,
    "host": "127.0.0.1",
    "port": 0,
    "max_message_bytes": 65536,
    "wake_debounce_ms": 500
  }
}
```

realm 条目：

```jsonc
{ "id": "nimble", "source": "liorium.nimble:NimbleRealm",
  "config": { "default_lifespan": 1800, "max_windows": 16 } }
```

- `tunnel=false` 或 `public_url` 非空时都不启动 cloudflared；链接分别是本地地址 /
  配置的公网基址。
- Quick Tunnel 是进程级单例：所有 conversation 共用同一个域名，靠 token 隔离。
- 找不到 cloudflared 且 `auto_download=true` 时，从固定版本
  `2026.11.1` 的 GitHub release 下载到 `~/.liorium/bin/`；`github_proxy` 作为前缀
  拼接下载地址。
- 公网入口只认 URL 里的 32 字节 token；未知 token 一律 404。

## 8. 对弈协议（模板已实现）

### 棋类

用户落子后页面唤醒 Agent：

```json
{"game":"tictactoe","board":[["X","","O"],["","X",""],["","",""]],
 "last_move":[1,1],"turn":"agent"}
```

Agent 写 console：

```json
{"type":"move","pos":[1,1]}
```

非法落子页面回发 `invalid_move`（带全盘），请重选。游戏结束页面发送
`game_over`（`winner` 为 `user` / `agent` / `draw`），不唤醒。

### Wordle

创建后立刻下发题目：

```json
{"type":"set-word","word":"CRANE","hint":"常见名词"}
```

用户每次有效猜测都会唤醒，payload 含 `guess` / `result` / `solved` / `finished` /
`attempts_used` / `attempts_left` / `board`。`restart_request` 表示换题，请重新
`set-word`；`reveal` 可公布答案。
