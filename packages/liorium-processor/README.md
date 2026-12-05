# liorium-processor

把重计算（模型加载、量化、图片处理……）放进**受管子进程**：父进程只持有句柄，
子进程崩溃不会带走 Agent；setup 结果用 marker 落盘，配置指纹决定是否重跑。

从 FaustBot 的 `faust_backend/processors` 迁移（作者授权 GPL→MIT，见仓库 `NOTICE`）。
本包**没有任何内置 Processor**：类在 import 时显式 `register_processor(cls)`。

```python
from liorium.processor import Processor, ProcessorContext, register_processor


class Echo(Processor):
    NAME = "ECHO"

    def start(self, ctx: ProcessorContext) -> None:
        ctx.log("echo 就绪")

    def invoke(self, ctx: ProcessorContext, data):
        return {"echo": data}


register_processor(Echo)
```

调用方用 `invoke_processor("ECHO", {...}, requirer="my-plugin")`，或自己
`get_processor_manager().require(...)` 借出 lease 做长生命周期调用。

## 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `LIORIUM_HOME` | `~/.liorium` | 数据根的上层 |
| `LIORIUM_PROCESSOR_DATA` | `$LIORIUM_HOME/data` | ProcessorData 根 |
| `LIORIUM_PROCESSOR_PRUNE_INTERVAL` | `300` | 闲置回收扫描间隔（秒，0=关） |
| `LIORIUM_PROCESSOR_IDLE_TIMEOUT` | `600` | 无引用多久后回收（秒） |

worker 用 `sys.executable <package>/worker.py` 启动，`cwd` 默认 `Path.cwd()`
（`LIORIUM_PROCESSOR_WORKER_CWD` 可覆盖）。
