"""iLink Bot API 客户端：长轮询、发消息、typing、媒体下载、游标与 ``-14`` 退避。

一个客户端服务一个 Bot 账号（模块级缓存见 :mod:`liorium.frontend_wechat.cache`）；
会话（peer）只是它的订阅者。设计依据：``docs/design/pool.md`` §8。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import mimetypes
import os
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from liorium.frontend import Attachment, Inbound

from . import protocol
from .crypto import MediaUnavailable, decrypt_ecb, encrypt_ecb
from .store import Credentials, load_credentials, load_cursor, save_cursor

__all__ = ["ClientConfig", "NeedsRelogin", "WechatClient", "WechatError"]

_LOG = logging.getLogger("liorium.frontend.wechat")

_CALLBACK = Callable[[Inbound], Awaitable[None]]


def _guess_mime(name: str) -> str | None:
    mime, _ = mimetypes.guess_type(name)
    return mime


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class WechatError(RuntimeError):
    """iLink 协议/网络错误（可重试的已经重试过）。"""


class NeedsRelogin(WechatError):
    """``-14`` / token 失效：需要重新扫码；轮询暂停，等凭证文件变化。"""


@dataclass(frozen=True, slots=True)
class ClientConfig:
    account: str = "default"
    base_url: str = protocol.BASE_URL
    root: Path | None = None
    replay_backlog: bool = False
    request_timeout: float = 40.0
    longpoll_timeout: float = protocol.DEFAULT_LONGPOLL_MS / 1000.0
    token_check_interval: float = 300.0
    typing: bool = True


class WechatClient:
    """一个 Bot 账号的传输层：轮询一次、扇出给多个 peer 订阅者。"""

    def __init__(self, config: ClientConfig) -> None:
        self.config = config
        self._http: httpx.AsyncClient | None = None
        self._creds: Credentials | None = None
        self._cursor: str | None = load_cursor(config.account, config.root)
        self._task: asyncio.Task[Any] | None = None
        self._stopping = False
        self._needs_relogin = False
        self._subs: dict[str, list[_CALLBACK]] = {}
        self._seen: deque[str] = deque(maxlen=1024)
        self._seen_set: set[str] = set()
        self._typing_tickets: dict[str, str] = {}
        self._last_typing: dict[str, float] = {}

    # -- 生命周期 -------------------------------------------------------

    async def start(self) -> None:
        if self._task is not None:
            return
        credentials = load_credentials(self.config.account, self.config.root)
        if credentials is None:
            raise WechatError(
                f"账号 {self.config.account!r} 没有凭证；先运行 liorium-wechat login"
            )
        self._creds = credentials
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.request_timeout)
        )
        self._stopping = False
        self._task = asyncio.create_task(
            self._run(), name=f"wechat:{self.config.account}:poll"
        )

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    @property
    def needs_relogin(self) -> bool:
        return self._needs_relogin

    # -- 订阅 -----------------------------------------------------------

    def subscribe(self, peer: str, callback: _CALLBACK) -> None:
        self._subs.setdefault(peer, []).append(callback)

    def unsubscribe(self, peer: str, callback: _CALLBACK) -> None:
        callbacks = self._subs.get(peer)
        if not callbacks:
            return
        self._subs[peer] = [item for item in callbacks if item is not callback]
        if not self._subs[peer]:
            self._subs.pop(peer, None)

    # -- 发送 -----------------------------------------------------------

    async def send_text(
        self,
        peer: str,
        text: str,
        context_token: str | None,
        *,
        retries: int = 3,
    ) -> None:
        if not text:
            return
        if context_token is None:
            _LOG.warning("peer %s 没有 context_token；本条消息跳过（主动消息需要令牌）", peer)
            return
        body = protocol.text_message(
            to_user_id=peer,
            text=text,
            context_token=context_token,
            client_id=uuid.uuid4().hex,
        )
        await self._send_body(body, what="sendmessage", retries=retries)

    async def send_media(
        self,
        peer: str,
        *,
        kind: str,
        data: bytes,
        name: str | None = None,
        context_token: str | None,
        mime: str | None = None,
        retries: int = 3,
    ) -> None:
        """上传（AES-128-ECB → CDN）并发送一个媒体 item。

        ``kind``：``image`` / ``video`` / ``file`` / ``audio``。语音出站按文件发
        （官方公开实现没有稳定的独立语音发送路径）。
        """
        if not data:
            return
        if context_token is None:
            _LOG.warning("peer %s 没有 context_token；媒体消息跳过", peer)
            return
        if kind not in protocol.MEDIA_TYPES:
            raise ValueError(f"不支持的媒体类型: {kind!r}")
        media_type = protocol.MEDIA_TYPES[kind]
        upload_kind = "file" if kind == "audio" else kind
        filename = name or f"{kind}-{uuid.uuid4().hex[:8]}"
        if kind == "audio" and "." not in filename:
            filename = f"{filename}.bin"

        key = os.urandom(16)
        filekey = os.urandom(16).hex()
        md5 = hashlib.md5(data).hexdigest()  # noqa: S324 - 协议要求 MD5
        cipher = encrypt_ecb(data, key)
        upload = await self._call(
            "/ilink/bot/getuploadurl",
            protocol.upload_request(
                filekey=filekey,
                media_type=media_type,
                to_user_id=peer,
                rawsize=len(data),
                rawfilemd5=md5,
                filesize=len(cipher),
                aeskey=key.hex(),
            ),
            what="getuploadurl",
            retries=retries,
        )
        full_url = upload.get("upload_full_url") or upload.get("upload_url")
        param = upload.get("upload_param")
        if not full_url and not isinstance(param, str):
            raise WechatError("getuploadurl 没有返回上传地址")
        url = protocol.upload_url(
            param if isinstance(param, str) else "",
            filekey,
            full_url=full_url if isinstance(full_url, str) and full_url else None,
        )
        encrypted_param = await self._upload(url, cipher, retries=retries)
        item = protocol.media_item(
            upload_kind,
            media=protocol.cdn_media(encrypted_param, key),
            name=filename,
            raw_size=len(data),
            cipher_size=len(cipher),
            md5=md5,
        )
        body = protocol.item_message(
            to_user_id=peer,
            item=item,
            context_token=context_token,
            client_id=uuid.uuid4().hex,
        )
        await self._send_body(body, what=f"sendmedia({kind})", retries=retries)

    async def _send_body(
        self, body: dict[str, Any], *, what: str, retries: int
    ) -> None:
        await self._call("/ilink/bot/sendmessage", body, what=what, retries=retries)

    async def _call(
        self,
        path: str,
        body: dict[str, Any],
        *,
        what: str,
        retries: int,
    ) -> dict[str, Any]:
        """POST + 指数退避；4xx（429 除外）立即失败，``ret!=0`` 按失败重试。"""
        last: str = ""
        for attempt in range(retries + 1):
            try:
                payload = await self._post(path, body)
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if 400 <= code < 500 and code != 429:
                    raise WechatError(f"{what} HTTP {code}") from exc
                last = f"HTTP {code}"
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                ret = protocol.ret_of(payload)
                if ret == 0:
                    return payload
                if protocol.token_invalid(payload):
                    raise NeedsRelogin(f"{what} ret={ret}")
                last = f"ret={ret}"
            if attempt < retries:
                await asyncio.sleep(2**attempt)
        raise WechatError(f"{what} 失败（重试 {retries} 次）: {last}")

    async def _upload(self, url: str, cipher: bytes, *, retries: int = 3) -> str:
        """POST 密文到 CDN；成功返回响应头 ``x-encrypted-param``。"""
        assert self._http is not None
        last: str = ""
        for attempt in range(retries):
            try:
                response = await self._http.post(
                    url,
                    content=cipher,
                    headers={"Content-Type": "application/octet-stream"},
                )
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                param = response.headers.get("x-encrypted-param")
                if response.status_code < 400 and param:
                    return param
                if 400 <= response.status_code < 500:
                    detail = response.headers.get("x-error-message") or ""
                    raise WechatError(
                        f"CDN 上传 HTTP {response.status_code}"
                        + (f": {detail}" if detail else "")
                    )
                last = f"HTTP {response.status_code}" + (
                    "" if param else "（缺少 x-encrypted-param）"
                )
            if attempt < retries - 1:
                await asyncio.sleep(2**attempt)
        raise WechatError(f"CDN 上传失败: {last}")

    async def set_typing(
        self,
        peer: str,
        typing: bool,
        context_token: str | None,
    ) -> None:
        """尽力而为：失败只记 debug，不影响回合。"""
        if not self.config.typing:
            return
        credentials = self._creds
        if credentials is None:
            return
        try:
            ticket = self._typing_tickets.get(peer)
            if not ticket:
                payload = await self._post(
                    "/ilink/bot/getconfig",
                    {
                        "ilink_user_id": credentials.ilink_user_id or "",
                        "context_token": context_token or "",
                        "base_info": protocol.base_info(),
                    },
                )
                ticket = str(payload.get("typing_ticket") or "")
                if not ticket:
                    return
                self._typing_tickets[peer] = ticket
            await self._post(
                "/ilink/bot/sendtyping",
                {
                    "ilink_user_id": credentials.ilink_user_id or "",
                    "typing_ticket": ticket,
                    "status": 1 if typing else 2,
                    "base_info": protocol.base_info(),
                },
            )
            self._last_typing[peer] = time.monotonic()
        except NeedsRelogin:
            raise
        except Exception as exc:  # noqa: BLE001 - typing 是装饰
            _LOG.debug("sendtyping 失败: %s", protocol.redact(str(exc)))

    # -- 轮询 -----------------------------------------------------------

    async def _run(self) -> None:
        backoff = 1.0
        try:
            await self._notify(True)
            while not self._stopping:
                if self._needs_relogin:
                    await self._wait_for_new_token()
                    continue
                try:
                    await self._poll_once()
                except NeedsRelogin as exc:
                    self._needs_relogin = True
                    _LOG.error("token 失效，等待重新登录: %s", exc)
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 轮询永不因单次失败退出
                    _LOG.warning(
                        "getupdates 失败（%.0fs 后重试）: %s",
                        backoff,
                        protocol.redact(f"{type(exc).__name__}: {exc}"),
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                backoff = 1.0
        finally:
            with contextlib.suppress(Exception):
                await self._notify(False)

    async def _poll_once(self) -> None:
        payload = await self._post(
            "/ilink/bot/getupdates",
            {
                "get_updates_buf": self._cursor or "",
                "base_info": protocol.base_info(),
            },
            timeout=self.config.longpoll_timeout + 10.0,
        )
        if protocol.token_invalid(payload):
            raise NeedsRelogin(f"getupdates ret={protocol.ret_of(payload)}")
        ret = protocol.ret_of(payload)
        if ret != 0:
            raise WechatError(f"getupdates ret={ret}")

        messages = payload.get("msgs") or []
        backlog = not self._cursor and not self.config.replay_backlog
        if backlog and messages:
            _LOG.info("首次启动：丢弃 %d 条历史消息（replay_backlog=false）", len(messages))
        if not backlog:
            for message in messages:
                if self._stopping:
                    break
                await self._handle_message(message)

        cursor = payload.get("get_updates_buf")
        if isinstance(cursor, str) and cursor and cursor != self._cursor:
            self._cursor = cursor
            save_cursor(self.config.account, cursor, self.config.root)

    async def _wait_for_new_token(self) -> None:
        old = self._creds.bot_token if self._creds else ""
        await asyncio.sleep(self.config.token_check_interval)
        credentials = load_credentials(self.config.account, self.config.root)
        if credentials is not None and credentials.bot_token != old:
            self._creds = credentials
            self._needs_relogin = False
            self._typing_tickets.clear()
            _LOG.info("检测到新凭证，恢复轮询")

    # -- 入站 -----------------------------------------------------------

    async def _handle_message(self, message: Mapping[str, Any]) -> None:
        message_id = str(message.get("message_id") or message.get("seq") or "")
        if message.get("message_type") != 1:
            # Bot 自己的消息是 type=2；主人的 1:1 消息是 type=1（不能按 ilink_user_id 过滤，
            # 否则主人自己发来的消息会被静默丢掉）。
            _LOG.debug(
                "丢弃消息 %s: message_type=%s（只处理用户消息）", message_id,
                message.get("message_type"),
            )
            return
        if message.get("message_state") == 1:
            _LOG.debug("丢弃消息 %s: message_state=1（生成中）", message_id)
            return
        peer = str(message.get("from_user_id") or "")
        if not peer:
            _LOG.debug("丢弃消息 %s: 缺少 from_user_id", message_id)
            return
        if message.get("group_id"):
            _LOG.debug("群消息暂不支持，丢弃 group_id=%s", message.get("group_id"))
            return
        message_id = message_id or uuid.uuid4().hex
        if message_id in self._seen_set:
            _LOG.debug("丢弃重复消息 %s", message_id)
            return
        self._remember(message_id)

        subscribers = list(self._subs.get(peer, ()))
        if not subscribers:
            _LOG.debug("未路由的发送者 %s，丢弃消息 %s", peer, message_id)
            return

        context_token = (
            str(message["context_token"]) if message.get("context_token") else None
        )
        text, attachments, unsupported = await self._parse_items(
            message.get("item_list") or []
        )
        if unsupported:
            await self._notice(peer, context_token, unsupported)
        if not text and not attachments:
            return

        inbound = Inbound(
            conversation=peer,
            message_id=message_id,
            sender=peer,
            text=text,
            attachments=tuple(attachments),
            meta={"context_token": context_token},
        )
        for callback in subscribers:
            try:
                await callback(inbound)
            except Exception as exc:  # noqa: BLE001 - 一个订阅者坏了不影响其它
                _LOG.error("入站回调失败: %s", exc, exc_info=exc)

    async def _parse_items(
        self, items: list[Mapping[str, Any]]
    ) -> tuple[str, list[Attachment], str | None]:
        texts: list[str] = []
        attachments: list[Attachment] = []
        notices: list[str] = []

        def note(text: str) -> None:
            notices.append(text)

        for item in items:
            kind = item.get("type")
            if kind == 1:
                text_item = item.get("text_item") or {}
                value = text_item.get("text")
                if isinstance(value, str) and value:
                    texts.append(value)
            elif kind == 3:
                voice = item.get("voice_item") or {}
                value = voice.get("text")
                if isinstance(value, str) and value:
                    texts.append(value)
                    continue
                suffix = protocol.VOICE_SUFFIX.get(
                    _as_int(voice.get("encode_type")), "silk"
                )
                attachment, error = await self._download_attachment(
                    item,
                    "voice_item",
                    kind="audio",
                    name=f"{uuid.uuid4().hex}.{suffix}",
                    label="语音",
                )
                if attachment is not None:
                    attachments.append(attachment)
                if error:
                    note(error)
            elif kind == 2:
                attachment, error = await self._download_attachment(
                    item,
                    "image_item",
                    kind="image",
                    name=f"{uuid.uuid4().hex}.jpg",
                    label="图片",
                )
                if attachment is not None:
                    attachments.append(attachment)
                if error:
                    note(error)
            elif kind == 4:
                file_item = item.get("file_item") or {}
                name = str(file_item.get("file_name") or "").strip() or "未命名文件"
                attachment, error = await self._download_attachment(
                    item, "file_item", kind="file", name=name, label="文件"
                )
                if attachment is not None:
                    attachments.append(attachment)
                if error:
                    note(error)
            elif kind == 5:
                video_item = item.get("video_item") or {}
                name = str(video_item.get("file_name") or "").strip() or (
                    f"{uuid.uuid4().hex}.mp4"
                )
                attachment, error = await self._download_attachment(
                    item, "video_item", kind="video", name=name, label="视频"
                )
                if attachment is not None:
                    attachments.append(attachment)
                if error:
                    note(error)
            elif kind in (11, 12):
                continue
        return "\n".join(texts), attachments, "\n".join(notices) if notices else None

    async def _download_attachment(
        self,
        item: Mapping[str, Any],
        key: str,
        *,
        kind: str,
        name: str,
        label: str,
    ) -> tuple[Attachment | None, str | None]:
        try:
            data = await self._download_item(item, key)
        except MediaUnavailable:
            return None, f"{label}暂不支持：需要安装 cryptography（pip install 'liorium[wechat]'）"
        except Exception as exc:  # noqa: BLE001 - 单个附件失败不影响其它 item
            _LOG.warning("%s下载失败: %s", label, protocol.redact(str(exc)))
            return None, f"{label}下载失败，请重试"
        if not data:
            return None, f"{label}内容为空"
        return (
            Attachment(kind=kind, name=name, mime=_guess_mime(name), data=data),
            None,
        )

    async def _download_item(self, item: Mapping[str, Any], key: str) -> bytes:
        payload = item.get(key) or {}
        media = payload.get("media") or payload
        url = protocol.media_url(media)
        if not url:
            raise WechatError(f"{key} 没有可下载的 url")
        key_bytes = protocol.decode_aes_key(payload.get("aeskey"), media.get("aes_key"))
        assert self._http is not None
        raw = await self._download(url)
        if key_bytes is None:
            return raw
        return decrypt_ecb(raw, key_bytes)

    async def _download(self, url: str, *, attempts: int = 3) -> bytes:
        """CDN 下载：4xx 立即失败；5xx / 传输错误最多 3 次指数退避。"""
        assert self._http is not None
        last: str = ""
        for attempt in range(attempts):
            try:
                response = await self._http.get(url)
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if 400 <= response.status_code < 500:
                    raise WechatError(f"CDN {response.status_code}")
                if response.status_code < 400:
                    return response.content
                last = f"HTTP {response.status_code}"
            if attempt < attempts - 1:
                await asyncio.sleep(2**attempt)
        raise WechatError(f"CDN 下载失败: {last}")

    async def _notice(self, peer: str, context_token: str | None, text: str) -> None:
        if context_token is None:
            return
        try:
            await self.send_text(peer, text, context_token)
        except Exception as exc:  # noqa: BLE001 - 提示发不出去不该炸轮询
            _LOG.debug("notice 发送失败: %s", protocol.redact(str(exc)))

    def _remember(self, message_id: str) -> None:
        if len(self._seen) == self._seen.maxlen:
            dropped = self._seen[0]
            self._seen_set.discard(dropped)
        self._seen.append(message_id)
        self._seen_set.add(message_id)

    # -- HTTP -----------------------------------------------------------

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        credentials = self._creds
        if credentials is None:
            raise NeedsRelogin("没有凭证")
        if self._http is None:
            raise WechatError("客户端尚未 start()")
        base = (credentials.baseurl or self.config.base_url).rstrip("/")
        response = await self._http.post(
            f"{base}{path}",
            json=payload,
            headers=protocol.headers(credentials.bot_token),
            timeout=timeout or self.config.request_timeout,
        )
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError as exc:
            raise WechatError(f"{path}: 服务端返回非 JSON") from exc
        if not isinstance(data, dict):
            raise WechatError(f"{path}: 服务端返回非对象")
        return data

    async def _notify(self, started: bool) -> None:
        credentials = self._creds
        if credentials is None or self._http is None:
            return
        path = "/ilink/bot/msg/notifystart" if started else "/ilink/bot/msg/notifystop"
        try:
            await self._post(path, {"base_info": protocol.base_info()}, timeout=10.0)
        except Exception as exc:  # noqa: BLE001 - 生命周期通知失败只告警
            _LOG.warning("%s 失败: %s", path.rsplit("/", 1)[-1], protocol.redact(str(exc)))
