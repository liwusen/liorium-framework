"""iLink Bot API 的协议常量与报文构造（官方 ``Tencent/OpenClaw-Weixin`` 文档）。

这里只放**纯函数**：请求头、``base_info``、文本消息、ret/errcode 提取、脱敏。
网络与状态在 :mod:`liorium.frontend_wechat.client`。
"""

from __future__ import annotations

import base64
import json
import random
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
APP_ID = "bot"
"""``iLink-App-Id``；官方协议固定为 ``bot``。"""

CHANNEL_VERSION = "3.0.1/liorium-1.0.0-rc.1"
"""``channel_version``：前三位必须是官方插件版本（3.x.x），宿主版本只能放后缀。"""

CLIENT_VERSION = 0x00030001
"""``iLink-App-ClientVersion`` 的整数值（``0x00MMNNPP``）。"""

LOGIN_BOT_TYPE = 3
DEFAULT_LONGPOLL_MS = 35_000
"""``get_qrcode_status`` / ``getupdates`` 的服务端长轮询窗口。"""

TOKEN_INVALID_ERRCODES = frozenset({-14})
"""``-14``：Bot 被删除/解绑，需要重新扫码。"""

MEDIA_TYPES = {"image": 1, "video": 2, "file": 3, "audio": 4}
"""``getuploadurl.media_type``：1 图 / 2 视频 / 3 文件 / 4 语音。"""

ITEM_TYPES = {"image": 2, "video": 5, "file": 4}
"""``MessageItem.type``：2 图 / 4 文件 / 5 视频（语音出站按文件发）。"""

VOICE_SUFFIX = {
    1: "pcm",
    2: "adpcm",
    3: "feature",
    4: "speex",
    5: "amr",
    6: "silk",
    7: "mp3",
    8: "ogg",
}
"""``voice_item.encode_type`` → 文件后缀。"""

_TOKEN_HINT = re.compile(
    r"(bot_token|context_token|authorization)[\"':=\s]+[^\s,;\"'}]+", re.I
)


def redact(text: str) -> str:
    """把日志里的凭证类字段换成 ``***``。"""
    return _TOKEN_HINT.sub(r"\1=***", str(text))


def uin_header() -> str:
    """``X-WECHAT-UIN``：随机 uint32 十进制字符串再做 base64。"""
    return base64.b64encode(str(random.getrandbits(32)).encode("utf-8")).decode("ascii")


def headers(token: str | None = None, *, uin: str | None = None) -> dict[str, str]:
    out: dict[str, str] = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": uin or uin_header(),
        "iLink-App-Id": APP_ID,
        "iLink-App-ClientVersion": str(CLIENT_VERSION),
    }
    if token:
        out["Authorization"] = f"Bearer {token}"
    return out


def base_info(channel_version: str = CHANNEL_VERSION, bot_agent: str = "liorium") -> dict[str, str]:
    return {"channel_version": channel_version, "bot_agent": bot_agent}


def item_message(
    *,
    to_user_id: str,
    item: Mapping[str, Any],
    context_token: str | None,
    client_id: str,
    channel_version: str = CHANNEL_VERSION,
) -> dict[str, Any]:
    """任意 ``MessageItem`` 的出站报文（``sendmessage``）。"""
    message: dict[str, Any] = {
        "to_user_id": to_user_id,
        "client_id": client_id,
        "message_type": 2,
        "message_state": 2,
        "item_list": [dict(item)],
        "base_info": base_info(channel_version),
    }
    if context_token:
        message["context_token"] = context_token
    return {"msg": message, "base_info": base_info(channel_version)}


def text_message(
    *,
    to_user_id: str,
    text: str,
    context_token: str | None,
    client_id: str,
    channel_version: str = CHANNEL_VERSION,
) -> dict[str, Any]:
    return item_message(
        to_user_id=to_user_id,
        item={"type": 1, "text_item": {"text": text}},
        context_token=context_token,
        client_id=client_id,
        channel_version=channel_version,
    )


def media_aes_key(key: bytes) -> str:
    """出站 ``aes_key``：官方实现用 ``base64(hex string)``（不是 base64(raw)）。"""
    return base64.b64encode(key.hex().encode("ascii")).decode("ascii")


def cdn_media(encrypt_query_param: str, key: bytes) -> dict[str, Any]:
    return {
        "encrypt_query_param": encrypt_query_param,
        "aes_key": media_aes_key(key),
        "encrypt_type": 1,
    }


