# 桥（liorium-bridge）

桥只存在于 `execute` 启动的进程里，已经由宿主注入；你不需要自己启动或配置。
当你在 `execute` 的脚本中需要读写 VFS、调用当前 Agent 的工具、记录日志、发事件或
查用量时使用它；不要在普通工具调用里使用桥。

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
await artifacts.put_image(base64_str, mime="image/png")

# 本次 execute 的图片：校验后自动并入工具结果（Python cell 内）
await toolMMOutput.put(base64_str)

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
- 请求 / 响应各 16 MiB，单次 RPC 默认 3600s（可用 LIORIUM_BRIDGE_TIMEOUT 调整）。
- `toolMMOutput.put` / `artifacts.put_image` 接受裸 base64 或 `data:` URL；单张原始图片
  上限 8 MiB，必须可解析为 PNG/JPEG/GIF/BMP/WebP，声明 MIME 与实际格式不符会拒绝。
- 只绑 `127.0.0.1`，token 只经环境变量传递。
- 子进程 stdout/stderr、桥请求/响应与 Python cell 环境统一 UTF-8（`PYTHONUTF8=1` /
  `PYTHONIOENCODING=utf-8`）；解码不按系统代码页猜测。需要完整 Unicode 的 Shell
  命令用默认 PowerShell；显式 cmd 仍受其控制台代码页限制。
- `tool.list` 只列当前 Agent 实际可见的工具（子代理 `toolsets` 过滤后）。
