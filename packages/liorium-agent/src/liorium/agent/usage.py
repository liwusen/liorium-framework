"""Agent 级用量快照：当前上下文 + 持久累计。

``/usage`` 这类宿主命令需要一次性拿到两样口径不同的数据：

- **当前上下文占用**：checkpoint 里最近一条带 ``usage_metadata`` 的 AIMessage
  （与自动压缩判据同源，见 :func:`liorium.agent.runtime.usage.last_usage`）；
- **累计用量**：:class:`~liorium.agent.runtime.usage_ledger.UsageTotals`，跨压缩/重启。

两者都不做本地估算；``context_reported=False`` 表示 provider 没上报，宿主应显示
"未上报"而不是 ``0``。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .runtime.usage_ledger import UsageTotals


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """``LioriumAgent.usage()`` 的返回值。"""

    model: str = ""
    totals: UsageTotals = field(default_factory=UsageTotals)
    context_tokens: int = 0
    """最近一次 API 上报的上下文占用；``context_reported=False`` 时无意义。"""
    context_reported: bool = False
    context_window: int = 0
    """模型上下文窗口（0 = 宿主未配置）。"""
    compact_threshold: int = 0
    """自动压缩阈值（0 = 窗口未知，不会自动压缩）。"""
    context_stale: bool = False
    """压缩后尚未发生新的主模型调用；此时 ``context_tokens`` 不可展示。"""

    @property
    def remaining_tokens(self) -> int | None:
        """距自动压缩阈值还剩多少；窗口未知或压缩后待重报时返回 ``None``。"""
        if self.compact_threshold <= 0 or self.context_stale:
            return None
        return max(0, self.compact_threshold - self.context_tokens)

    @property
    def context_ratio(self) -> float | None:
        """当前上下文 / 窗口；窗口未知、未上报或压缩后待重报时返回 ``None``。"""
        if (
            self.context_window <= 0
            or not self.context_reported
            or self.context_stale
        ):
            return None
        return self.context_tokens / self.context_window


__all__ = ["UsageSnapshot"]
