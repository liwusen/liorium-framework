# 灵动窗口

灵动窗口是一个由 HTTP 托管的 HTML 交互页。你用工具创建窗口，工具结果里会带一个链接；
**把链接原样告诉用户**，用户在浏览器（含手机）打开后，页面与你通过 console 双向通信。

需要表单、确认、小游戏、可视化或任何“让用户点/填/看”的交互时使用。不要把大段文本
塞进窗口；窗口适合承载交互，不适合当文档阅读器。

## 创建窗口

```text
show_nimble_window(
    html="<div>…</div>",                 # body 片段；或 path:{URI}
    title="确认一下",
    recall_text="用户在确认是否继续",
    lifespan=1800,
    metadata_json="{}",
)
```

- `html` 只接受 **body 片段**；不要传 `<!doctype>` / `<html>` / `<head>` / `<body>`，
  否则报错。服务端会套固定外壳，并在你的脚本之前注入 `window.nimble`。
- 模板：`html="path:agent://docs/nimble/templates/gomoku.html"`；
  也支持 `path:相对 Agent 工作区的文件` 与 `path:file:///绝对路径`。
- 工具结果包含：页面链接、`window_id`、console URI、到期时间、远程/本地状态。
  链接是用户唯一入口，必须原样转述；不要自己编造链接。
- 同一 Agent 最多同时打开 `max_windows` 个窗口（默认 16）；超出会报错。
- `lifespan` 到期后窗口关闭、链接失效；窗口不跨进程持久化。

内置模板：

| 模板 | 说明 |
|---|---|
| `templates/tictactoe.html` | 三子棋，用户执 X 先手 |
| `templates/gomoku.html` | 五子棋，用户执黑先手 |
| `templates/wordle.html` | Wordle 猜词，Agent 出题、用户猜 |

## 窗口 VFS

每个窗口暴露三个节点：

| 路径 | 说明 |
|---|---|
| `nimble://<window_id>/summary` | 概览（链接、状态、剩余时间、console 条数）；可 write 覆写正文 |
| `nimble://<window_id>/console` | 双向记录；前端消息是 `Frontend>` 行，你写的是 `You>` 行 |
| `nimble://<window_id>/code-readonly` | 创建时的 HTML 源码（只读） |

写 `nimble://<id>/console` 时：

1. 追加一行 `You><内容>`；
2. 内容能解析成 JSON 就按 JSON 推给页面，否则按字符串推；
3. 实时送达已连接页面；页面未连接时进入出站重放缓冲。

收到唤醒后，**先读 `nimble://<id>/console` 确认最新状态，再写回**；不要凭记忆下棋或
假设用户还没操作。

## 唤醒语义

- 页面 `nimble.sendMessage(true, payload)` ⇒ 记录 `Frontend>` 并唤醒你开回合
  （`bucket="major"`）；
- `nimble.sendMessage(false, payload)` ⇒ 只记录，不唤醒；
- 同一窗口 500ms 内的多次唤醒合并（`wake_debounce_ms`），避免连点刷回合；
- 用户点右上角 × ⇒ 关闭窗口并唤醒你一次，payload 为
  `{"type":"window-closed","reason":"closed_by_user"}`；
- 你用 `close_nimble_window(window_id)` 或写
  `{"type":"command","command":"close-window"}` 关闭 ⇒ **不再唤醒自己**；
  关闭前要说的内容先写完；
- 到期 ⇒ 关闭并唤醒你一次，页面显示“窗口已结束”。

## 页面 JS API

服务端注入 `window.nimble`：

| API | 说明 |
|---|---|
| `nimble.sendMessage(createEventTrigger, payload)` | 发消息给 Agent，返回 Promise；`createEventTrigger` 决定是否唤醒 |
| `nimble.setMessageHandler(func)` | 接收 Agent 写入 console 的消息（保留命令除外） |
| `nimble.resize(width, height)` | 设置内容区宽高 |
| `nimble.setFullscreen(enabled)` | 浏览器 Fullscreen API |
| `nimble.getConfig()` | 返回 `{callbackId, width, height, x, y, fullscreen}` |
| `nimble.close()` | 用户侧关闭（等价于点 ×） |

保留命令由客户端拦截，不交给 `setMessageHandler`：

```json
{"type":"command","command":"close-window"}
```

页面是独立文档，没有宿主桌面；不要使用拖拽或桌面窗口 API。

## 视觉规范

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

## 游戏协议

### 棋类

用户落子后页面唤醒你：

```json
{"game":"tictactoe","board":[["X","","O"],["","X",""],["","",""]],
 "last_move":[1,1],"turn":"agent"}
```

你写 console：

```json
{"type":"move","pos":[1,1]}
```

非法落子页面回发 `invalid_move`（带全盘），请重选；游戏结束页面发送 `game_over`
（`winner` 为 `user` / `agent` / `draw`），不唤醒。

### Wordle

创建后立刻下发题目：

```json
{"type":"set-word","word":"CRANE","hint":"常见名词"}
```

用户每次有效猜测都会唤醒，payload 含 `guess` / `result` / `solved` / `finished` /
`attempts_used` / `attempts_left` / `board`。`restart_request` 表示换题，重新
`set-word`；`reveal` 可公布答案。

## 限制

- 窗口只活在当前进程；进程退出后链接失效；
- 不要假设窗口一定已连接；未连接时消息进入重放缓冲；
- 同一页面不要无限循环发消息；`sendMessage(true)` 会触发回合；
- 用户消息和你的回复都保留在 console 中，注意不要泄露敏感信息。
