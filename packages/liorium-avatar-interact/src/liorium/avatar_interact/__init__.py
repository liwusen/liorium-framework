"""Liorium Live2D 语音交互：表演 realm、VAD Processor、live 页面前端与独立 CLI。

```python
from liorium.avatar_interact import AvatarFrontend, AvatarRealm, VadProcessor
```

- :class:`AvatarRealm`：六个 agent 工具 + 能力上报 + 交互分级（``id="avatar"``）；
- :class:`AvatarFrontend`：FastAPI 子应用 + WebSocket 协议 v1 + TTS/ASR/VAD 端点；
- :class:`VadProcessor`：silero-vad（512 samples @ 16k）的 Processor 实现。
"""

from __future__ import annotations

from .app import build_router
from .frontend import AvatarConfig, AvatarFrontend, ClientConn, VadConfig
from .realm import AvatarRealm
from .vad import VadProcessor, register_vad_processor

__all__ = [
    "AvatarConfig",
    "AvatarFrontend",
    "AvatarRealm",
    "ClientConn",
    "VadConfig",
    "VadProcessor",
    "build_router",
    "register_vad_processor",
]
