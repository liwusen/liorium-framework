"""NimbleHub：进程级 HTTP / WebSocket 传输层。

职责边界（见 ``docs/plans/2026-11-20-nimble-window.md``）：

- **只做传输**：token、页面、WS、出站序号、console 文本、tunnel；
- 唤醒策略在 realm：hub 把页面消息交给注册的 frontend 回调，由 frontend
  ``send_to_realm("nimble", "nimble.message", ...)``；
- 一个进程一个 hub、一个 Quick Tunnel；窗口按 owner ``(agent_id, inbox_dir)`` 隔离。

``aiohttp`` 是可选能力依赖（``liorium[nimble]``）：模块 import 不要求它存在，
真正启动 hub 时才报出可读的安装提示。
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Awaitable, Callable, Deque

from .cloudflared import CloudflaredError, CloudflaredTunnel, resolve_cloudflared, start_tunnel
from .config import NimbleFrontendConfig

__all__ = [
    "NimbleHub",
    "NimbleWindow",
    "NoFrontendError",
    "get_hub",
    "reset_hub",
]

_LOG = logging.getLogger("liorium.nimble.hub")
_OWNER = tuple[str, str]
_PageHandler = Callable[[str, Any, bool], Awaitable[bool] | bool]

try:  # pragma: no cover - 导入失败只在没装 extra 时发生
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None  # type: ignore[assignment]


class NoFrontendError(RuntimeError):
    """窗口存在，但没有 frontend 认领它的 owner（消息无法投递给 Agent）。"""


def _jsonable(value: Any) -> Any:
    """只允许 JSON 可序列化载荷；不可序列化时用文本兜底。"""
    import json

    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return str(value)


@dataclass
class NimbleWindow:
    window_id: str
    token: str
    title: str
    html: str
    owner: _OWNER
    recall_text: str
    metadata: dict[str, Any]
    lifespan: int
    created_at: float
    expires_at: float
    summary_text: str = ""
    console: list[str] = field(default_factory=list)
    outbound: Deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=200))
    next_seq: int = 1
    senders: set[Any] = field(default_factory=set)
    closed: bool = False
    close_reason: str = ""
    last_wake_at: float = 0.0

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at


class NimbleHub:
    """进程级单例；由 frontend 配置、由 realm 创建窗口。"""

    def __init__(self) -> None:
        self._config: NimbleFrontendConfig | None = None
        self._windows: dict[str, NimbleWindow] = {}
        self._tokens: dict[str, str] = {}
        self._handlers: dict[_OWNER, _PageHandler] = {}
        self._frontends: dict[_OWNER, int] = {}
        self._start_lock = asyncio.Lock()
        self._runner: Any = None
        self._site: Any = None
        self._tunnel: CloudflaredTunnel | None = None
        self._local_base: str = ""
        self._port: int = 0
        self._tunnel_error: str = ""
        self._stopping: bool = False
        self._started: bool = False

    # -- 配置 / frontend 认领 -------------------------------------------

    @property
    def configured(self) -> bool:
        return self._config is not None

    @property
    def config(self) -> NimbleFrontendConfig:
        if self._config is None:
            raise RuntimeError("nimble hub 尚未由 frontend 配置")
        return self._config

    def configure(self, config: NimbleFrontendConfig) -> NimbleFrontendConfig:
        """首个 config 生效；后续不同配置只告警，不悄悄换端口/域名。"""
        if self._config is None:
            self._config = config
            return config
        if self._config.model_dump() != config.model_dump():
            _LOG.warning(
                "nimble hub 已由首个 frontend 配置；忽略后续不同配置（已生效 %s）",
                self._config.model_dump(),
            )
        return self._config

    def register_frontend(self, owner: _OWNER, handler: _PageHandler) -> None:
        self._handlers[owner] = handler
        self._frontends[owner] = self._frontends.get(owner, 0) + 1

    async def unregister_frontend(self, owner: _OWNER) -> None:
        self._handlers.pop(owner, None)
        count = self._frontends.get(owner, 0) - 1
        if count > 0:
            self._frontends[owner] = count
        else:
            self._frontends.pop(owner, None)
        await self._maybe_stop()

    @property
    def public_base(self) -> str:
        """当前可用的公网基址；没有 tunnel 时是本地地址。"""
        if self._config is not None and self._config.public_url.strip():
            return self._config.public_url.strip().rstrip("/")
        if self._tunnel is not None and self._tunnel.process.returncode is None:
            return self._tunnel.url
        return self._local_base

    @property
    def remote_available(self) -> bool:
        if self._config is not None and self._config.public_url.strip():
            return True
        return self._tunnel is not None and self._tunnel.process.returncode is None

    @property
    def tunnel_error(self) -> str:
        return self._tunnel_error

    @property
    def local_base(self) -> str:
        return self._local_base

    # -- 生命周期 -------------------------------------------------------

    async def ensure_started(self) -> None:
        """懒启动本地 server + tunnel；可被多个窗口并发调用。"""
        if self._stopping:
            raise RuntimeError("nimble hub 正在停止")
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            if web is None:
                raise RuntimeError(
                    "nimble 前端需要 aiohttp：pip install 'liorium[nimble]'"
                )
            if self._config is None:
                raise RuntimeError("nimble hub 尚未由 frontend 配置（检查 profile.frontends）")

            app = web.Application()
            app.router.add_get("/healthz", self._health)
            app.router.add_get("/n/{token}", self._page)
            app.router.add_get("/n/{token}/client.js", self._client_js)
            app.router.add_get("/n/{token}/ws", self._ws)
            app.router.add_get("/n/{token}/api/console", self._api_console)
            app.router.add_get("/n/{token}/api/info", self._api_info)
            app.router.add_post("/n/{token}/api/message", self._api_message)
            app.router.add_post("/n/{token}/api/close", self._api_close)

            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            config = self._config
            self._site = web.TCPSite(self._runner, config.host, config.port)
            await self._site.start()
            self._port = self._detect_port()
            visible_host = config.host
            if visible_host in {"0.0.0.0", "::", ""}:
                visible_host = "127.0.0.1"
            if config.host not in {"127.0.0.1", "localhost", "::1"}:
                _LOG.warning(
                    "nimble HTTP 绑定在 %s（绕过 tunnel 直接暴露）；确认这是你要的",
                    config.host,
                )
            self._local_base = f"http://{visible_host}:{self._port}"
            self._started = True

            if config.tunnel and not config.public_url.strip():
                await self._start_tunnel()
            _LOG.info("nimble hub started at %s（public=%s）", self._local_base, self.public_base)

    def _detect_port(self) -> int:
        if self._config is not None and self._config.port:
            return self._config.port
        server = getattr(getattr(self._site, "_server", None), "sockets", None)
        if server:
            try:
                return int(server[0].getsockname()[1])
            except (OSError, IndexError):
                pass
        addresses = getattr(self._runner, "addresses", None) or ()
        if addresses:
            return int(addresses[0][1])
        raise RuntimeError("无法确定 nimble HTTP 监听端口")

    async def _start_tunnel(self) -> None:
        config = self.config
        try:
            binary = await resolve_cloudflared(
                explicit=config.cloudflared_path,
                auto_download=config.auto_download,
                github_proxy=config.github_proxy,
            )
            self._tunnel = await start_tunnel(
                binary,
                f"http://127.0.0.1:{self._port}",
                timeout=config.tunnel_timeout,
                log=_LOG,
            )
            _LOG.info("nimble Cloudflare Quick Tunnel: %s", self._tunnel.url)
        except CloudflaredError as exc:
            self._tunnel_error = str(exc)
            _LOG.warning("nimble Quick Tunnel 不可用，退回本地地址: %s", exc)

    async def _maybe_stop(self) -> None:
        """没有 frontend 且没有窗口时释放端口与 tunnel。"""
        if self._windows or self._frontends or not self._started or self._stopping:
            return
        await self.stop()

    async def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        try:
            for window in list(self._windows.values()):
                await self._close_window(window, reason="hub_stopped", notify=True)
            if self._tunnel is not None:
                await self._tunnel.stop()
                self._tunnel = None
            if self._runner is not None:
                await self._runner.cleanup()
                self._runner = None
                self._site = None
            self._local_base = ""
            self._port = 0
            self._started = False
        finally:
            self._stopping = False

    # -- 窗口 -----------------------------------------------------------

    def new_window_id(self) -> str:
        return f"nimble_{uuid.uuid4().hex}"

    async def create_window(
        self,
        *,
        title: str,
        html: str,
        owner: _OWNER,
        recall_text: str,
        metadata: dict[str, Any] | None = None,
        lifespan: int = 1800,
        summary_text: str = "",
    ) -> NimbleWindow:
        await self.ensure_started()
        window_id = self.new_window_id()
        token = secrets.token_urlsafe(32)
        now = time.time()
        window = NimbleWindow(
            window_id=window_id,
            token=token,
            title=title,
            html=html,
            owner=owner,
            recall_text=recall_text,
            metadata=dict(metadata or {}),
            lifespan=max(1, int(lifespan)),
            created_at=now,
            expires_at=now + max(1, int(lifespan)),
            summary_text=summary_text,
        )
        self._windows[window_id] = window
        self._tokens[token] = window_id
        _LOG.info("nimble window created: %s owner=%s", window_id, owner)
        return window

    def get(self, window_id: str) -> NimbleWindow | None:
        return self._windows.get(window_id)

    def by_token(self, token: str) -> NimbleWindow | None:
        window_id = self._tokens.get(token)
        return self._windows.get(window_id) if window_id else None

    def list_windows(self, owner: _OWNER | None = None) -> list[NimbleWindow]:
        items = list(self._windows.values())
        if owner is not None:
            items = [item for item in items if item.owner == owner]
        return sorted(items, key=lambda item: item.created_at)

    def window_link(self, window: NimbleWindow) -> str:
        return f"{self.public_base}/n/{window.token}"

    async def close_window(
        self, window_id: str, *, reason: str = "closed", notify: bool = True
    ) -> NimbleWindow | None:
        window = self._windows.get(window_id)
        if window is None:
            return None
        await self._close_window(window, reason=reason, notify=notify)
        return window

    async def _close_window(
        self, window: NimbleWindow, *, reason: str, notify: bool
    ) -> None:
        if window.closed:
            return
        window.closed = True
        window.close_reason = reason
        if notify:
            await self._broadcast(window, {"type": "closed", "reason": reason})
            for ws in list(window.senders):
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001
                    pass
        window.senders.clear()
        self._windows.pop(window.window_id, None)
        self._tokens.pop(window.token, None)
        await self._maybe_stop()

    # -- console / 出站 -------------------------------------------------

    def append_console(self, window_id: str, line: str) -> None:
        window = self._windows.get(window_id)
        if window is not None:
            window.console.append(line)

    def read_console(self, window_id: str) -> str:
        window = self._windows.get(window_id)
        if window is None:
            return ""
        return "\n".join(window.console)

    def summary(self, window_id: str) -> str:
        window = self._windows.get(window_id)
        return window.summary_text if window is not None else ""

    def write_summary(self, window_id: str, text: str) -> None:
        window = self._windows.get(window_id)
        if window is not None:
            window.summary_text = text

    async def publish(self, window_id: str, payload: Any) -> None:
        """Agent → 页面：分配 ``seq``、入重放缓冲、推给所有连接。"""
        window = self._windows.get(window_id)
        if window is None or window.closed:
            return
        item = {"seq": window.next_seq, "payload": _jsonable(payload)}
        window.next_seq += 1
        window.outbound.append(item)
        await self._broadcast(
            window, {"type": "message", "seq": item["seq"], "payload": item["payload"]}
        )

    async def _broadcast(self, window: NimbleWindow, data: dict[str, Any]) -> None:
        for ws in list(window.senders):
            try:
                await ws.send_json(data)
            except Exception:  # noqa: BLE001
                window.senders.discard(ws)

    # -- 页面消息分发 ---------------------------------------------------

    async def dispatch_message(
        self, window: NimbleWindow, payload: Any, wake: bool
    ) -> bool:
        """把页面消息交给认领 owner 的 frontend；返回是否已投递。"""
        handler = self._handlers.get(window.owner)
        if handler is None:
            raise NoFrontendError(
                f"nimble 窗口 {window.window_id} 没有 frontend 认领（宿主未连接）"
            )
        debounce = self.config.wake_debounce_ms / 1000.0
        now = time.time()
        effective_wake = bool(wake)
        if effective_wake and debounce > 0 and now - window.last_wake_at < debounce:
            effective_wake = False
        if effective_wake:
            window.last_wake_at = now
        result = handler(window.window_id, payload, effective_wake)
        if asyncio.iscoroutine(result):
            result = await result
        return bool(result)

    # -- HTTP / WS ------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        }

    async def _health(self, request: Any) -> Any:
        return web.json_response({"ok": True, "windows": len(self._windows)}, headers=self._headers())

    async def _page(self, request: Any) -> Any:
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        body = _PAGE_SHELL.format(
            title=html_lib.escape(window.title or "灵动交互"),
            token=window.token,
            content=window.html,
        )
        return web.Response(
            text=body, content_type="text/html", charset="utf-8", headers=self._headers()
        )

    async def _client_js(self, request: Any) -> Any:
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        return web.Response(
            text=_CLIENT_JS,
            content_type="application/javascript",
            charset="utf-8",
            headers=self._headers(),
        )

    async def _api_console(self, request: Any) -> Any:
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        return web.Response(text=self.read_console(window.window_id), headers=self._headers())

    async def _api_info(self, request: Any) -> Any:
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        return web.json_response(
            {
                "window_id": window.window_id,
                "title": window.title,
                "created_at": window.created_at,
                "expires_at": window.expires_at,
                "seq": window.next_seq - 1,
            },
            headers=self._headers(),
        )

    async def _read_json(self, request: Any) -> dict[str, Any]:
        if request.content_length is not None and request.content_length > self.config.max_message_bytes:
            raise web.HTTPRequestEntityTooLarge(
                max_size=self.config.max_message_bytes, actual_size=request.content_length
            )
        raw = await request.read()
        if len(raw) > self.config.max_message_bytes:
            raise web.HTTPRequestEntityTooLarge(
                max_size=self.config.max_message_bytes, actual_size=len(raw)
            )
        if not raw:
            return {}
        import json

        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text="invalid JSON") from exc
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="JSON object required")
        return data

    async def _api_message(self, request: Any) -> Any:
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        data = await self._read_json(request)
        try:
            delivered = await self.dispatch_message(
                window, data.get("payload"), bool(data.get("wake", False))
            )
        except NoFrontendError as exc:
            return web.json_response({"error": str(exc)}, status=503, headers=self._headers())
        return web.json_response(
            {"ok": delivered, "window_id": window.window_id}, headers=self._headers()
        )

    async def _api_close(self, request: Any) -> Any:
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        data = await self._read_json(request)
        reason = str(data.get("reason") or "closed_by_user")
        by_agent = bool(data.get("by_agent", False))
        try:
            delivered = await self.dispatch_message(
                window,
                {"type": "window-closed", "reason": reason, "by_agent": by_agent},
                False,
            )
        except NoFrontendError:
            delivered = False
        await self.close_window(window.window_id, reason=reason)
        return web.json_response(
            {"ok": delivered, "closed": True}, headers=self._headers()
        )

    def _origin_ok(self, request: Any) -> bool:
        origin = request.headers.get("Origin", "").strip()
        if not origin:
            return True
        from urllib.parse import urlsplit

        host = urlsplit(origin).netloc.lower()
        current = (request.host or "").lower()
        if host == current:
            return True
        if host.startswith("127.0.0.1") or host.startswith("localhost"):
            return True
        return False

    async def _ws(self, request: Any) -> Any:
        if not self._origin_ok(request):
            raise web.HTTPForbidden(text="origin not allowed")
        window = self.by_token(request.match_info["token"])
        if window is None or window.closed:
            raise web.HTTPNotFound()
        ws = web.WebSocketResponse(
            heartbeat=30.0,
            max_msg_size=self.config.max_message_bytes,
        )
        await ws.prepare(request)
        window.senders.add(ws)
        try:
            after_raw = request.query.get("after", "0")
            try:
                after = max(0, int(after_raw))
            except ValueError:
                after = 0
            for item in list(window.outbound):
                if item["seq"] > after:
                    await ws.send_json(
                        {
                            "type": "message",
                            "seq": item["seq"],
                            "payload": item["payload"],
                        }
                    )
            async for message in ws:
                if message.type != web.WSMsgType.TEXT:
                    continue
                import json

                if len(message.data) > self.config.max_message_bytes:
                    await ws.send_json({"type": "error", "error": "message too large"})
                    continue
                try:
                    data = json.loads(message.data)
                except ValueError:
                    await ws.send_json({"type": "error", "error": "invalid JSON"})
                    continue
                if not isinstance(data, dict):
                    await ws.send_json({"type": "error", "error": "JSON object required"})
                    continue
                kind = str(data.get("type") or "")
                if kind == "message":
                    request_id = data.get("request_id")
                    try:
                        delivered = await self.dispatch_message(
                            window, data.get("payload"), bool(data.get("wake", False))
                        )
                    except NoFrontendError as exc:
                        if request_id is not None:
                            await ws.send_json(
                                {"type": "error", "request_id": request_id, "error": str(exc)}
                            )
                        continue
                    if request_id is not None:
                        await ws.send_json(
                            {
                                "type": "ack",
                                "request_id": request_id,
                                "ok": delivered,
                            }
                        )
                elif kind == "close":
                    reason = str(data.get("reason") or "closed_by_user")
                    by_agent = bool(data.get("by_agent", False))
                    try:
                        await self.dispatch_message(
                            window,
                            {
                                "type": "window-closed",
                                "reason": reason,
                                "by_agent": by_agent,
                            },
                            False,
                        )
                    except NoFrontendError:
                        pass
                    await self.close_window(window.window_id, reason=reason)
                    break
        finally:
            window.senders.discard(ws)
            if not ws.closed:
                await ws.close()
        return ws


# ---------------------------------------------------------------------------
# 进程级单例
# ---------------------------------------------------------------------------

_HUB: NimbleHub | None = None


def get_hub() -> NimbleHub:
    global _HUB
    if _HUB is None:
        _HUB = NimbleHub()
    return _HUB


async def reset_hub() -> None:
    """关闭并丢弃单例（测试 / 宿主重启用）。"""
    global _HUB
    hub, _HUB = _HUB, None
    if hub is not None:
        await hub.stop()


# ---------------------------------------------------------------------------
# 页面资源（随包发布）
# ---------------------------------------------------------------------------


def _asset(name: str) -> str:
    return resources.files("liorium.nimble").joinpath("assets", name).read_text(encoding="utf-8")


_CLIENT_JS = _asset("client.js")

_PAGE_SHELL = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<script src="/n/{token}/client.js"></script>
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; min-height: 100%; background: #f4f6fa; color: #1a2433;
    font-family: 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif; }}
  body {{ display: flex; justify-content: center; padding: 18px; }}
  #nimble-shell {{ width: min(720px, 100%); background: rgba(255,255,255,0.96);
    border: 1px solid rgba(190,201,217,0.78); border-radius: 16px;
    box-shadow: 0 16px 38px rgba(32,55,91,0.14); overflow: hidden; }}
  #nimble-header {{ display: flex; align-items: center; justify-content: space-between;
    gap: 12px; padding: 12px 14px; background: rgba(63,107,232,0.08);
    font-weight: 700; }}
  #nimble-close {{ border: none; background: transparent; color: #647086;
    font-size: 22px; line-height: 1; cursor: pointer; padding: 2px 6px; }}
  #nimble-content {{ padding: 12px; }}
  #nimble-closed {{ display: none; padding: 28px 16px; text-align: center;
    color: #647086; font-weight: 600; }}
  body.nimble-closed #nimble-content {{ display: none; }}
  body.nimble-closed #nimble-closed {{ display: block; }}
</style>
</head>
<body>
<div id="nimble-shell">
  <div id="nimble-header">
    <span>{title}</span>
    <button id="nimble-close" type="button" aria-label="关闭">×</button>
  </div>
  <div id="nimble-content">{content}</div>
  <div id="nimble-closed">窗口已结束</div>
</div>
</body>
</html>
"""
