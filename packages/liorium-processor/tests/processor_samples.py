"""测试用 Processor：极小真子进程，worker 通过本文件的绝对路径加载。

不要在用例里 import 后再登记：登记就发生在本模块 import 时，``loader`` 固定为
本文件的绝对路径，子进程才能按路径重新加载它。
"""

from __future__ import annotations

import json
import os
import time

from liorium.processor import Processor, ProcessorContext, register_processor

#: 子进程侧的加载入口（模块名在子进程里不存在，必须是文件路径）
LOADER = os.path.abspath(__file__)


class EchoProcessor(Processor):
    """最小可用 Processor：setup 留痕、invoke 回显。"""

    NAME = "TEST_ECHO"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0
    STOP_TIMEOUT = 5.0

    def setup(self, ctx: ProcessorContext) -> None:
        with (ctx.data_dir / "setup_runs.txt").open("a", encoding="utf-8") as fh:
            fh.write("setup\n")

    def start(self, ctx: ProcessorContext) -> None:
        ctx.log("echo 已 start")
        print("[echo] stdout 也能被采集")

    def invoke(self, ctx: ProcessorContext, data):
        with (ctx.data_dir / "invokes.txt").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False) + "\n")
        return {"echo": data}

    def stop(self, ctx: ProcessorContext) -> None:
        ctx.log("echo 已 stop")


class FingerprintProcessor(Processor):
    """setup 指纹随 config 变化，用来验证 marker 的重跑判定。"""

    NAME = "TEST_FINGERPRINT"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0

    def setup(self, ctx: ProcessorContext) -> None:
        with (ctx.data_dir / "setup_runs.txt").open("a", encoding="utf-8") as fh:
            fh.write("setup\n")

    def start(self, ctx: ProcessorContext) -> None:
        pass

    def invoke(self, ctx: ProcessorContext, data):
        return {"tag": ctx.config.get("tag")}

    def setup_fingerprint(self, config) -> str:
        return f"{self.SETUP_VERSION}:{config.get('tag', '')}"


class FailSetupProcessor(Processor):
    NAME = "TEST_FAIL_SETUP"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0

    def setup(self, ctx: ProcessorContext) -> None:
        raise ValueError("模型下载失败")

    def start(self, ctx: ProcessorContext) -> None:
        pass

    def invoke(self, ctx: ProcessorContext, data):
        return data


class FailStartProcessor(Processor):
    NAME = "TEST_FAIL_START"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        raise RuntimeError("权重文件损坏")

    def invoke(self, ctx: ProcessorContext, data):
        return data


class SlowStartProcessor(Processor):
    """start 慢于 START_TIMEOUT，用来验证启动超时。"""

    NAME = "TEST_SLOW_START"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 0.3

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        time.sleep(3.0)

    def invoke(self, ctx: ProcessorContext, data):
        return data


class BoomProcessor(Processor):
    """invoke 抛错：worker 必须存活。"""

    NAME = "TEST_BOOM"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        pass

    def invoke(self, ctx: ProcessorContext, data):
        if data == "boom":
            raise ValueError("输入不合法")
        return {"ok": data}


class CrashProcessor(Processor):
    """invoke 里直接退出进程，模拟 worker 崩溃。"""

    NAME = "TEST_CRASH"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        pass

    def invoke(self, ctx: ProcessorContext, data):
        if data == "die":
            os._exit(7)
        return {"ok": data}


class SlowProcessor(Processor):
    """invoke 可拖延，且带很短的 INVOKE_TIMEOUT。"""

    NAME = "TEST_SLOW"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0
    INVOKE_TIMEOUT = 0.5

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        pass

    def invoke(self, ctx: ProcessorContext, data):
        seq = int(data.get("seq", 0))
        with (ctx.data_dir / "seq.txt").open("a", encoding="utf-8") as fh:
            fh.write(f"start {seq}\n")
        time.sleep(float(data.get("sleep", 0.01)))
        with (ctx.data_dir / "seq.txt").open("a", encoding="utf-8") as fh:
            fh.write(f"end {seq}\n")
        return {"seq": seq}


class ConfigEchoProcessor(Processor):
    """回显 ctx.config，用来验证 config 冲突与按需重启。"""

    NAME = "TEST_CONFIG_ECHO"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        pass

    def invoke(self, ctx: ProcessorContext, data):
        return {"config": dict(ctx.config)}


class StreamProcessor(Processor):
    """流式长任务：有序产出、协作取消、setup 留痕。"""

    NAME = "TEST_STREAM"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0
    STOP_TIMEOUT = 5.0
    STREAM_QUEUE_SIZE = 4
    STREAM_CANCEL_TIMEOUT = 5.0

    def setup(self, ctx: ProcessorContext) -> None:
        with (ctx.data_dir / "setup_runs.txt").open("a", encoding="utf-8") as fh:
            fh.write("setup\n")

    def start(self, ctx: ProcessorContext) -> None:
        (ctx.data_dir / "pid.txt").write_text(str(os.getpid()), encoding="utf-8")

    def invoke(self, ctx: ProcessorContext, data):
        return {"config": dict(ctx.config), "pid": os.getpid()}

    def invoke_stream(self, ctx: ProcessorContext, data, cancel):
        count = int(data.get("count", 3))
        delay = float(data.get("sleep", 0.0))
        for index in range(count):
            if cancel.is_set():
                return
            if delay > 0:
                time.sleep(delay)
            yield {"i": index, "tag": ctx.config.get("tag"), "pid": os.getpid()}


class StubbornStreamProcessor(Processor):
    """取消位不理会（模拟原生调用阻塞）：只能靠父进程超时后强制 kill。"""

    NAME = "TEST_STREAM_STUBBORN"
    SETUP_TIMEOUT = 20.0
    START_TIMEOUT = 20.0
    STOP_TIMEOUT = 5.0
    STREAM_CANCEL_TIMEOUT = 0.3

    def setup(self, ctx: ProcessorContext) -> None:
        pass

    def start(self, ctx: ProcessorContext) -> None:
        (ctx.data_dir / "pid.txt").write_text(str(os.getpid()), encoding="utf-8")

    def invoke(self, ctx: ProcessorContext, data):
        return {"config": dict(ctx.config), "pid": os.getpid()}

    def invoke_stream(self, ctx: ProcessorContext, data, cancel):
        yield {"i": 0, "tag": ctx.config.get("tag")}
        time.sleep(float(data.get("hold", 30.0)))  # 故意不看 cancel
        yield {"i": 1, "tag": ctx.config.get("tag")}


_SAMPLE_CLASSES = (
    EchoProcessor,
    FingerprintProcessor,
    FailSetupProcessor,
    FailStartProcessor,
    SlowStartProcessor,
    BoomProcessor,
    CrashProcessor,
    SlowProcessor,
    ConfigEchoProcessor,
    StreamProcessor,
    StubbornStreamProcessor,
)

for _cls in _SAMPLE_CLASSES:
    register_processor(_cls, owner="test", loader=LOADER)
