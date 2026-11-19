"""识别第一个发消息的人：打印 wxid 后退出（**不写游标**，消息仍留给 gateway 处理）。

用途：`pool.json` 的 `routes[].conversation` 需要真实 `from_user_id`。手动看 DEBUG 日志
也可以（“未路由的发送者 …”），但这是更直接的方式：

    liorium-wechat recognize --account test
    wxid: o9cq80…@chat
    message_id: 123456
    text: 你好
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from . import protocol
from .login import LoginError
from .store import Credentials, load_credentials, load_cursor

__all__ = ["RecognizeTimeout", "RecognizedMessage", "recognize"]


class RecognizeTimeout(LoginError):
    """在超时时间内没有收到任何用户消息。"""


@dataclass(frozen=True, slots=True)
class RecognizedMessage:
    peer: str
    message_id: str
    text: str = ""
    group_id: str | None = None


async def recognize(
    account: str,
    *,
    root: str | Path | None = None,
    timeout: float = 120.0,
    poll_interval: float = 0.0,
    http: httpx.AsyncClient | None = None,
    output: Callable[[str], None] = print,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> RecognizedMessage:
    """长轮询第一条用户消息并打印其 wxid；不持久化游标。"""
    credentials = load_credentials(account, root)
    if credentials is None:
        raise LoginError(f"账号 {account!r} 没有凭证；先运行 liorium-wechat login")
    own_http = http is None
    client = http or httpx.AsyncClient(timeout=timeout)
    cursor = load_cursor(account, root) or ""
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RecognizeTimeout(f"{timeout:.0f}s 内没有收到任何用户消息")
            try:
                payload = await _getupdates(
                    client,
                    credentials,
                    cursor,
                    timeout=min(protocol.DEFAULT_LONGPOLL_MS / 1000.0 + 10.0, remaining),
                )
            except httpx.TimeoutException as exc:
                if time.monotonic() >= deadline - 0.05:
                    raise RecognizeTimeout(
                        f"{timeout:.0f}s 内没有收到任何用户消息"
                    ) from exc
                # 服务端长轮询窗口到期、但总超时还没到：继续下一轮。
                continue
            if protocol.token_invalid(payload):
                raise LoginError("token 已失效（-14）；请重新运行 liorium-wechat login --force")
            ret = protocol.ret_of(payload)
            if ret != 0:
                raise LoginError(f"getupdates ret={ret}")
            new_cursor = payload.get("get_updates_buf")
            if isinstance(new_cursor, str) and new_cursor:
                cursor = new_cursor
            for message in payload.get("msgs") or []:
                found = _first_user_message(message)
                if found is None:
                    continue
                output(f"wxid: {found.peer}")
                output(f"message_id: {found.message_id}")
                if found.group_id:
                    output(f"group_id: {found.group_id}")
                if found.text:
                    preview = found.text.replace("\n", " ")[:80]
                    output(f"text: {preview}")
                return found
            if poll_interval > 0:
                await sleep(poll_interval)
    finally:
        if own_http:
            await client.aclose()


def _first_user_message(message: Any) -> RecognizedMessage | None:
    if not isinstance(message, dict):
        return None
    if message.get("message_type") != 1:
        return None
    if message.get("message_state") == 1:
        return None
    peer = str(message.get("from_user_id") or "")
    if not peer:
        return None
    message_id = str(message.get("message_id") or message.get("seq") or "")
    group_id = str(message["group_id"]) if message.get("group_id") else None
    texts: list[str] = []
    for item in message.get("item_list") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == 1:
            value = (item.get("text_item") or {}).get("text")
        elif item.get("type") == 3:
            value = (item.get("voice_item") or {}).get("text")
        else:
            value = None
        if isinstance(value, str) and value:
            texts.append(value)
    return RecognizedMessage(
        peer=peer, message_id=message_id, text="\n".join(texts), group_id=group_id
    )


async def _getupdates(
    http: httpx.AsyncClient,
    credentials: Credentials,
    cursor: str,
    *,
    timeout: float,
) -> dict[str, Any]:
    base = (credentials.baseurl or protocol.BASE_URL).rstrip("/")
    response = await http.post(
        f"{base}/ilink/bot/getupdates",
        json={"get_updates_buf": cursor, "base_info": protocol.base_info()},
        headers=protocol.headers(credentials.bot_token),
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise LoginError("getupdates 返回了非对象")
    return data
