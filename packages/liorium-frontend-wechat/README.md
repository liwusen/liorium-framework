# liorium-frontend-wechat

微信前端：官方 **iLink Bot API**（`Tencent/OpenClaw-Weixin`）的薄客户端 + 每会话前端。
权威设计：[`docs/design/pool.md`](../../docs/design/pool.md) §8。

## 安装

```bash
pip install "liorium[wechat]"     # cryptography（图片解密）+ qrcode（终端二维码）
```

不装 `cryptography` 时图片入站降级为一条提示；不装 `qrcode` 时只打印二维码内容/URL。

## 登录

```bash
liorium-wechat login     --account bot1          # 扫码，凭证落到 ~/.liorium/wechat/bot1.json
liorium-wechat recognize --account bot1          # 打印第一条消息的 wxid 后退出（不写游标）
liorium-wechat status    --account bot1 --probe  # 看 bot_id / 用户 / 游标 / token 是否有效
liorium-wechat logout    --account bot1
```

`recognize` 用来填 `pool.json` 的 `routes[].conversation`：让好友给 Bot 发一条消息，
终端会打印 `wxid: <from_user_id>`；它**不推进游标**，所以 gateway 之后仍会处理这条消息。

**一个微信号只能创建 1 个 Bot，且与创建者 1:1 绑定**（官方约束）。所以“多用户”= 主人
微信里的好友；每个好友在 `pool.json` 里是一条 route、一个 Agent、一个前端实例。

## 在 profile 里声明

```jsonc
"frontends": [
  { "id": "wx",
    "source": "liorium.frontend_wechat:WechatFrontend",
    "config": { "account": "bot1" } }
]
```

`config` 字段：

| 字段 | 默认 | 说明 |
|---|---|---|
| `account` | `"default"` | 本地账号别名（凭证文件名） |
| `base_url` | `https://ilinkai.weixin.qq.com` | 登录后以凭证里的 `baseurl` 为准 |
| `peer` | `null` | 可选自检：必须等于池注入的 `conversation` |
| `max_chars` | `2000` | 长回复分片上限 |
| `typing` | `true` | 回合开始/结束发 `sendtyping`（每 15s 续） |
| `outbox` | `"outbox"` | 回合结束后扫描工作区里的这个目录并发送其中的文件；空串关闭 |
| `replay_backlog` | `false` | 首次启动是否补处理积压消息；默认丢弃 |
| `request_timeout` | `40` | 单次 HTTP 超时（长轮询额外 +10s） |
| `token_check_interval` | `300` | token 失效后重读凭证文件的间隔 |

## 行为

- 只处理 `message_type=1 && message_state=2`；群消息（`group_id` 非空）丢弃。
- 文本直通；语音有转写文本就按文本，否则下载成 `Attachment(kind="audio")`；
  图片/文件/视频都下载解密成对应 `Attachment`（文件名、MIME 尽量保留）。
- 出站：文本按 `max_chars` 分片；`Outbound.attachments` 与工作区 `outbox/` 里的文件
  走 `getuploadurl → AES-128-ECB → CDN → sendmessage` 上传发送（语音按文件发）。
  要在人格提示词里告诉模型：需要发文件时用 `write` 写到工作区 `outbox/`（发送成功后会删除）。
- 斜杠命令在本地处理、不进模型：
  - `/usage` 当前上下文 + 持久累计（`input` / `output` / 缓存读 / `total` / 调用次数）；
    `/usage reset` 清空累计。累计写在 `<inbox>/usage.json`，跨压缩、跨重启保留；
    压缩后未发生下一回合时显示“压缩后待下一回合上报”，不展示旧上下文。
  - `/status` Agent 状态、模型、上下文占用、压缩阈值与累计用量。
  - `/todo` 读 `todo://todo.md`；`/subagents [名字]` 列子代理 / 看概览。
  - `/tools` 当前工具名；`/skills` 已挂载技能；`/id` 会话 / agent / 工作区。
  - `/clear` 清空对话；`/compact` 手动压缩；`/stop` 中断当前回合；`/help [命令]` 帮助。
  - 命令回复也按 `max_chars` 分片；未知命令回总帮助。
- 未知发送者（不在路由表）丢弃 + debug 日志，**不回任何消息**。
- 游标原子写 `~/.liorium/wechat/<account>/cursor.json`；`message_id` LRU 去重。
- `-14` ⇒ 暂停轮询并把前端标成 `needs_relogin`；凭证文件更新后自动恢复，不自动弹二维码。
- 客户端按 `account` 在模块级缓存里共享（引用计数归零即停），多个会话不会重复长轮询。

## 手工冒烟（CI 不跑）

1. 手机微信里创建 ClawBot，拿到二维码；
2. `liorium-wechat login --account bot1`；
3. `pool.json` 配一条 route（`conversation` = 你的好友的 `wxid`，可用一次 debug 日志确认）；
4. `liorium-gateway --pool pool.json`，用好友微信发一条消息。
