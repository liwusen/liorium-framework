# liorium-core-tool

核心工具：`read` / `write` / `edit` / `search` / `find` / `execute` / `remove` / `job`。

`execute` 只做前台常驻 Shell / Python 会话、超时、`reset`，以及给被执行的代码注入一个
回环桥（`tool` / `vfs` / `artifacts` / `harness` / `toolMMOutput`）。后台任务用 `job`（自动附带
`wait_for_job`）；删除真实文件和 VFS 节点用 `remove`。完整行为见
`docs/design/execute-runner.md`；运行期文档挂在 `agent://docs/core/EXECUTE.md`、
`agent://docs/core/JOBS.md` 与 `agent://docs/core/BRIDGE.md`。
