"""核心端口（Protocol）：库与工具之间唯一允许的跨包契约。

``liorium-core`` 不 import ``liorium-vfs``，所以工具需要的非核心能力都以协议在这里声明，
真实实现在各自包里（例如 ``liorium.agent.turn.output_store.OutputStore`` 实现
``ArtifactStore``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable


@runtime_checkable
class ArtifactStore(Protocol):
    """工具输出的完整内容存储（LLM 只看到摘要 + artifact 引用）。"""

    def put(
        self,
        text: str,
        *,
        tool_name: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """存一段文本，返回 artifact id。"""
        ...

    def put_multimodal(self, payload: Mapping[str, Any], *, tool_name: str = "") -> str:
        """存一份多模态结果（``{"text": ..., "media": [...]}`` 或旧 ``images``），返回 artifact id。"""
        ...

    def put_media(
        self,
        kind: str,
        *,
        path: Any = None,
        data: bytes | None = None,
        mime: str = "",
        tool_name: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> str:
        """存一份图片 / 视频 / 音频，返回 artifact id。"""
        ...

    def get(self, artifact_id: str) -> Any:
        """取回完整记录（不存在返回 None）。"""
        ...

    def summary(self, artifact_id: str) -> str:
        """给模型的截断摘要（含 ``artifact://<id>`` 引用）。"""
        ...

    def exists(self, artifact_id: str) -> bool:
        ...


@runtime_checkable
class Clock(Protocol):
    """时钟端口。所有与播放/时限相关的判断都在宿主侧，这里只用于时间戳。"""

    def now(self) -> float:
        ...


@dataclass(frozen=True, slots=True)
class ToolDescriptor:
    """给桥 / 外部程序看的工具元信息（JSON 可序列化）。"""

    name: str
    description: str = ""
    schema: Mapping[str, Any] | None = None


@runtime_checkable
class HarnessPort(Protocol):
    """Agent 的只读/受控能力面：桥用它调用工具、看用量、发事件。

    刻意**不**包含 ``inject`` / ``push`` / ``completion`` / 子代理管理：
    这些会改变回合调度，不属于「代码里顺手调一下」的范畴。
    """

    def info(self) -> Mapping[str, Any]:
        """当前 Agent / 回合 / 工作区 / 模型等只读事实。"""
        ...

    def list_tools(self) -> Sequence[ToolDescriptor]:
        """当前 Agent **实际可见**的工具（已按 toolsets 过滤）。"""
        ...

    async def invoke_tool(
        self,
        name: str,
        args: Mapping[str, Any],
        *,
        allow_execute: bool = False,
    ) -> Any:
        """调用一个原始工具实现；未知工具时抛异常。

        ``allow_execute=True`` 只给受信 realm（如 Monitor）在**回合外**显式调用
        ``execute`` 使用；桥 / 被 execute 启动的子进程永远不传这个开关，因此
        ``execute`` 不会通过工具回调递归进入自身。
        """
        ...

    def emit(self, name: str, data: Mapping[str, Any]) -> None:
        """往事件流发一帧 ``realm``（不打断、不开回合）。"""
        ...

    def log(self, level: str, message: str, **fields: Any) -> None:
        """写一条宿主日志。"""
        ...

    async def usage(self) -> Mapping[str, Any]:
        """用量快照（JSON 化）。"""
        ...

    def status(self) -> Mapping[str, Any]:
        """Agent 状态快照（JSON 化）。"""
        ...


__all__ = ["ArtifactStore", "Clock", "HarnessPort", "ToolDescriptor"]
