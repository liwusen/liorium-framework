# liorium-core-tool

六个核心工具：`read` / `write` / `edit` / `search` / `find` / `execute`。

`execute` 支持常驻 Shell / Python 会话、超时、`reset`，以及给被执行的代码注入一个
回环桥（`tool` / `vfs` / `artifacts` / `harness`）。完整行为见 `docs/design/execute-runner.md`；
运行期文档挂在 `agent://docs/core/EXECUTE.md` 与 `agent://docs/core/BRIDGE.md`。
