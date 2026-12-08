# liorium-gateway

从 `pool.json` 启动一片 Agent 森林的命令行外壳。权威设计：
[`docs/design/pool.md`](../../docs/design/pool.md) §9。

```bash
liorium-gateway --check                      # 只校验配置（退出码即结果）
liorium-gateway --pool ~/.liorium/pool.json  # 常驻运行，Ctrl+C 优雅停机
```

| 参数 | 说明 |
|---|---|
| `--pool PATH` | 缺省按 `./.liorium/pool.json` → `~/.liorium/pool.json` 发现 |
| `--log-level` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL`（默认 `INFO`） |
| `--check` | 加载并校验 `pool.json` 与全部 profile；不启动、不联网、不起端口 |

退出码：

| 码 | 含义 |
|---|---|
| `0` | 正常（或 `--check` 通过） |
| `1` | 配置 / 加载失败 |
| `2` | 启动期有 route 失败（其余会话可用） |

## HTTP

| 路径 | 说明 |
|---|---|
| `GET /` | 主索引：输入 `pool.json` 的 `index.password` 后，按 conversation 展示前端登记的一键页面 |
| `GET /healthz` | 健康检查 |
| `GET /gateway/status` | 池状态（JSON） |
| `GET /gateway/mounts` | 当前 HTTP 挂载表（JSON） |
| `/f/*` | 前端动态挂载分发器 |

主索引密码为空时根页面返回 404；登录使用 HttpOnly 会话 Cookie，不把密码写入日志。
索引链接由前端在启动时登记，页面地址可以带各前端自己的 token，点击后无需再授权。

`SIGINT` / `SIGTERM`（Windows 额外支持 `SIGBREAK`）触发反序停机：前端 → Agent → 模型池。