def media_item(
    kind: str,
    *,
    media: Mapping[str, Any],
    name: str | None = None,
    raw_size: int = 0,
    cipher_size: int = 0,
    md5: str | None = None,
) -> dict[str, Any]:
    """构造图片 / 视频 / 文件 item（语音出站按 ``file`` 发）。"""
    item_type = ITEM_TYPES.get(kind)
    if item_type is None:
        raise ValueError(f"不支持的出站媒体类型: {kind!r}")
    if kind == "image":
        return {"type": item_type, "image_item": {"media": dict(media), "mid_size": cipher_size}}
    if kind == "video":
        return {
            "type": item_type,
            "video_item": {
                "media": dict(media),
                "video_size": cipher_size,
                "video_md5": md5 or "",
            },
        }
    return {
        "type": item_type,
        "file_item": {
            "media": dict(media),
            "file_name": name or "file",
            "md5": md5 or "",
            "len": str(raw_size),
        },
    }


def upload_request(
    *,
    filekey: str,
    media_type: int,
    to_user_id: str,
    rawsize: int,
    rawfilemd5: str,
    filesize: int,
    aeskey: str,
    no_need_thumb: bool = True,
    channel_version: str = CHANNEL_VERSION,
) -> dict[str, Any]:
    return {
        "filekey": filekey,
        "media_type": media_type,
        "to_user_id": to_user_id,
        "rawsize": rawsize,
        "rawfilemd5": rawfilemd5,
        "filesize": filesize,
        "no_need_thumb": no_need_thumb,
        "aeskey": aeskey,
        "base_info": base_info(channel_version),
    }


def upload_url(upload_param: str, filekey: str, *, full_url: str | None = None) -> str:
    """优先用服务端给的 ``upload_full_url``，否则拼 CDN ``/upload``。"""
    if full_url:
        return full_url
    return (
        f"{CDN_BASE}/upload?encrypted_query_param={quote(upload_param, safe='')}"
        f"&filekey={quote(filekey, safe='')}"
    )


def ret_of(payload: Mapping[str, Any] | None) -> int:
    """``ret`` 优先，其次 ``errcode``；都没有按 0 处理。"""
    if not payload:
        return 0
    for key in ("ret", "errcode"):
        value = payload.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.lstrip("-").isdigit():
            return int(value)
    return 0


def token_invalid(payload: Mapping[str, Any] | None) -> bool:
    return ret_of(payload) in TOKEN_INVALID_ERRCODES


def is_backlog_first_poll(cursor: str | None) -> bool:
    return not cursor


def decode_aes_key(*candidates: str | None) -> bytes | None:
    """``aes_key`` 有两种编码：16 字节的 base64，或 32 位 hex 的 base64。"""
    for value in candidates:
        if not value:
            continue
        text = str(value).strip()
        if re.fullmatch(r"[0-9a-fA-F]{32}", text):
            return bytes.fromhex(text)
        try:
            raw = base64.b64decode(text, validate=True)
        except Exception:  # noqa: BLE001 - 非法 base64 视为下一种编码
            continue
        if len(raw) == 16:
            return raw
        if len(raw) == 32:
            text = raw.decode("ascii", errors="ignore")
            if re.fullmatch(r"[0-9a-fA-F]{32}", text):
                return bytes.fromhex(text)
    return None


def media_url(media: Mapping[str, Any] | None) -> str | None:
    if not media:
        return None
    full = media.get("full_url")
    if isinstance(full, str) and full:
        return full
    param = media.get("encrypt_query_param")
    if isinstance(param, str) and param:
        return f"{CDN_BASE}/download?encrypted_query_param={param}"
    return None


def dumps(payload: Any) -> str:
    """稳定 JSON（日志 / 调试用）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


__all__ = [
    "APP_ID",
    "BASE_URL",
    "CDN_BASE",
    "CHANNEL_VERSION",
    "CLIENT_VERSION",
    "DEFAULT_LONGPOLL_MS",
    "ITEM_TYPES",
    "LOGIN_BOT_TYPE",
    "MEDIA_TYPES",
    "TOKEN_INVALID_ERRCODES",
    "VOICE_SUFFIX",
    "base_info",
    "cdn_media",
    "decode_aes_key",
    "dumps",
    "headers",
    "is_backlog_first_poll",
    "item_message",
    "media_aes_key",
    "media_item",
    "media_url",
    "redact",
    "ret_of",
    "text_message",
    "token_invalid",
    "uin_header",
    "upload_request",
    "upload_url",
]
