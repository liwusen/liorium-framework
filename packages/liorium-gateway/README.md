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

没有 HTTP 管理面、没有 webhook 回调：状态看日志，或嵌入方直接调 `AgentPool.status()`。
`SIGINT` / `SIGTERM`（Windows 额外支持 `SIGBREAK`）触发反序停机：前端 → Agent → 模型池。
