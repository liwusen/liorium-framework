"""二维码登录：``get_bot_qrcode`` → 轮询 ``get_qrcode_status`` → 落盘凭证。

状态机（官方协议）：``wait`` / ``scaned`` / ``confirmed`` / ``expired`` /
``need_verifycode`` / ``verify_code_blocked`` / ``scaned_but_redirect`` / ``binded_redirect``。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from . import protocol
from .store import Credentials, load_credentials, save_credentials

__all__ = ["LoginError", "login", "probe_token", "render_qr"]


class LoginError(RuntimeError):
    """登录失败（超时、过期、被拒绝、未绑定等）。"""


async def login(
    account: str,
    *,
    base_url: str = protocol.BASE_URL,
    root: str | Path | None = None,
    force: bool = False,
    no_qr: bool = False,
    timeout: float = 600.0,
    poll_interval: float = 1.0,
    http: httpx.AsyncClient | None = None,
    prompt: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Credentials:
    """扫码登录并把凭证写盘；已存在凭证时要求 ``force=True``。"""
    existing = load_credentials(account, root)
    if existing is not None and not force:
        raise LoginError(f"账号 {account!r} 已有凭证；要重新登录请加 --force")

    own_http = http is None
    client = http or httpx.AsyncClient(timeout=timeout)
    try:
        return await _login_flow(
            client,
            account=account,
            base_url=base_url.rstrip("/"),
            root=root,
            no_qr=no_qr,
            timeout=timeout,
            poll_interval=poll_interval,
            prompt=prompt,
            output=output,
            sleep=sleep,
        )
    finally:
        if own_http:
            await client.aclose()


async def _login_flow(
    http: httpx.AsyncClient,
    *,
    account: str,
    base_url: str,
    root: str | Path | None,
    no_qr: bool,
    timeout: float,
    poll_interval: float,
    prompt: Callable[[str], str],
    output: Callable[[str], None],
    sleep: Callable[[float], Awaitable[None]],
) -> Credentials:
    qr = await _post(
        http,
        base_url,
        "/ilink/bot/get_bot_qrcode",
        params={"bot_type": protocol.LOGIN_BOT_TYPE},
        payload={"local_token_list": []},
    )
    qrcode = str(qr.get("qrcode") or "")
    if not qrcode:
        raise LoginError(f"get_bot_qrcode 没有返回 qrcode: {protocol.redact(protocol.dumps(qr))}")
    _show(qr.get("qrcode_img_content"), no_qr=no_qr, output=output)

    verify_code: str | None = None
    refreshes = 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        params: dict[str, Any] = {"qrcode": qrcode}
        if verify_code:
            params["verify_code"] = verify_code
        status_payload = await _get(
            http, base_url, "/ilink/bot/get_qrcode_status", params=params
        )
        status = str(status_payload.get("status") or "")
        if status in ("wait", "scaned"):
            await sleep(poll_interval)
            continue
        if status == "need_verifycode":
            code = prompt("请输入手机微信上显示的配对码: ").strip()
            if not code:
                raise LoginError("配对码为空")
            verify_code = code
            continue
        if status == "verify_code_blocked":
            raise LoginError("配对码错误次数过多，请稍后再试")
        if status == "scaned_but_redirect":
            host = str(status_payload.get("redirect_host") or "").strip()
            if not host:
                raise LoginError("scaned_but_redirect 缺少 redirect_host")
            base_url = f"https://{host}"
            await sleep(poll_interval)
            continue
        if status == "binded_redirect":
            raise LoginError(
                f"该微信号已绑定其它 Bot（ilink_bot_id={status_payload.get('ilink_bot_id')}）"
            )
        if status == "expired":
            refreshes += 1
            if refreshes > 3:
                raise LoginError("二维码连续过期，请重新执行登录")
            qr = await _post(
                http,
                base_url,
                "/ilink/bot/get_bot_qrcode",
                params={"bot_type": protocol.LOGIN_BOT_TYPE},
                payload={"local_token_list": []},
            )
            qrcode = str(qr.get("qrcode") or "")
            verify_code = None
            output("二维码已过期，已刷新：")
            _show(qr.get("qrcode_img_content"), no_qr=no_qr, output=output)
            continue
        if status == "confirmed":
            token = str(status_payload.get("bot_token") or "")
            if not token:
                raise LoginError("confirmed 但没有返回 bot_token")
            credentials = Credentials(
                bot_token=token,
                baseurl=str(status_payload.get("baseurl") or base_url),
                ilink_bot_id=(
                    str(status_payload["ilink_bot_id"])
                    if status_payload.get("ilink_bot_id")
                    else None
                ),
                ilink_user_id=(
                    str(status_payload["ilink_user_id"])
                    if status_payload.get("ilink_user_id")
                    else None
                ),
            )
            path = save_credentials(credentials, account, root)
            output(f"登录成功：{path}")
            return credentials
        raise LoginError(f"未知登录状态: {status!r}")

    raise LoginError("登录超时（二维码未确认）")


def render_qr(content: str) -> bool:
    """终端 ASCII 二维码；``qrcode`` 没装返回 ``False``。"""
    try:
        import qrcode  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - 可选依赖
        return False
    try:
        code = qrcode.QRCode(border=1)
        code.add_data(content)
        code.make(fit=True)
        code.print_ascii(invert=True)
    except Exception:  # noqa: BLE001 - 渲染失败就退化为打印内容
        return False
    return True


def _show(content: Any, *, no_qr: bool, output: Callable[[str], None]) -> None:
    text = str(content or "").strip()
    if not text:
        raise LoginError("get_bot_qrcode 没有返回 qrcode_img_content")
    if no_qr or not render_qr(text):
        output("请用手机微信扫描下面的内容（或用 --no-qr 时自行打开）：")
        output(text)


async def probe_token(
    credentials: Credentials,
    *,
    context_token: str | None = None,
    http: httpx.AsyncClient | None = None,
    timeout: float = 20.0,
) -> int:
    """用 ``getconfig`` 探一次 token 是否还能用；返回业务 ``ret``。"""
    own = http is None
    client = http or httpx.AsyncClient(timeout=timeout)
    try:
        payload = await _post(
            client,
            credentials.baseurl.rstrip("/"),
            "/ilink/bot/getconfig",
            payload={
                "ilink_user_id": credentials.ilink_user_id or "",
                "context_token": context_token or "",
                "base_info": protocol.base_info(),
            },
            token=credentials.bot_token,
        )
        return protocol.ret_of(payload)
    finally:
        if own:
            await client.aclose()


async def _post(
    http: httpx.AsyncClient,
    base_url: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any],
    token: str | None = None,
) -> dict[str, Any]:
    response = await http.post(
        f"{base_url}{path}",
        params=params,
        json=payload,
        headers=protocol.headers(token),
    )
    response.raise_for_status()
    return _json(response)


async def _get(
    http: httpx.AsyncClient,
    base_url: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await http.get(f"{base_url}{path}", params=params, headers=protocol.headers())
    response.raise_for_status()
    return _json(response)


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise LoginError(f"服务端返回了非 JSON: {response.text[:200]!r}") from exc
    if not isinstance(data, dict):
        raise LoginError(f"服务端返回了非对象: {type(data).__name__}")
    return data
