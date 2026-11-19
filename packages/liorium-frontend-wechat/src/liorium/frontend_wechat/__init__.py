"""``liorium.frontend_wechat`` —— 微信前端（官方 iLink Bot API）。

```python
# profile.json
"frontends": [
  { "id": "wx", "source": "liorium.frontend_wechat:WechatFrontend",
    "config": { "account": "bot1" } }
]
```

登录：``liorium-wechat login --account bot1``；运行：``liorium-gateway --pool pool.json``。
设计依据：``docs/design/pool.md`` §8。
"""

from __future__ import annotations

from .cache import get_client, release_client, reset_clients
from .client import ClientConfig, WechatClient, WechatError
from .frontend import WechatConfig, WechatFrontend, make_wechat_frontend
from .login import LoginError, login, probe_token
from .recognize import RecognizeTimeout, RecognizedMessage, recognize
from .store import Credentials, load_credentials, load_cursor

__all__ = [
    "ClientConfig",
    "Credentials",
    "LoginError",
    "RecognizeTimeout",
    "RecognizedMessage",
    "WechatClient",
    "WechatConfig",
    "WechatError",
    "WechatFrontend",
    "get_client",
    "load_credentials",
    "load_cursor",
    "login",
    "make_wechat_frontend",
    "probe_token",
    "recognize",
    "release_client",
    "reset_clients",
]
