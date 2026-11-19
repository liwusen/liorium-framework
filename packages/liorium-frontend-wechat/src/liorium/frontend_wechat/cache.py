"""按账号共享的客户端缓存（引用计数）。

多个会话（不同 peer / 不同 profile）共用同一个 Bot 时，长轮询只能有一份：
本模块负责“第一个前端启动时拉起客户端，最后一个停止时关掉”。框架不提供缓存原语，
这是前端包自己的实现细节（``docs/design/frontend.md`` §7）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from .client import ClientConfig, WechatClient

__all__ = ["get_client", "release_client", "reset_clients"]

_LOG = logging.getLogger("liorium.frontend.wechat")

_LOCK = asyncio.Lock()
_CACHE: dict[str, "_Entry"] = {}


@dataclass
class _Entry:
    client: WechatClient
    refs: int
    signature: tuple[object, ...]


def _signature(config: ClientConfig) -> tuple[object, ...]:
    return (config.base_url, str(config.root), config.replay_backlog)


async def get_client(config: ClientConfig) -> WechatClient:
    """取（必要时创建并启动）账号客户端，引用计数 +1。"""
    async with _LOCK:
        entry = _CACHE.get(config.account)
        if entry is not None:
            if entry.signature != _signature(config):
                _LOG.warning(
                    "账号 %s 已存在客户端，但配置不同（沿用先启动的那份）", config.account
                )
            entry.refs += 1
            return entry.client
        client = WechatClient(config)
        await client.start()
        _CACHE[config.account] = _Entry(client=client, refs=1, signature=_signature(config))
        return client


async def release_client(client: WechatClient) -> None:
    """引用计数 -1；归零时停掉轮询并移出缓存。"""
    async with _LOCK:
        entry = _CACHE.get(client.config.account)
        if entry is None or entry.client is not client:
            return
        entry.refs -= 1
        if entry.refs > 0:
            return
        _CACHE.pop(client.config.account, None)
    await client.stop()


async def reset_clients() -> None:
    """测试/宿主退出用：停掉全部客户端并清空缓存。"""
    async with _LOCK:
        clients = [entry.client for entry in _CACHE.values()]
        _CACHE.clear()
    for client in clients:
        await client.stop()
