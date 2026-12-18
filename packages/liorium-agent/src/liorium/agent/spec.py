"""``AgentSpec`` —— 可序列化的默认装配。

计划依据 §3.1 / §B2 / §3.9：

- spec 只装**能被读出来**的东西；模型实例 / 记忆实例 / VFS / 回调 / websocket /
  时钟 / 许可位一律走 ports；
- 指纹只覆盖结构（``model`` / ``prompt_sources`` / ``realms`` / ``toolsets`` /
  ``limits``），不覆盖 ``id``（身份）、``inbox_dir``（身份）、``boot``（宿主引导语）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from liorium.core.canonical import fingerprint
from liorium.core.errors import SpecError


@dataclass(frozen=True)
class Limits:
    """阈值。全部有默认值，宿主可只覆盖关心的项。"""

    max_turns: int = 500
    """单回合最多模型调用次数（防死循环）。"""

    recursion_limit: int = 1500
    """LangGraph 图递归上限。"""

    compact_threshold_ratio: float = 0.8
    """上下文占用超过 ``context_window * ratio`` 触发压缩。"""

    compact_keep_rounds: int = 3
    """压缩时保留的完整轮数（上限，不是下限）。"""

    compact_max_output_tokens: int = 4000
    """摘要调用输出上限；0 = 不设。"""

    compact_cost_control: bool = False
    """成本控制开关（默认关；打开后才裁剪输入并设输出上限）。"""

    compact_max_input_tokens: int = 0
    """成本控制下的输入上限；0 = 不设。"""

    max_tool_output_chars: int = 120
    """工具输出短于此且不含换行时不进 artifact（保持现状语义）。"""

    max_subagent_depth: int = 2
    """子代理递归深度上限。"""

    context_window: int = 0
    """模型上下文窗口（token）。0 = 未知，压缩只能用 API 上报值判定。"""

    def __post_init__(self) -> None:
        if self.max_turns <= 0:
            raise SpecError("Limits.max_turns 必须 > 0")
        if not 0 < self.compact_threshold_ratio <= 1:
            raise SpecError("Limits.compact_threshold_ratio 必须在 (0, 1]")
        if self.compact_keep_rounds < 1:
            raise SpecError("Limits.compact_keep_rounds 必须 >= 1")
        if self.context_window < 0:
            raise SpecError("Limits.context_window 不能为负")


@dataclass(frozen=True)
class ModalityOptions:
    """单个模态的请求期门控配置。"""

    enabled: bool = True
    """关闭后仍可保存和产生引用，但请求期替换为显式文本提示。"""

    file_api: bool = True
    """是否允许对该模态使用 Provider Files API；关闭或失败回退 inline。"""

    native: bool | None = None
    """原生输入能力覆盖；``None`` 使用模型能力元数据 / 内置格式矩阵。"""


@dataclass(frozen=True)
class ImageModalityOptions(ModalityOptions):
    """图片模态配置（额外支持 detail）。"""

    detail: str = "auto"
    """OpenAI 图片 detail；其它 provider 忽略。"""

    def __post_init__(self) -> None:
        if self.detail not in {"auto", "low", "high"}:
            raise SpecError("ImageModalityOptions.detail 必须是 auto / low / high")


@dataclass(frozen=True)
class MediaOptions:
    """图片 / 视频 / 音频三类媒体入站策略。"""

    image: ImageModalityOptions = field(default_factory=ImageModalityOptions)
    video: ModalityOptions = field(default_factory=ModalityOptions)
    audio: ModalityOptions = field(default_factory=ModalityOptions)
    max_request_bytes: int = 64 * 1024 * 1024
    """没有 Files API / 回退 inline 时的请求体预算；来自 provider 配置。"""

    def __post_init__(self) -> None:
        if self.max_request_bytes <= 0:
            raise SpecError("MediaOptions.max_request_bytes 必须 > 0")


@dataclass(frozen=True)
class BootSpec:
    """首次引导语。

    **库不自动执行**（计划 §F7 / §3.9）：``start()`` 绝不调模型；
    宿主拿到这条消息后自己决定要不要 ``push(boot.message, id=...)``。
    """

    message: str | None = None


@dataclass(frozen=True)
class RealmSpec:
    """一个 realm 的声明。``config`` 进指纹，所以必须可序列化。"""

    id: str
    config: Mapping[str, Any] = field(default_factory=dict)
    requires: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.id:
            raise SpecError("RealmSpec.id 不能为空")
        object.__setattr__(self, "config", dict(self.config))
        object.__setattr__(self, "requires", tuple(self.requires))
        try:
            fingerprint(self.config)
        except TypeError as exc:  # 不可序列化配置会污染指纹
            raise SpecError(f"realm {self.id!r} 的 config 不可序列化: {exc}") from exc

    @property
    def params(self) -> Mapping[str, Any]:
        """旧名只读别名（2026-11-14 起统一叫 ``config``）。"""
        return self.config


@dataclass(frozen=True)
class AgentSpec:
    """一个 Agent 的默认装配。

    ``workspace_root`` 为 None 时等于 ``inbox_dir``（计划 §3.9）。
    """

    id: str
    inbox_dir: Path
    model: str
    """不透明标签（``provider::model``），只进指纹与日志；实例由 ``model_factory`` 提供。"""
    prompt_sources: tuple[str, ...] = ()
    """prompt 文件路径，按序拼接；相对路径相对于 ``inbox_dir``。"""
    realms: tuple[RealmSpec, ...] = ()
    toolsets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """工具子集，**由 realm 解释**：`"default"` 键目前归 `core` realm（`CoreToolRealm`）读，
    用来筛核心工具名。Agent 自己不再读它（2026-11-08：Agent 不添加任何工具）。"""
    limits: Limits = field(default_factory=Limits)
    media: MediaOptions = field(default_factory=MediaOptions)
    boot: BootSpec | None = None
    workspace_root: Path | None = None

    def __post_init__(self) -> None:
        if not self.id:
            raise SpecError("AgentSpec.id 不能为空")
        object.__setattr__(self, "inbox_dir", Path(self.inbox_dir))
        if self.workspace_root is not None:
            object.__setattr__(self, "workspace_root", Path(self.workspace_root))
        object.__setattr__(self, "prompt_sources", tuple(str(p) for p in self.prompt_sources))
        object.__setattr__(self, "realms", tuple(self.realms))
        object.__setattr__(
            self,
            "toolsets",
            {str(k): tuple(str(t) for t in v) for k, v in self.toolsets.items()},
        )
        seen: set[str] = set()
        for r in self.realms:
            if not isinstance(r, RealmSpec):
                raise SpecError(f"realms 里出现非 RealmSpec: {r!r}")
            if r.id in seen:
                raise SpecError(f"realm id 重复: {r.id!r}")
            seen.add(r.id)
        for name in self.toolsets:
            if not name:
                raise SpecError("toolset 名字不能为空")

    # -- 派生 -----------------------------------------------------------

    @property
    def effective_workspace_root(self) -> Path:
        return self.workspace_root if self.workspace_root is not None else self.inbox_dir

    @property
    def realm_ids(self) -> tuple[str, ...]:
        return tuple(r.id for r in self.realms)

    def realm(self, realm_id: str) -> RealmSpec:
        for r in self.realms:
            if r.id == realm_id:
                return r
        raise SpecError(f"spec 里没有 realm: {realm_id!r}")

    # -- 指纹 -----------------------------------------------------------

    def fingerprint(self) -> str:
        """结构指纹（计划 §4.2）：排除身份与 boot。"""
        return fingerprint(
            {
                "model": self.model,
                "prompt_sources": self.prompt_sources,
                "realms": self.realms,
                "toolsets": self.toolsets,
                "limits": self.limits,
                "media": self.media,
            }
        )

    def part_fingerprints(self) -> dict[str, str]:
        """每个可差量替换部件的指纹（``apply()`` 只重建变化的部件）。"""
        return {
            "model": fingerprint(self.model),
            "prompt": fingerprint(self.prompt_sources),
            "realms": fingerprint(self.realms),
            "toolsets": fingerprint(self.toolsets),
            "limits": fingerprint(self.limits),
            "media": fingerprint(self.media),
        }

    # -- 变换 -----------------------------------------------------------

    def with_realms(self, realms: tuple[RealmSpec, ...]) -> AgentSpec:
        return replace(self, realms=realms)

    def with_toolsets(self, toolsets: Mapping[str, tuple[str, ...]]) -> AgentSpec:
        return replace(self, toolsets=toolsets)

    def with_limits(self, limits: Limits) -> AgentSpec:
        return replace(self, limits=limits)

__all__ = [
    "AgentSpec",
    "BootSpec",
    "ImageModalityOptions",
    "Limits",
    "MediaOptions",
    "ModalityOptions",
    "RealmSpec",
]
