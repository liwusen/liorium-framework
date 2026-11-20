"""frontend / realm 的配置对象（都是 pydantic，``extra="forbid"``）。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["NimbleFrontendConfig", "NimbleRealmConfig"]


class NimbleFrontendConfig(BaseModel):
    """``frontends[].config``：传输层（HTTP / tunnel）。"""

    model_config = ConfigDict(extra="forbid")

    tunnel: bool = True
    """``False`` ⇒ 不启动 Cloudflare Quick Tunnel，链接始终是本地地址。"""

    public_url: str = ""
    """外部已提供的公网基址（反向代理 / 固定 tunnel）；非空时不再启动 cloudflared。"""

    cloudflared_path: str = ""
    """显式指定 cloudflared 可执行文件；空 = 环境变量 / PATH / 下载缓存。"""

    auto_download: bool = True
    """找不到 cloudflared 时是否自动下载固定版本到 ``~/.liorium/bin/``。"""

    github_proxy: str = ""
    """GitHub 镜像前缀（如 ``https://gh-proxy.com/``）；空 = 直连 GitHub。"""

    tunnel_timeout: float = Field(default=20.0, gt=0)
    """等待 ``*.trycloudflare.com`` 地址的最长秒数；超时退回本地地址。"""

    host: str = "127.0.0.1"
    """HTTP 监听地址。改成 ``0.0.0.0`` 会绕过 tunnel 直接暴露，启动时记 warning。"""

    port: int = Field(default=0, ge=0, le=65535)
    """``0`` = 临时端口。"""

    max_message_bytes: int = Field(default=64 * 1024, ge=1024)
    """页面单条消息上限（字节）。"""

    wake_debounce_ms: int = Field(default=500, ge=0)
    """同一窗口内 ``wake=true`` 的合并窗口；期间只把第一条当作唤醒。"""


class NimbleRealmConfig(BaseModel):
    """``realms[].config``：域层（窗口 / 生命周期）。"""

    model_config = ConfigDict(extra="ignore")

    default_lifespan: int = Field(default=1800, ge=1)
    """``show_nimble_window`` 未显式给 lifespan 时的默认秒数。"""

    max_windows: int = Field(default=16, ge=1)
    """同一 Agent 同时打开的窗口上限；超出时工具报错，不静默淘汰旧窗口。"""
