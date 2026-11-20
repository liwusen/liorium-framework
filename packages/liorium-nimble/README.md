# liorium-nimble

灵动窗口：一个 **frontend**（HTTP + WebSocket + Cloudflare Quick Tunnel）加一个 **realm**
（窗口会话 / `nimble://` VFS / 工具 / 唤醒策略）。

```python
# profile.json
{
  "realms":    [{ "id": "nimble", "source": "liorium.nimble:NimbleRealm" }],
  "frontends": [{ "id": "nimble", "source": "liorium.nimble:NimbleFrontend",
                  "config": { "tunnel": true } }]
}
```

安装：`pip install "liorium[nimble]"`（aiohttp 走 extra）。

- 工具：`show_nimble_window` / `close_nimble_window`；
- 工具结果返回页面链接，Agent 把链接告诉用户；
- 页面通过 console 与 Agent 双向通信，协议与模板见 `nimble://docs/NIMBLE/README.md`；
- Quick Tunnel 进程级单例；`tunnel=false` 或 `public_url` 时退回本地/自定义地址。

完整设计：`docs/plans/2026-11-20-nimble-window.md`。
