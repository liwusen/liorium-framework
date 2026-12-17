"""``stream`` execute 模块：Agent 可调用的白名单外壳。

只做参数形状校验，业务在 :class:`~liorium.video.realm.StreamRealm`。方法表被
``ExecuteModuleRegistry`` 注册到 ``core.execute`` 的 ``stream`` 名字下：

```python
watch = await stream.watch("screen://0", profile="screen", options={...})
result = await stream.process("file:///D:/media/demo.mp4", profile="generic")
await stream.unwatch(watch["watch_id"])
```

不提供 ``configure`` / ``read``：改参先 unwatch 再重建，读图统一走 VFS ``read``。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注，避免与 realm 循环导入
    from .realm import StreamRealm


def _usage_error(message: str) -> Exception:
    from .realm import StreamUsageError  # noqa: PLC0415 - 运行时再解析，避免循环导入

    return StreamUsageError(message)


def _options(options: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if options is None:
        return None
    if not isinstance(options, Mapping):
        raise _usage_error("options 必须是对象（profile 之外的深合并且未知字段拒绝）")
    return dict(options)


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _usage_error(f"{label} 必须是非空字符串")
    return value.strip()


class StreamAPI:
    """execute 模块 ``stream`` 的方法白名单。"""

    def __init__(self, realm: StreamRealm) -> None:
        self._realm = realm

    def methods(self) -> dict[str, Any]:
        return {
            "watch": self.watch,
            "process": self.process,
            "unwatch": self.unwatch,
            "status": self.status,
            "list": self.list,
            "profiles": self.profiles,
        }

    async def watch(
        self,
        uri: str,
        profile: str = "generic",
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """订阅一个持续视频源（camera / screen / 网络流）；不等待首个片段。

        返回 ``watch_id`` 与 ``stream://watches/<id>/`` 地址。同一来源已有活动 watch
        时整次拒绝（错误包含现有 watch_id）。
        """

        return await self._realm.watch(
            _text(uri, "uri"),
            profile=_text(profile, "profile"),
            options=_options(options),
        )

    async def process(
        self,
        uri: str,
        profile: str = "generic",
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """离线处理一个本地有限视频文件，返回 ``stream://results/<id>/manifest.json``。

        不触发任何实时通知；ASR 全部完成或明确失败后一次返回。
        """

        return await self._realm.process(
            _text(uri, "uri"),
            profile=_text(profile, "profile"),
            options=_options(options),
        )

    async def unwatch(self, watch_id: str) -> dict[str, Any]:
        """强制取消一个活动 watch：停止采集、取消流式调用、回收实例；已发布片段保留。"""

        return await self._realm.unwatch(_text(watch_id, "watch_id"))

    async def status(self, watch_id: str) -> dict[str, Any]:
        """一个 watch 的当前状态（活动或已停止）；高频进度只在这里与 status.json。"""

        return await self._realm.status(_text(watch_id, "watch_id"))

    async def list(self) -> list[dict[str, Any]]:
        """本 Agent 的活动 watch（每个 watch 有独立源 / 时间轴 / 队列）。"""

        return await self._realm.list()

    async def profiles(self) -> dict[str, Any]:
        """内置 Profile、可调字段与宿主硬上限（Agent 只能往下调）。"""

        return await self._realm.profiles()


__all__ = ["StreamAPI"]
