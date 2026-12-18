# 后台任务 job

`job` 创建有限后台任务并立即返回。它永远启动独立进程，不复用 `execute` 的常驻
Shell / Python 会话；任务只属于当前 Agent 生命周期。

需要命令在后台继续跑、同时你还要继续做别的事时使用；需要前台结果或交互式会话时用
`execute`。`job` 不支持 PTY / 交互式逐键终端 / named service / 重启 / 跨 Agent 存活。

## 参数

```python
job(
    command: str,
    cwd: str = "",
    timeout: float | None = None,
    shell: str = "auto",
    language: str = "shell",
    reminder: str = "auto_major",
)
```

- `timeout`：省略 300s；`0` 不设 deadline；正数夹到 1..3600s。
- `shell` / `language`：与 `execute` 相同；Python 只能 `shell="auto"`。
- `reminder`：
  - `auto_major`（默认）：完成时按 `Bucket.MAJOR + Flag.AUTO` 提醒；Agent 空闲时
    开回合，忙碌时注入当前回合的安全点。
  - `environment`：按 `Bucket.ENVIRONMENT` 提醒；永不开回合，只在回合开始/安全点搭车。

返回：

```text
[Job: job_3]
[Status: running]
[Timeout: 300s]
[Reminder: auto_major]
完成/失败/取消会按 reminder 通知；需要时用 wait_for_job("job_3")。
```

## 查看与等待

```python
wait_for_job("job_3")           # 默认等 300s
wait_for_job("job_3", 0)        # 只取当前快照
wait_for_job("job_3", 10)       # 最多等 10s
```

等待不消费通知；通知和 `wait_for_job` 可以同时拿到同一结果。

`jobs://` 是控制面：

```text
jobs://job_3/overview.md   状态、命令首行、PID、deadline、exit、artifact
jobs://job_3/output.md     stdout 滚动尾部（256 KiB）
jobs://job_3/stderr.md     stderr 滚动尾部
jobs://job_3/stdin         写入原始 UTF-8；remove = 关闭 stdin
jobs://job_3/process       read 看进程状态；remove = 终止进程树
```

## stdin

```python
write_ops = await tool.write({"path": "jobs://job_3/stdin", "content": "hello\n"})
```

- 写入是**原样**的，不会自动补换行；空字符串只写 0 字节。
- 结束输入用 `remove jobs://job_3/stdin`，不要用空写入代替 EOF。
- 终态写入报错；stdin drain 超过 5s 返回“缓冲区已满”。

Python job 里用户代码可以直接 `input()` 读取 stdin。

## 终止与删除

- `remove jobs://job_3/process`：终止进程树，记录保留并进入 `cancelled`/`failed`。
- `remove jobs://job_3`：删除任务记录；运行中拒绝，要求先删 `process`。
- 删除记录不会删除已经落盘的 artifact。

## 输出与 artifact

输出超过 `ToolRuntime.max_output_chars` 时，完整 stdout/stderr 落到
`artifact://<id>`；`overview.md` 和完成通知会带引用。`output.md` / `stderr.md`
始终只是滚动尾部，不内联全文。要按关键词回查完整输出，用
`search(pattern, path="artifacts://")` 定位后 `read("artifacts://<id>:N-M")`；
不要指望从 `output.md` 尾部找回被滚掉的内容。

## 限制

- 同时运行上限 8；超过直接报错，不排队。
- 终态记录最多 64 条；超限淘汰最旧的非运行记录。
- 不支持 PTY、交互式逐键终端、named service、重启或跨 Agent 存活。
- 被执行的代码不能递归调用 `job`（桥的 `tool.call("job")` 被拒绝）。
