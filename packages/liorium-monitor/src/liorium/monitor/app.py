"""Monitor 的 FastAPI 子路由：页面、静态资源、RPC 与事件 WebSocket。

路由挂在 ``MonitorFrontend.config.http_prefix`` 下；所有对外路径都是相对的，
因此页面既能在 Gateway 的 ``/f`` 下工作，也能被测试直接 include 到根应用。
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.websockets import WebSocketDisconnect

from liorium.frontend.http import get_registry

from .protocol import ACTION_SET, COOKIE_NAME, FRONTEND_ACTIONS, error_info, now_ms

if TYPE_CHECKING:  # pragma: no cover - 避免 frontend <-> app 循环导入
    from .frontend import ClientConn, MonitorFrontend

__all__ = ["build_router"]

_LOG = logging.getLogger("liorium.monitor.app")

_WS_GONE = (WebSocketDisconnect, RuntimeError)
_BUILD_HINT = "npm run build -w liorium-monitor-web"


class _ClientGone(Exception):
    """一个 WS 客户端结束；接收 / 发送两个任务靠它互相取消。"""


def _token_candidates(
    *, cookie: str | None, authorization: str | None, query: str | None
) -> list[str]:
    candidates: list[str] = []
    if cookie:
        candidates.append(cookie)
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            candidates.append(value.strip())
    if query:
        candidates.append(query)
    return [item for item in candidates if item]


def _matches(candidate: str, expected: str) -> bool:
    try:
        return secrets.compare_digest(candidate, expected)
    except TypeError:
        return False


def _token_ok(frontend: "MonitorFrontend", candidates: list[str]) -> bool:
    expected = frontend.token
    if not expected:
        return False
    return any(_matches(item, expected) for item in candidates)


def _normalize_origin(value: str) -> str:
    return value.strip().rstrip("/").lower()


def _origin_ok(origin: str | None, host: str, allowed: list[str] | tuple[str, ...]) -> bool:
    if origin is None or not origin.strip():
        return True
    if allowed:
        wanted = _normalize_origin(origin)
        return any(_normalize_origin(item) == wanted for item in allowed if item)
    try:
        netloc = urlsplit(origin.strip()).netloc
    except ValueError:
        return False
    if not netloc:
        return False
    return netloc.lower() == str(host or "").strip().lower()


def _request_token_candidates(request: Request) -> list[str]:
    return _token_candidates(
        cookie=request.cookies.get(COOKIE_NAME),
        authorization=request.headers.get("authorization"),
        query=request.query_params.get("token"),
    )


def _ws_token_candidates(ws: WebSocket) -> list[str]:
    return _token_candidates(
        cookie=ws.cookies.get(COOKIE_NAME),
        authorization=ws.headers.get("authorization"),
        query=ws.query_params.get("token"),
    )


def _authorize_http(frontend: "MonitorFrontend", request: Request) -> None:
    if not _token_ok(frontend, _request_token_candidates(request)):
        raise HTTPException(status_code=401, detail="unauthorized")
    if not _origin_ok(
        request.headers.get("origin"),
        request.headers.get("host", ""),
        frontend.config.allowed_origins,
    ):
        raise HTTPException(status_code=403, detail="forbidden origin")


def _ws_failure(frontend: "MonitorFrontend", ws: WebSocket) -> tuple[str, int] | None:
    if not _token_ok(frontend, _ws_token_candidates(ws)):
        return ("unauthorized", 1008)
    if not _origin_ok(
        ws.headers.get("origin"),
        ws.headers.get("host", ""),
        frontend.config.allowed_origins,
    ):
        return ("forbidden origin", 1008)
    return None


def _safe_relative(base: Path, rel: str) -> Path | None:
    """把 URL 里的相对路径安全落到 ``base`` 内。"""
    raw = str(rel or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        return None
    parts = raw.split("/")
    if any(part in ("", "..") for part in parts):
        return None
    candidate = Path(raw)
    if candidate.is_absolute() or candidate.drive or candidate.anchor:
        return None
    try:
        root = base.expanduser().resolve()
        target = (root / raw).resolve()
    except (OSError, RuntimeError):
        return None
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def _mime_for(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _encode(frame: Mapping[str, Any]) -> str:
    return json.dumps(frame, ensure_ascii=False, default=str)


def _missing_page_html(frontend: "MonitorFrontend") -> str:
    web_dir = frontend.web_dir
    return (
        "<!doctype html>\n<html lang=\"zh-CN\"><meta charset=\"utf-8\">"
        "<title>Liorium Monitor</title>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:44rem;margin:3rem auto\">"
        "<h1>Monitor 页面尚未构建</h1>"
        f"<p>请先构建前端，再把产物放到 <code>{web_dir}</code>：</p>"
        f"<pre>{_BUILD_HINT}</pre>"
        "<p>或设置环境变量 <code>LIORIUM_MONITOR_WEB_DIST</code> 指向已有的构建目录。</p>"
        "</body></html>"
    )


def build_router(frontend: "MonitorFrontend") -> APIRouter:
    """构造挂在 ``http_prefix`` 下的子路由（不含前缀本身）。"""
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index(request: Request) -> Response:
        _authorize_http(frontend, request)
        page = frontend.web_dir / "index.html"
        if page.is_file():
            response: Response = FileResponse(page, media_type="text/html; charset=utf-8")
        else:
            response = HTMLResponse(_missing_page_html(frontend), status_code=200)
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
        cookie_path = get_registry().url_path(frontend.prefix) or "/"
        response.set_cookie(
            COOKIE_NAME,
            frontend.token,
            path=cookie_path,
            httponly=True,
            samesite="lax",
            secure=scheme == "https",
        )
        return response

    @router.get("/assets/{path:path}", include_in_schema=False)
    async def asset(path: str) -> Response:
        target = _safe_relative(frontend.web_dir / "assets", path)
        if target is None or not target.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(target, media_type=_mime_for(target))

    @router.get("/api/health", include_in_schema=False)
    async def health(request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        status = frontend.handle.status()
        return {
            "ok": True,
            "agent_id": frontend._agent_id_of(status),
            "realm_id": frontend.config.realm_id,
        }

    @router.post("/api/rpc", include_in_schema=False)
    async def rpc(request: Request) -> Response:
        _authorize_http(frontend, request)
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > frontend.config.max_body_bytes:
                    raise HTTPException(status_code=413, detail="request body too large")
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid content-length") from None
        raw = await request.body()
        if len(raw) > frontend.config.max_body_bytes:
            raise HTTPException(status_code=413, detail="request body too large")
        try:
            payload = json.loads(raw or b"{}")
        except (ValueError, UnicodeDecodeError):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": {"type": "ValueError", "message": "invalid JSON"}},
            )
        if not isinstance(payload, Mapping):
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": {"type": "ValueError", "message": "body must be object"},
                },
            )
        action = payload.get("action")
        params = payload.get("params", {})
        if not isinstance(action, str) or action not in ACTION_SET:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": {"type": "RealmError", "message": f"unknown action: {action!r}"},
                },
            )
        if not isinstance(params, Mapping):
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": {"type": "RealmError", "message": "params must be object"},
                },
            )
        try:
            if action in FRONTEND_ACTIONS:
                result = frontend.frontend_rpc(action, dict(params))
            else:
                result = await asyncio.wait_for(
                    frontend.handle.send_to_realm(
                        frontend.config.realm_id,
                        action,
                        dict(params),
                    ),
                    timeout=frontend.config.rpc_timeout,
                )
        except asyncio.TimeoutError:
            return JSONResponse(
                content={
                    "ok": False,
                    "error": {"type": "TimeoutError", "message": "rpc timed out"},
                }
            )
        except Exception as exc:  # noqa: BLE001 - 错误按协议回给页面
            return JSONResponse(content={"ok": False, "error": error_info(exc)})
        return JSONResponse(content={"ok": True, "result": result})

    @router.websocket("/ws")
    async def ws_events(ws: WebSocket) -> None:
        await _serve_ws(frontend, ws)

    return router


async def _reject(ws: WebSocket, text: str, code: int) -> None:
    try:
        await ws.accept()
        await ws.send_text(_encode({"type": "notice", "text": text}))
        await ws.close(code=code)
    except _WS_GONE:
        return


async def _serve_ws(frontend: "MonitorFrontend", ws: WebSocket) -> None:
    failure = _ws_failure(frontend, ws)
    if failure is not None:
        await _reject(ws, *failure)
        return

    await ws.accept()
    client = frontend.add_client(name=str(ws.client) if ws.client else "")
    # 与 avatar 的 WS 循环同构：receive / queue 两个长期任务，谁先结束就取消另一个。
    # 这里用 ensure_future 而不是裸 asyncio.create_task；生命周期严格属于当前连接，
    # 在 finally 里取消，不进入前端的长任务表。
    receive_task = asyncio.ensure_future(_receive_loop(frontend, ws))
    send_task = asyncio.ensure_future(_send_loop(client, ws))
    try:
        await ws.send_text(_encode(frontend.hello()))
        done, _pending = await asyncio.wait(
            {receive_task, send_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            try:
                task.result()
            except _ClientGone:
                pass
    except _WS_GONE:
        return
    except _ClientGone:
        return
    except Exception:  # noqa: BLE001 - 单个连接异常不影响其它客户端
        _LOG.warning("monitor WS 连接异常关闭：%s", frontend.conversation, exc_info=True)
    finally:
        receive_task.cancel()
        send_task.cancel()
        frontend.remove_client(client)


async def _receive_loop(frontend: "MonitorFrontend", ws: WebSocket) -> None:
    while True:
        try:
            raw = await ws.receive_text()
        except _WS_GONE as exc:
            raise _ClientGone from exc
        try:
            message = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(message, Mapping):
            continue
        if message.get("type") == "ping":
            await _safe_send(ws, {"type": "pong", "ts": now_ms()})


async def _send_loop(client: "ClientConn", ws: WebSocket) -> None:
    while True:
        frame = await client.queue.get()
        await _safe_send(ws, frame)
        if client.stop_code is not None:
            try:
                await ws.close(code=client.stop_code)
            except _WS_GONE:
                pass
            raise _ClientGone


async def _safe_send(ws: WebSocket, frame: Mapping[str, Any]) -> None:
    try:
        await ws.send_text(_encode(frame))
    except _WS_GONE as exc:
        raise _ClientGone from exc
