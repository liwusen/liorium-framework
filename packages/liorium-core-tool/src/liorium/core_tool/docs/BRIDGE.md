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
await vfs.search("foo", "agent://notes")          # -> {hits:[{path, display, line, text}], truncated}
await vfs.search("Traceback", "artifacts://")     # 回查所有工具输出（含未截断的）
await vfs.search("打呼噜", "memories://")          # 完整遍历，不受 list_limit 截断
await vfs.tree("agent://", max_depth=2)
await vfs.read_text("agent://notes/a.md")
await vfs.read_bytes("agent://notes/a.bin")       # -> bytes
await vfs.write_text("agent://notes/b.md", "hello")
await vfs.write_bytes("agent://notes/b.bin", b"\x00")
await vfs.edit_text("agent://notes/a.md", "old", "new")
await vfs.mkdir("agent://notes/sub")
await vfs.remove("agent://notes/b.md")
await vfs.remove("agent://notes/old", recursive=True)  # -> {"removed": bool, "message": str}

await artifacts.list()              # [{id, uri, tool_name, content_type, media_count, size}]
await artifacts.get("abc")
await artifacts.summary("abc")
await artifacts.exists("abc")
await artifacts.put("text", tool_name="my-script")
await artifacts.put_media("/abs/path/clip.mp4", mime="video/mp4")
await artifacts.get("abc")          # 含 media: [{kind, mime, bytes}]，不含 base64

# 本次 execute 的媒体：校验后自动并入工具结果（Python cell 内）
await toolMMOutput.put(base64_str, mime="image/png")   # 图片可省略 mime；音视频必须给
await toolMMOutput.putFile("clip.mp4", mime="video/mp4")  # 相对路径按当前 cwd 解析；不删除源文件

await harness.info()                # 含 mounts: ['/artifacts', '/memories', ...]
await modules.names()               # 能力包注册的 execute 模块名（agile / equeue / stream / araya …）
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
liorium-bridge vfs search 'Traceback' artifacts:// --max-results 20
liorium-bridge vfs remove agent://notes/old --recursive
liorium-bridge artifacts list
liorium-bridge artifacts summary abc
liorium-bridge artifacts put-media /abs/path/clip.mp4 --mime video/mp4
liorium-bridge harness info
liorium-bridge rpc vfs.stat '{"path":"agent://"}'
```

`--json` 输出完整 JSON（放在子命令前）。

## 约束

- VFS 路径只接受 `scheme://`；裸路径 / `file://` 会报错。`artifact://` / `memory://` /
  `skill://` / `sourceCode://` 等单数别名与复数挂载点等价；写入未挂载的 scheme 会被拒绝。
- `vfs.find` 默认遵守搜索标记（`agent://` 跳过状态投影与 `/artifacts`、`/memories` 子树）；
  显式把 `artifacts://` / `memories://` 作为根会进入；`include_projected=True` 可关闭剪枝。
- 所有工具输出都在 `artifacts://`（VFS `/artifacts`），包括未被截断的；`vfs.search` 对
  `artifacts://` 返回 `{hits:[{path, display, line, text}], truncated, pattern, root}`，
  `agent://` 不会把历史输出混进结果。`memories://` 用完整子节点列表遍历，不受 `list_limit` 截断。
- 请求 / 响应各 16 MiB，单次 RPC 默认 3600s（可用 LIORIUM_BRIDGE_TIMEOUT 调整）。
- `artifacts.put_media` 只接受绝对路径；桥校验普通文件、文件头签名、声明 MIME 与后缀，
  返回 `{id, uri, kind, mime, bytes}`。大小上限：图片 8 MiB、音频 64 MiB、视频 256 MiB。
  图片需 Pillow 可解码（PNG/JPEG/GIF/BMP/WebP；SVG 不支持），音视频只校验容器签名，
  不做完整解码；MIME 为空时只允许图片，音频/视频必须显式提供 `mime`。
- `toolMMOutput.put(base64_str, mime="")` 在 Python 侧解码并写入宿主注入的
  `LIORIUM_BRIDGE_STAGING` 暂存目录，再让桥以 `cleanup=True` 校验并移入 OutputStore；
  `putFile(path, mime="")` 直接让桥复制源文件（不移动、不删除）。媒体不会经桥 RPC 传字节。
- `cleanup=True` 只允许删除 `LIORIUM_BRIDGE_STAGING` 内的暂存文件；桥关闭时清理暂存目录。
- 只绑 `127.0.0.1`，token 只经环境变量传递。
- 子进程 stdout/stderr、桥请求/响应与 Python cell 环境统一 UTF-8（`PYTHONUTF8=1` /
  `PYTHONIOENCODING=utf-8`）；解码不按系统代码页猜测。需要完整 Unicode 的 Shell
  命令用默认 PowerShell；显式 cmd 仍受其控制台代码页限制。
- `tool.list` 只列当前 Agent 实际可见的工具（子代理 `toolsets` 过滤后）。
