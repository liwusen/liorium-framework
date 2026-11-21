# 桥（liorium-bridge）

桥只存在于 `execute` 启动的进程里。宿主注入：

```
LIORIUM_BRIDGE_URL=http://127.0.0.1:<port>/rpc
LIORIUM_BRIDGE_TOKEN=<随机 token>
LIORIUM_BRIDGE_SESSION=<宿主会话 id>
PYTHONPATH=<客户端目录>:...
PATH=<启动器目录>:...
```

## Python

内核预置 async 代理：

```python
await tool.list()
await tool.call("read", {"path": "agent://notes/a.md"})
await tool.read({"path": "agent://notes/a.md"})   # 等价于 tool.call("read", ...)

await vfs.stat("agent://notes")
await vfs.list("agent://")
await vfs.find("*.md", "agent://notes")
await vfs.tree("agent://", max_depth=2)
await vfs.read_text("agent://notes/a.md")
await vfs.read_bytes("agent://notes/a.bin")       # -> bytes
await vfs.write_text("agent://notes/b.md", "hello")
await vfs.write_bytes("agent://notes/b.bin", b"\x00")
await vfs.edit_text("agent://notes/a.md", "old", "new")
await vfs.mkdir("agent://notes/sub")
await vfs.remove("agent://notes/b.md")
await vfs.remove("agent://notes/old", recursive=True)  # -> {"removed": bool, "message": str}

await artifacts.get("abc")
await artifacts.summary("abc")
await artifacts.exists("abc")
await artifacts.put("text", tool_name="my-script")

await harness.info()
await harness.log("info", "hello", step=1)
await harness.emit("my.event", {"value": 1})
await harness.usage()
await harness.status()
```

`tool.*` 返回原始工具结果（不经过 OutputStore 摘要）；`execute` / `job` 递归调用被拒绝。

## Shell

```sh
liorium-bridge --help
liorium-bridge tool list
liorium-bridge tool call read '{"path":"agent://notes/a.md"}'
liorium-bridge vfs read-text agent://notes/a.md
liorium-bridge vfs write-text agent://notes/b.md hello
liorium-bridge vfs find '*.md' agent://notes
liorium-bridge vfs remove agent://notes/old --recursive
liorium-bridge artifacts summary abc
liorium-bridge harness info
liorium-bridge rpc vfs.stat '{"path":"agent://"}'
```

`--json` 输出完整 JSON（放在子命令前）。

## 约束

- VFS 路径只接受 `scheme://`；裸路径 / `file://` 会报错。
- 请求 / 响应各 16 MiB，单次 RPC 300s。
- 只绑 `127.0.0.1`，token 只经环境变量传递。
- `tool.list` 只列当前 Agent 实际可见的工具（子代理 `toolsets` 过滤后）。
