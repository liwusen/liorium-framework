"""``Frontend`` 协议：一个实例只管一条会话的收发。

```python
class MyFrontend:
    id = "mine"
    Config = MyConfig          # 可选
    async def start(self, handle: ConversationHandle) -> None: ...
    async def stop(self) -> None: ...
```
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .handle import ConversationHandle

__all__ = ["Frontend"]


@runtime_checkable
class Frontend(Protocol):
    """前端实例：``start()`` 拿句柄，``stop()`` 幂等且可被取消。"""

    id: str

    async def start(self, handle: ConversationHandle) -> None: ...  # pragma: no cover - 协议

    async def stop(self) -> None: ...  # pragma: no cover - 协议
