"""统一的语音错误类型。

调用方只需捕获 :class:`SpeechError`；CLI 按子类映射退出码。
"""

from __future__ import annotations


class SpeechError(Exception):
    """语音子系统错误基类。"""


class SpeechConfigError(SpeechError):
    """配置缺失或非法（含用法错误）。CLI 退出码 1。"""


class SpeechNetworkError(SpeechError):
    """网络不可达、非 2xx 响应或响应格式非法。CLI 退出码 2。"""


class SpeechRateLimitError(SpeechError):
    """上游限流（429）且重试耗尽。CLI 退出码 2。"""


class SpeechUnavailableError(SpeechError):
    """可选依赖未安装或外部服务不可用。CLI 退出码 2。"""
