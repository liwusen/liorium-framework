"""微信前端：协议常量、凭证/游标、登录状态机、轮询/发送/typing/媒体、前端装配。"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from liorium.agent import AgentStatus, CacheEpoch, UsageSnapshot, UsageTotals
from liorium.core.types import ev_done, ev_start
from liorium.frontend import FrontendSpec, Inbound, Outbound
from liorium.frontend_wechat import protocol
from liorium.frontend_wechat.client import ClientConfig, NeedsRelogin, WechatClient, WechatError
from liorium.frontend_wechat.frontend import WechatConfig, WechatFrontend
from liorium.frontend_wechat.login import LoginError, login
from liorium.frontend_wechat.store import (
    Credentials,
    credentials_path,
    cursor_path,
    delete_credentials,
    load_credentials,
    load_cursor,
    save_credentials,
    save_cursor,
)


# -- 协议 --------------------------------------------------------------------


def test_headers_and_text_message() -> None:
    headers = protocol.headers("tok")
    assert headers["Authorization"] == "Bearer tok"
    assert headers["iLink-App-Id"] == "bot"
    assert base64.b64decode(headers["X-WECHAT-UIN"]).decode().isdigit()

    body = protocol.text_message(
        to_user_id="u1", text="hi", context_token="ctx", client_id="cid"
    )
    message = body["msg"]
    assert message["context_token"] == "ctx"
    assert message["item_list"] == [{"type": 1, "text_item": {"text": "hi"}}]
    assert message["message_type"] == 2 and message["message_state"] == 2
    assert body["base_info"]["channel_version"].startswith("3.")


def test_ret_redact_and_key_decoding() -> None:
    assert protocol.ret_of({"ret": -14}) == -14
    assert protocol.ret_of({"errcode": "-14"}) == -14
    assert protocol.ret_of({}) == 0
    assert protocol.token_invalid({"errcode": -14})

    text = protocol.redact("bot_token=abc123 context_token: xyz")
    assert "abc123" not in text and "xyz" not in text

    raw = bytes(range(16))
    assert protocol.decode_aes_key(raw.hex()) == raw
    assert protocol.decode_aes_key(base64.b64encode(raw).decode()) == raw
    assert protocol.decode_aes_key(base64.b64encode(raw.hex().encode()).decode()) == raw
    assert protocol.decode_aes_key("nonsense") is None


# -- 凭证 / 游标 -------------------------------------------------------------


def test_credentials_and_cursor_roundtrip(tmp_path: Path) -> None:
    creds = Credentials(bot_token="tok", ilink_bot_id="bot", ilink_user_id="me")
    path = save_credentials(creds, "bot1", tmp_path)
    assert path == credentials_path("bot1", tmp_path)
    loaded = load_credentials("bot1", tmp_path)
    assert loaded is not None and loaded.bot_token == "tok"
    assert loaded.ilink_bot_id == "bot"

    assert load_cursor("bot1", tmp_path) is None
    save_cursor("bot1", "buf-1", tmp_path)
    assert load_cursor("bot1", tmp_path) == "buf-1"
    assert cursor_path("bot1", tmp_path).is_file()

    assert delete_credentials("bot1", tmp_path) is True
    assert load_credentials("bot1", tmp_path) is None
    assert load_cursor("bot1", tmp_path) is None


def test_credentials_file_is_0600_on_posix(tmp_path: Path) -> None:
    import os

    save_credentials(Credentials(bot_token="tok"), "bot1", tmp_path)
    if os.name == "posix":
        mode = credentials_path("bot1", tmp_path).stat().st_mode & 0o777
        assert mode & 0o077 == 0


# -- 登录 --------------------------------------------------------------------


async def test_login_flow_with_verify_code(tmp_path: Path) -> None:
    calls: list[str] = []
    verify_codes: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("get_bot_qrcode"):
            return httpx.Response(200, json={"qrcode": "q1", "qrcode_img_content": "https://qr"})
        if request.url.path.endswith("get_qrcode_status"):
            verify_codes.append(request.url.params.get("verify_code"))
            if len(verify_codes) == 1:
                return httpx.Response(200, json={"status": "wait"})
            if len(verify_codes) == 2:
                return httpx.Response(200, json={"status": "need_verifycode"})
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "tok",
                    "baseurl": "https://ilinkai.weixin.qq.com",
                    "ilink_bot_id": "bot",
                    "ilink_user_id": "me",
                },
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        creds = await login(
            "bot1",
            root=tmp_path,
            http=http,
            prompt=lambda _msg: "1234",
            output=lambda _msg: None,
            no_qr=True,
            poll_interval=0,
            sleep=_noop,
        )

    assert creds.bot_token == "tok"
    assert verify_codes[-1] == "1234"
    assert load_credentials("bot1", tmp_path).ilink_user_id == "me"
    assert calls.count("/ilink/bot/get_bot_qrcode") == 1


async def test_login_expired_refreshes_qrcode(tmp_path: Path) -> None:
    status_calls = 0
    qr_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal status_calls, qr_calls
        if request.url.path.endswith("get_bot_qrcode"):
            qr_calls += 1
            return httpx.Response(200, json={"qrcode": f"q{qr_calls}", "qrcode_img_content": "x"})
        status_calls += 1
        if status_calls == 1:
            return httpx.Response(200, json={"status": "expired"})
        return httpx.Response(200, json={"status": "confirmed", "bot_token": "tok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        creds = await login(
            "bot1",
            root=tmp_path,
            http=http,
            output=lambda _m: None,
            no_qr=True,
            poll_interval=0,
            sleep=_noop,
        )
    assert creds.bot_token == "tok"
    assert qr_calls == 2


async def test_login_binded_redirect_is_an_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("get_bot_qrcode"):
            return httpx.Response(200, json={"qrcode": "q", "qrcode_img_content": "x"})
        return httpx.Response(200, json={"status": "binded_redirect", "ilink_bot_id": "other"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(LoginError, match="已绑定"):
            await login(
                "bot1",
                root=tmp_path,
                http=http,
                output=lambda _m: None,
                no_qr=True,
                poll_interval=0,
                sleep=_noop,
            )


async def test_login_existing_credentials_require_force(tmp_path: Path) -> None:
    save_credentials(Credentials(bot_token="old"), "bot1", tmp_path)
    with pytest.raises(LoginError, match="--force"):
        await login("bot1", root=tmp_path, output=lambda _m: None, no_qr=True)


# -- 客户端 ------------------------------------------------------------------


def _message(
    *,
    message_id: int = 1,
    peer: str = "u1",
    text: str = "hello",
    context_token: str = "ctx",
    items: list[dict[str, Any]] | None = None,
    state: int = 2,
    message_type: int = 1,
) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "from_user_id": peer,
        "message_type": message_type,
        "message_state": state,
        "context_token": context_token,
        "item_list": items or [{"type": 1, "text_item": {"text": text}}],
    }


async def _client(
    tmp_path: Path,
    handler: Any,
    *,
    cursor: str | None = None,
) -> tuple[WechatClient, httpx.AsyncClient]:
    save_credentials(Credentials(bot_token="tok", ilink_user_id="me"), "bot1", tmp_path)
    if cursor is not None:
        save_cursor("bot1", cursor, tmp_path)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = WechatClient(ClientConfig(account="bot1", root=tmp_path, request_timeout=1))
    client._http = http  # noqa: SLF001 - 测试直连
    client._creds = load_credentials("bot1", tmp_path)  # noqa: SLF001
    client._cursor = load_cursor("bot1", tmp_path)  # noqa: SLF001
    return client, http


async def test_first_poll_drops_backlog_but_saves_cursor(tmp_path: Path) -> None:
    received: list[Inbound] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("getupdates")
        return httpx.Response(
            200,
            json={"ret": 0, "msgs": [_message()], "get_updates_buf": "buf-1"},
        )

    client, http = await _client(tmp_path, handler)
    try:
        client.subscribe("u1", _collector(received))
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()

    assert received == []
    assert load_cursor("bot1", tmp_path) == "buf-1"


async def test_second_poll_dispatches_and_deduplicates(tmp_path: Path) -> None:
    received: list[Inbound] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ret": 0, "msgs": [_message()], "get_updates_buf": "buf-2"},
        )

    client, http = await _client(tmp_path, handler, cursor="buf-1")
    try:
        client.subscribe("u1", _collector(received))
        await client._poll_once()  # noqa: SLF001
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()

    assert [item.text for item in received] == ["hello"]
    assert received[0].meta["context_token"] == "ctx"


async def test_owner_message_is_not_filtered_by_ilink_user_id(tmp_path: Path) -> None:
    """1:1 会话里 from_user_id 就是主人的 ilink_user_id；不能把它当 Bot 自己丢掉。"""
    received: list[Inbound] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ret": 0, "msgs": [_message(peer="me")], "get_updates_buf": "b"},
        )

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("me", _collector(received))
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()
    assert [item.text for item in received] == ["hello"]


async def test_state_zero_is_accepted_and_state_one_is_dropped_with_debug(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    received: list[Inbound] = []
    payloads = [
        {"ret": 0, "msgs": [_message(state=0, message_id=1)], "get_updates_buf": "b1"},
        {"ret": 0, "msgs": [_message(state=1, message_id=2)], "get_updates_buf": "b2"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payloads.pop(0))

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("u1", _collector(received))
        with caplog.at_level(logging.DEBUG, logger="liorium.frontend.wechat"):
            await client._poll_once()  # noqa: SLF001
            await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()

    assert len(received) == 1 and received[0].text == "hello"
    assert "message_state=1" in caplog.text


async def test_bot_message_type_is_dropped_with_debug(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    received: list[Inbound] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ret": 0, "msgs": [_message(message_type=2)], "get_updates_buf": "b"},
        )

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("u1", _collector(received))
        with caplog.at_level(logging.DEBUG, logger="liorium.frontend.wechat"):
            await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()
    assert received == []
    assert "message_type=2" in caplog.text


async def test_unknown_sender_is_dropped(tmp_path: Path) -> None:
    received: list[Inbound] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ret": 0, "msgs": [_message(peer="stranger")], "get_updates_buf": "b"},
        )

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("u1", _collector(received))
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()
    assert received == []


async def test_send_text_payload_and_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict[str, Any]] = []
    rets = [{"ret": 1}, {"ret": 0}]

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=rets[min(len(bodies) - 1, 1)])

    async def _fast(_delay: float) -> None:
        return None

    monkeypatch.setattr("liorium.frontend_wechat.client.asyncio.sleep", _fast)
    client, http = await _client(tmp_path, handler)
    try:
        await client.send_text("u1", "hi", "ctx")
    finally:
        await http.aclose()

    assert len(bodies) == 2
    message = bodies[-1]["msg"]
    assert message["context_token"] == "ctx"
    assert message["to_user_id"] == "u1"
    assert len(message["client_id"]) == 32
    assert message["item_list"][0]["text_item"]["text"] == "hi"


async def test_send_text_without_context_token_is_skipped(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不该被调用
        raise AssertionError("没有 context_token 时不能发消息")

    client, http = await _client(tmp_path, handler)
    try:
        await client.send_text("u1", "hi", None)
    finally:
        await http.aclose()


async def test_ret_minus_14_raises_needs_relogin(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ret": -14})

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        with pytest.raises(NeedsRelogin):
            await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()


async def test_sendmessage_http_4xx_is_not_retried(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(403, json={"ret": 1})

    client, http = await _client(tmp_path, handler)
    try:
        with pytest.raises(WechatError, match="403"):
            await client.send_text("u1", "hi", "ctx")
    finally:
        await http.aclose()
    assert calls == 1


async def test_typing_gets_ticket_and_toggles(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append({"path": request.url.path, **body})
        if request.url.path.endswith("getconfig"):
            return httpx.Response(200, json={"typing_ticket": "ticket"})
        return httpx.Response(200, json={"ret": 0})

    client, http = await _client(tmp_path, handler)
    try:
        await client.set_typing("u1", True, "ctx")
        await client.set_typing("u1", False, "ctx")
    finally:
        await http.aclose()

    assert [item["path"] for item in seen] == [
        "/ilink/bot/getconfig",
        "/ilink/bot/sendtyping",
        "/ilink/bot/sendtyping",
    ]
    assert seen[1]["typing_ticket"] == "ticket" and seen[1]["status"] == 1
    assert seen[2]["status"] == 2


async def test_image_message_decrypts_attachment(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    plain = b"image-bytes"
    pad = 16 - (len(plain) % 16)
    key = bytes(range(16))
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ciphertext = encryptor.update(plain + bytes([pad]) * pad) + encryptor.finalize()
    received: list[Inbound] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getupdates"):
            return httpx.Response(
                200,
                json={
                    "ret": 0,
                    "msgs": [
                        _message(
                            items=[
                                {
                                    "type": 2,
                                    "image_item": {
                                        "media": {"encrypt_query_param": "p"},
                                        "aeskey": key.hex(),
                                    },
                                }
                            ]
                        )
                    ],
                    "get_updates_buf": "b",
                },
            )
        return httpx.Response(200, content=ciphertext)

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("u1", _collector(received))
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()

    assert received and received[0].attachments[0].read() == plain


async def test_unsupported_file_sends_notice(tmp_path: Path) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getupdates"):
            return httpx.Response(
                200,
                json={
                    "ret": 0,
                    "msgs": [
                        _message(items=[{"type": 4, "file_item": {}}]),
                    ],
                    "get_updates_buf": "b",
                },
            )
        body = json.loads(request.content)
        sent.append(body["msg"]["item_list"][0]["text_item"]["text"])
        return httpx.Response(200, json={"ret": 0})

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("u1", _collector([]))
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()
    assert sent and "下载失败" in sent[0]


# -- recognize ---------------------------------------------------------------


async def test_recognize_prints_first_wxid_without_touching_cursor(tmp_path: Path) -> None:
    lines: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("getupdates")
        return httpx.Response(
            200,
            json={
                "ret": 0,
                "msgs": [
                    _message(peer="wxid_real", text="在吗", message_id=42),
                    _message(peer="wxid_other", text="第二条", message_id=43),
                ],
                "get_updates_buf": "advanced",
            },
        )

    save_credentials(Credentials(bot_token="tok", ilink_user_id="me"), "bot1", tmp_path)
    save_cursor("bot1", "c0", tmp_path)
    from liorium.frontend_wechat.recognize import recognize

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        found = await recognize(
            "bot1", root=tmp_path, timeout=5, http=http, output=lines.append
        )

    assert found.peer == "wxid_real"
    assert lines[0] == "wxid: wxid_real"
    assert lines[1] == "message_id: 42"
    assert any("在吗" in line for line in lines)
    assert load_cursor("bot1", tmp_path) == "c0", "recognize 不能推进游标"


async def test_recognize_times_out(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ret": 0, "msgs": [], "get_updates_buf": "x"})

    save_credentials(Credentials(bot_token="tok"), "bot1", tmp_path)
    from liorium.frontend_wechat.recognize import RecognizeTimeout, recognize

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(RecognizeTimeout):
            await recognize("bot1", root=tmp_path, timeout=0.05, http=http, output=lambda _m: None)


async def test_recognize_request_timeout_becomes_recognize_timeout(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("long poll", request=request)

    save_credentials(Credentials(bot_token="tok"), "bot1", tmp_path)
    from liorium.frontend_wechat.recognize import RecognizeTimeout, recognize

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(RecognizeTimeout):
            await recognize("bot1", root=tmp_path, timeout=0.05, http=http, output=lambda _m: None)


async def test_recognize_token_invalid_and_missing_credentials(tmp_path: Path) -> None:
    from liorium.frontend_wechat.recognize import recognize

    with pytest.raises(LoginError, match="没有凭证"):
        await recognize("nobody", root=tmp_path, timeout=1)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ret": -14})

    save_credentials(Credentials(bot_token="tok"), "bot1", tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(LoginError, match="-14"):
            await recognize("bot1", root=tmp_path, timeout=1, http=http, output=lambda _m: None)


def test_recognize_cli_requires_credentials() -> None:
    from liorium.frontend_wechat.cli import main as wechat_main

    assert wechat_main(["recognize", "--account", "definitely-missing-account"]) == 1


# -- 前端装配 ----------------------------------------------------------------


class _FakeHandle:
    def __init__(self, replies: list[Outbound], events: list[Any]) -> None:
        self.replies = replies
        self.events_list = events
        self.delivered: list[Inbound] = []
        self.ready = asyncio.Event()
        self.workspace: Path | None = None
        self.reset_calls = 0
        self.reset_usage_calls = 0
        self.compact_result = True
        self.interrupt_result = True
        self.model = "fake::chat"
        self.usage_snapshot = UsageSnapshot(
            model=self.model,
            totals=UsageTotals(
                calls=2,
                input_tokens=1200,
                output_tokens=80,
                cache_read_tokens=900,
                total_tokens=1280,
                context_tokens=1234,
            ),
            context_tokens=1234,
            context_reported=True,
            context_window=8000,
            compact_threshold=6400,
        )
        self.texts: dict[str, str] = {
            "todo://todo.md": "# 待办\n\n- [pending] t1 写周报\n",
            "subagents://research/overview.md": "research：running\n工具：read, find",
        }
        self.dirs: dict[str, tuple[str, ...]] = {
            "/subagents": ("research",),
            "/skills": ("debug", "release"),
        }
        self.tools = ("read", "write", "edit")

    def outbound(self, **_kwargs: Any):
        async def gen():
            await self.ready.wait()
            for item in self.replies:
                yield item

        return gen()

    def events(self):
        async def gen():
            for item in self.events_list:
                yield item

        return gen()

    async def deliver(self, inbound: Inbound, **_kwargs: Any) -> str:
        self.delivered.append(inbound)
        self.ready.set()
        return inbound.message_id

    async def reset_dialog(self) -> None:
        self.reset_calls += 1

    async def compact(self) -> bool:
        return self.compact_result

    async def interrupt(self, **_kwargs: Any) -> bool:
        return self.interrupt_result

    async def usage(self) -> UsageSnapshot:
        return self.usage_snapshot

    async def reset_usage(self) -> None:
        self.reset_usage_calls += 1

    async def read_text(self, path: str) -> str:
        try:
            return self.texts[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    async def list_vfs(self, path: str = "/") -> tuple[str, ...]:
        return self.dirs.get(path, ())

    def tool_names(self) -> tuple[str, ...]:
        return self.tools

    def status(self) -> AgentStatus:
        return AgentStatus(
            agent_id="agent-1",
            running=False,
            turn_id=None,
            queue_depth=2,
            pending_context=0,
            messages=7,
            epoch=CacheEpoch(value=3),
            realms=(),
            model=self.model,
            context_window=8000,
            compact_threshold=6400,
            usage=self.usage_snapshot.totals,
        )


class _FakeClient:
    def __init__(self) -> None:
        self.subs: dict[str, Any] = {}
        self.sent: list[tuple[str, str, str | None]] = []
        self.typing: list[tuple[str, bool]] = []
        self.media: list[tuple[str, str, str, bytes, str | None]] = []

    def subscribe(self, peer: str, callback: Any) -> None:
        self.subs[peer] = callback

    def unsubscribe(self, peer: str, callback: Any) -> None:
        self.subs.pop(peer, None)

    async def send_text(self, peer: str, text: str, token: str | None, **_kw: Any) -> None:
        self.sent.append((peer, text, token))

    async def send_media(
        self,
        peer: str,
        *,
        kind: str,
        data: bytes,
        name: str | None,
        context_token: str | None,
        **_kw: Any,
    ) -> None:
        self.media.append((peer, kind, name or "", data, context_token))

    async def set_typing(self, peer: str, typing: bool, _token: str | None) -> None:
        self.typing.append((peer, typing))


def test_peer_mismatch_is_rejected_before_connecting() -> None:
    frontend = WechatFrontend(
        FrontendSpec(id="wechat", conversation="c1", config={"peer": "other"})
    )
    handle = _FakeHandle([], [])
    with pytest.raises(ValueError, match="不一致"):
        asyncio.run(frontend.on_start(handle))


async def test_frontend_delivers_inbound_and_sends_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    import liorium.frontend_wechat.frontend as frontend_module

    client = _FakeClient()

    async def fake_get_client(_config: Any) -> _FakeClient:
        return client

    async def fake_release(_client: Any) -> None:
        return None

    monkeypatch.setattr(frontend_module, "get_client", fake_get_client)
    monkeypatch.setattr(frontend_module, "release_client", fake_release)

    reply = Outbound(conversation="c1", id="t", source="turn", kind="reply", text="你好")
    handle = _FakeHandle([reply], [ev_start("t1"), ev_done("t1")])
    frontend = WechatFrontend(
        FrontendSpec(id="wechat", conversation="c1", config={"account": "bot1"})
    )

    await frontend.start(handle)
    await asyncio.sleep(0)
    callback = client.subs["c1"]
    await callback(Inbound("c1", "m1", "wxid_a", text="hi", meta={"context_token": "ctx"}))
    assert handle.delivered and handle.delivered[0].message_id == "m1"

    for _ in range(5):
        if client.sent:
            break
        await asyncio.sleep(0)

    assert client.sent == [("c1", "你好", "ctx")]
    assert client.typing == [("c1", True), ("c1", False)]

    await frontend.stop()
    assert frontend.state == "stopped"
    assert "c1" not in client.subs


def test_media_protocol_builders() -> None:
    key = bytes(range(16))
    media = protocol.cdn_media("param", key)
    assert base64.b64decode(media["aes_key"]) == key.hex().encode()
    assert media["encrypt_type"] == 1

    file_item = protocol.media_item(
        "file", media=media, name="a.pdf", raw_size=3, cipher_size=16, md5="m"
    )
    assert file_item["type"] == 4
    assert file_item["file_item"]["len"] == "3"
    assert protocol.media_item("image", media=media, cipher_size=32)["type"] == 2
    assert protocol.media_item("video", media=media, cipher_size=48)["type"] == 5
    with pytest.raises(ValueError):
        protocol.media_item("audio", media=media)

    request = protocol.upload_request(
        filekey="f" * 32,
        media_type=3,
        to_user_id="u1",
        rawsize=3,
        rawfilemd5="m",
        filesize=16,
        aeskey=key.hex(),
    )
    assert request["media_type"] == 3 and request["no_need_thumb"] is True
    assert "encrypted_query_param=param" in protocol.upload_url("param", "fk")


async def test_send_media_encrypts_uploads_and_sends_file(tmp_path: Path) -> None:
    from liorium.frontend_wechat.crypto import decrypt_ecb

    plain = b"hello-file"
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getuploadurl"):
            body = json.loads(request.content)
            seen["body"] = body
            seen["key"] = bytes.fromhex(body["aeskey"])
            return httpx.Response(200, json={"ret": 0, "upload_param": "p"})
        if request.url.host == "novac2c.cdn.weixin.qq.com":
            seen["cipher"] = request.content
            assert request.headers["Content-Type"] == "application/octet-stream"
            return httpx.Response(200, headers={"x-encrypted-param": "enc"})
        if request.url.path.endswith("sendmessage"):
            seen["msg"] = json.loads(request.content)["msg"]
            return httpx.Response(200, json={"ret": 0})
        raise AssertionError(f"unexpected {request.url}")

    client, http = await _client(tmp_path, handler)
    try:
        await client.send_media(
            "u1", kind="file", data=plain, name="报告.pdf", context_token="ctx"
        )
    finally:
        await http.aclose()

    assert decrypt_ecb(seen["cipher"], seen["key"]) == plain
    assert seen["body"]["filesize"] == len(seen["cipher"]) == 16
    item = seen["msg"]["item_list"][0]
    assert item["type"] == 4
    file_item = item["file_item"]
    assert file_item["file_name"] == "报告.pdf" and file_item["len"] == str(len(plain))
    assert file_item["media"]["encrypt_query_param"] == "enc"
    assert protocol.decode_aes_key(file_item["media"]["aes_key"]) == seen["key"]
    assert seen["msg"]["context_token"] == "ctx"


async def test_file_voice_video_messages_download_attachments(tmp_path: Path) -> None:
    from liorium.frontend_wechat.crypto import encrypt_ecb

    plain = b"media-bytes"
    key = bytes(range(16))
    cipher = encrypt_ecb(plain, key)
    received: list[Inbound] = []
    media = {"encrypt_query_param": "p", "aes_key": base64.b64encode(key).decode()}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getupdates"):
            return httpx.Response(
                200,
                json={
                    "ret": 0,
                    "msgs": [
                        _message(
                            items=[
                                {
                                    "type": 3,
                                    "voice_item": {
                                        "media": media,
                                        "encode_type": 6,
                                    },
                                },
                                {
                                    "type": 4,
                                    "file_item": {
                                        "media": media,
                                        "file_name": "报告.pdf",
                                        "len": str(len(plain)),
                                    },
                                },
                                {"type": 5, "video_item": {"media": media}},
                            ]
                        )
                    ],
                    "get_updates_buf": "b",
                },
            )
        return httpx.Response(200, content=cipher)

    client, http = await _client(tmp_path, handler, cursor="c")
    try:
        client.subscribe("u1", _collector(received))
        await client._poll_once()  # noqa: SLF001
    finally:
        await http.aclose()

    attachments = received[0].attachments
    assert [item.kind for item in attachments] == ["audio", "file", "video"]
    assert attachments[0].name.endswith(".silk")
    assert attachments[1].name == "报告.pdf" and attachments[1].mime == "application/pdf"
    assert attachments[2].name.endswith(".mp4")
    assert all(item.read() == plain for item in attachments)


async def _wait_for(predicate: Any, *, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件未在超时前满足")


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: _FakeClient) -> None:
    import liorium.frontend_wechat.frontend as frontend_module

    async def fake_get_client(_config: Any) -> _FakeClient:
        return client

    async def fake_release(_client: Any) -> None:
        return None

    monkeypatch.setattr(frontend_module, "get_client", fake_get_client)
    monkeypatch.setattr(frontend_module, "release_client", fake_release)


async def test_outbound_attachments_are_uploaded(monkeypatch: pytest.MonkeyPatch) -> None:
    from liorium.frontend import Attachment

    client = _FakeClient()
    _patch_client(monkeypatch, client)
    reply = Outbound(
        conversation="c1",
        id="t",
        source="turn",
        kind="reply",
        text="给你",
        attachments=(Attachment(kind="file", name="a.txt", data=b"x"),),
    )
    handle = _FakeHandle([reply], [])
    frontend = WechatFrontend(FrontendSpec(id="wechat", conversation="c1", config={}))
    await frontend.start(handle)
    try:
        await client.subs["c1"](
            Inbound("c1", "m1", "u1", text="hi", meta={"context_token": "ctx"})
        )
        await _wait_for(lambda: bool(client.media))
        assert client.media == [("c1", "file", "a.txt", b"x", "ctx")]
    finally:
        await frontend.stop()


async def test_outbox_files_are_sent_and_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    (outbox / "note.txt").write_text("hi", encoding="utf-8")
    (outbox / "pic.png").write_bytes(b"\x89PNG")

    handle = _FakeHandle([], [])
    handle.workspace = tmp_path
    frontend = WechatFrontend(FrontendSpec(id="wechat", conversation="c1", config={}))
    await frontend.start(handle)
    try:
        await client.subs["c1"](
            Inbound("c1", "m1", "u1", text="hi", meta={"context_token": "ctx"})
        )
        await frontend._flush_outbox(handle)  # noqa: SLF001
        assert [(item[1], item[2]) for item in client.media] == [
            ("file", "note.txt"),
            ("image", "pic.png"),
        ]
        assert list(outbox.iterdir()) == []
    finally:
        await frontend.stop()


async def test_slash_commands_are_handled_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    handle = _FakeHandle([], [])
    frontend = WechatFrontend(FrontendSpec(id="wechat", conversation="c1", config={}))
    await frontend.start(handle)
    try:
        callback = client.subs["c1"]

        async def send(text: str) -> None:
            await callback(
                Inbound("c1", f"m-{text}", "u1", text=text, meta={"context_token": "ctx"})
            )

        await send("/status")
        await _wait_for(lambda: any("agent-1" in item[1] for item in client.sent))
        await _wait_for(lambda: any("模型：fake::chat" in item[1] for item in client.sent))
        await _wait_for(
            lambda: any("累计：1,280 tokens · 模型调用 2 次" in item[1] for item in client.sent)
        )
        await send("/clear")
        await _wait_for(lambda: handle.reset_calls == 1)
        await send("/compact")
        await _wait_for(lambda: any("压缩完成" in item[1] for item in client.sent))
        await send("/stop")
        await _wait_for(lambda: any("已请求中断" in item[1] for item in client.sent))
        await send("/nope")
        await _wait_for(lambda: any("未知命令" in item[1] for item in client.sent))

        assert handle.delivered == []
        assert all(token == "ctx" for _, _, token in client.sent)
    finally:
        await frontend.stop()


async def test_extended_slash_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    handle = _FakeHandle([], [])
    handle.workspace = tmp_path
    frontend = WechatFrontend(FrontendSpec(id="wechat", conversation="c1", config={}))
    await frontend.start(handle)
    try:
        callback = client.subs["c1"]

        async def send(text: str) -> None:
            await callback(
                Inbound("c1", f"m-{text}", "u1", text=text, meta={"context_token": "ctx"})
            )

        await send("/usage")
        await _wait_for(lambda: any("Token 用量" in item[1] for item in client.sent))
        usage_text = "\n".join(item[1] for item in client.sent)
        assert "上下文：1,234 / 8,000（15.4%）" in usage_text
        assert "压缩阈值：6,400" in usage_text
        assert "总计：1,280 tokens · 模型调用 2 次" in usage_text

        await send("/usage reset")
        await _wait_for(lambda: handle.reset_usage_calls == 1)
        await _wait_for(lambda: any("已清空" in item[1] for item in client.sent))

        await send("/todo")
        await _wait_for(lambda: any("写周报" in item[1] for item in client.sent))
        await send("/subagents")
        await _wait_for(lambda: any("research" in item[1] for item in client.sent))
        await send("/subagents research")
        await _wait_for(lambda: any("工具：read, find" in item[1] for item in client.sent))
        await send("/tools")
        await _wait_for(lambda: any("工具（3）" in item[1] for item in client.sent))
        await send("/skills")
        await _wait_for(lambda: any("debug" in item[1] for item in client.sent))
        await send("/id")
        await _wait_for(lambda: any(str(tmp_path) in item[1] for item in client.sent))
        await send("/help /usage")
        await _wait_for(lambda: any("用法：/usage" in item[1] for item in client.sent))

        assert handle.delivered == []
        assert all(token == "ctx" for _, _, token in client.sent)
    finally:
        await frontend.stop()


async def test_usage_hides_stale_context_after_compact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    handle = _FakeHandle([], [])
    handle.usage_snapshot = UsageSnapshot(
        model=handle.model,
        totals=handle.usage_snapshot.totals,
        context_stale=True,
        context_window=8000,
        compact_threshold=6400,
    )
    frontend = WechatFrontend(FrontendSpec(id="wechat", conversation="c1", config={}))
    await frontend.start(handle)
    try:
        await client.subs["c1"](
            Inbound("c1", "m-usage", "u1", text="/usage", meta={"context_token": "ctx"})
        )
        await _wait_for(
            lambda: any("压缩后待下一回合上报" in item[1] for item in client.sent)
        )
        assert not any("上下文：0 /" in item[1] for item in client.sent)
    finally:
        await frontend.stop()


def test_wechat_config_is_strict() -> None:
    with pytest.raises(Exception):
        WechatConfig.model_validate({"account": "a", "peer": None, "bogus": 1})


def _collector(sink: list[Inbound]):
    async def collect(inbound: Inbound) -> None:
        sink.append(inbound)

    return collect


async def _noop(_delay: float) -> None:
    return None
