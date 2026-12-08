"""Gateway 根页面：按 conversation 分组的主索引 + 主密码登录。

索引只展示前端登记的链接；密码为空时整个入口返回 404。链接和页面本身都不缓存，
避免带 token 的地址被中间层保存。
"""

from __future__ import annotations

import html
import json
import secrets
import time
from collections import defaultdict
from collections.abc import Mapping
from threading import Lock
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from liorium.frontend import IndexLink, list_index_links

__all__ = ["COOKIE_NAME", "SESSION_TTL", "build_index_router"]

COOKIE_NAME = "liorium_index"
SESSION_TTL = 12 * 60 * 60
_MAX_LOGIN_BODY = 4096
_FAILURE_WINDOW = 60.0
_MAX_FAILURES = 8

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}


class _IndexAuth:
    """主密码会话；密码改动后旧会话立即失效。"""

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._lock = Lock()
        self._password = ""
        self._sessions: dict[str, float] = {}
        self._failures: dict[str, list[float]] = {}

    def password(self) -> str:
        value = str(getattr(self._pool, "index_password", "") or "")
        with self._lock:
            if value != self._password:
                self._password = value
                self._sessions.clear()
        return value

    def authenticated(self, token: str | None) -> bool:
        self.password()
        if not token:
            return False
        now = time.monotonic()
        with self._lock:
            expires = self._sessions.get(token)
            if expires is None:
                return False
            if expires <= now:
                self._sessions.pop(token, None)
                return False
            return True

    def allowed(self, client: str) -> bool:
        now = time.monotonic()
        with self._lock:
            attempts = [
                item
                for item in self._failures.get(client, [])
                if item > now - _FAILURE_WINDOW
            ]
            if attempts:
                self._failures[client] = attempts
            else:
                self._failures.pop(client, None)
            return len(attempts) < _MAX_FAILURES

    def failed(self, client: str) -> None:
        now = time.monotonic()
        with self._lock:
            attempts = [
                item
                for item in self._failures.get(client, [])
                if item > now - _FAILURE_WINDOW
            ]
            attempts.append(now)
            self._failures[client] = attempts

    def succeeded(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)

    def login(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = time.monotonic() + SESSION_TTL
        return token

    def logout(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)


def _html(body: str, *, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers=_SECURITY_HEADERS)


def _display_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme:
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
    return parsed.path or "/"


def _has_token(url: str) -> bool:
    return "token=" in urlsplit(url).query


def _document(title: str, body: str) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>{_STYLE}</style>
</head>
<body>
{body}
</body>
</html>"""


def _login_html(*, error: str = "") -> str:
    error_html = (
        f'<p class="form-error" role="alert">{html.escape(error)}</p>' if error else ""
    )
    return _document(
        "主索引 · Liorium",
        f"""<main class="login-wrap">
  <section class="login-card">
    <div class="eyebrow">LIORIUM / GATEWAY</div>
    <h1>主索引</h1>
    <p class="login-lead">输入主密码，查看各会话已注册的页面。</p>
    <form method="post" action="/index/login" class="login-form">
      <label for="password">主密码</label>
      <input id="password" name="password" type="password" autocomplete="current-password" autofocus required>
      {error_html}
      <button type="submit" class="btn btn-primary">进入主索引</button>
    </form>
    <p class="login-foot">密码配置在 <code>pool.json</code> 的 <code>index.password</code>。</p>
  </section>
</main>""",
    )


def _index_html(links: list[IndexLink], conversations: tuple[str, ...]) -> str:
    by_conversation: dict[str, list[IndexLink]] = defaultdict(list)
    for link in links:
        by_conversation[link.conversation].append(link)

    order = list(conversations)
    for conversation in sorted(by_conversation):
        if conversation not in order:
            order.append(conversation)

    if not order:
        groups = (
            '<div class="empty"><strong>还没有会话</strong>'
            "<span>在 pool.json 里添加 route 后重启 Gateway。</span></div>"
        )
    else:
        groups = "".join(
            _conversation_html(conversation, by_conversation.get(conversation, []))
            for conversation in order
        )

    total = len(links)
    return _document(
        "主索引 · Liorium",
        f"""<header class="topbar">
  <div class="brand">
    <div class="eyebrow">LIORIUM / GATEWAY</div>
    <strong>主索引</strong>
  </div>
  <form method="post" action="/index/logout">
    <button type="submit" class="btn btn-ghost">退出</button>
  </form>
</header>
<main class="shell">
  <section class="hero">
    <div>
      <div class="kicker">CONVERSATIONS</div>
      <h1>按会话进入页面</h1>
      <p>链接由运行中的 Frontend 注册；页面地址已带访问 token，点击即可打开。</p>
    </div>
    <div class="stat"><strong>{total}</strong><span>个页面</span></div>
  </section>
  <div class="groups">{groups}</div>
</main>
<footer class="foot">索引随前端启停更新；刷新页面查看最新链接。</footer>""",
    )


def _conversation_html(conversation: str, links: list[IndexLink]) -> str:
    if links:
        cards = "".join(_link_html(link) for link in links)
    else:
        cards = (
            '<div class="empty small"><strong>暂无页面</strong>'
            '<span>该会话的前端尚未注册链接。</span></div>'
        )
    count = len(links)
    return f"""<section class="conversation">
  <header class="conversation-head">
    <div>
      <div class="kicker">CONVERSATION</div>
      <code class="conversation-id">{html.escape(conversation)}</code>
    </div>
    <span class="count">{count} 个页面</span>
  </header>
  <div class="links">{cards}</div>
</section>"""


def _link_html(link: IndexLink) -> str:
    description = (
        f'<p class="link-desc">{html.escape(link.description)}</p>'
        if link.description
        else ""
    )
    token = '<span class="token-badge">已带 token</span>' if _has_token(link.url) else ""
    href = html.escape(link.url, quote=True)
    return f"""<a class="link-card" href="{href}" target="_blank" rel="noopener noreferrer">
  <div class="link-top">
    <span class="link-title">{html.escape(link.title)}</span>
    <span class="link-arrow" aria-hidden="true">→</span>
  </div>
  {description}
  <div class="link-meta">
    <span class="frontend-id">{html.escape(link.frontend_id)}</span>
    <span class="url">{html.escape(_display_url(link.url))}</span>
    {token}
  </div>
</a>"""


async def _read_password(request: Request) -> str | None:
    body = await request.body()
    if not body or len(body) > _MAX_LOGIN_BODY:
        return None
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, Mapping):
            return None
        value = payload.get("password")
        return value if isinstance(value, str) else None
    try:
        values = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return None
    password = values.get("password")
    return password[0] if password else None


def _conversations(pool: Any) -> tuple[str, ...]:
    getter = getattr(pool, "conversations", None)
    if not callable(getter):
        return ()
    try:
        return tuple(str(item) for item in getter())
    except Exception:  # noqa: BLE001 - 索引展示失败不应影响登录
        return ()


def build_index_router(pool: Any) -> APIRouter:
    router = APIRouter()
    auth = _IndexAuth(pool)

    @router.get("/", include_in_schema=False)
    async def index_page(request: Request) -> Response:
        if not auth.password():
            return Response(status_code=404)
        if not auth.authenticated(request.cookies.get(COOKIE_NAME)):
            return _html(_login_html())
        return _html(_index_html(list_index_links(), _conversations(pool)))

    @router.post("/index/login", include_in_schema=False)
    async def login(request: Request) -> Response:
        expected = auth.password()
        if not expected:
            return Response(status_code=404)
        client = request.client.host if request.client is not None else "unknown"
        if not auth.allowed(client):
            return _html(
                _login_html(error="尝试次数过多，请稍后再试。"),
                status=429,
            )
        password = await _read_password(request)
        if password is None:
            return _html(_login_html(error="请求格式不正确。"), status=400)
        if not secrets.compare_digest(
            password.encode("utf-8"), expected.encode("utf-8")
        ):
            auth.failed(client)
            return _html(_login_html(error="密码错误，请重试。"), status=401)

        auth.succeeded(client)
        token = auth.login()
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=SESSION_TTL,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.post("/index/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        if not auth.password():
            return Response(status_code=404)
        auth.logout(request.cookies.get(COOKIE_NAME))
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    return router


_STYLE = """
:root {
  --bg: #f6f9fd;
  --panel: #f7fafe;
  --panel-strong: #ffffff;
  --border: #d9e2ed;
  --border-strong: #c5d1e0;
  --fg: #17212f;
  --muted: #5e6e85;
  --accent: #d63a3e;
  --accent-soft: #fdefef;
  --blue: #3a63d8;
  --blue-soft: #eef3ff;
  --ok: #237a4b;
  --shadow: 0 18px 40px -24px rgba(20, 33, 53, .35);
  --shadow-soft: 0 8px 20px -14px rgba(20, 33, 53, .28);
  --radius-xl: 14px;
  --radius-lg: 12px;
  --radius-md: 10px;
  --radius-sm: 8px;
  --font-ui: "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
  --font-display: "Segoe UI Variable Display", "Segoe UI", "Microsoft YaHei UI", sans-serif;
  --font-mono: "Cascadia Mono", "Cascadia Code", Consolas, "Courier New", monospace;
}
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; }
body {
  color: var(--fg);
  background: radial-gradient(circle at 12% 0%, #eef5ff 0, transparent 34rem), var(--bg);
  font-family: var(--font-ui);
  -webkit-font-smoothing: antialiased;
}
button, input { font: inherit; color: inherit; }
button { cursor: pointer; }
a { color: inherit; }
code { font-family: var(--font-mono); }
.eyebrow, .kicker { color: var(--muted); font: 600 10px/1.4 var(--font-mono); letter-spacing: .16em; text-transform: uppercase; }
.eyebrow::before { content: ""; display: inline-block; width: 14px; height: 2px; margin-right: 8px; border-radius: 1px; background: var(--accent); vertical-align: middle; }
.btn { display: inline-flex; align-items: center; justify-content: center; height: 34px; padding: 0 13px; border: 1px solid transparent; border-radius: var(--radius-sm); font: 600 12.5px/1 var(--font-ui); transition: background .15s ease, border-color .15s ease, transform .12s ease; }
.btn:hover { transform: translateY(-1px); }
.btn-primary { color: #fff; background: var(--accent); }
.btn-primary:hover { background: #c43337; }
.btn-ghost { color: #40506a; background: var(--panel-strong); border-color: var(--border); box-shadow: 0 1px 2px rgba(23, 33, 47, .04); }
.btn-ghost:hover { background: #f4f8fd; border-color: var(--border-strong); }
.login-wrap { min-height: 100vh; display: grid; place-items: center; padding: 28px; }
.login-card { width: min(430px, 100%); padding: 30px; border: 1px solid var(--border); border-radius: var(--radius-xl); background: var(--panel-strong); box-shadow: var(--shadow); }
.login-card h1 { margin: 10px 0 7px; font: 650 clamp(30px, 5vw, 42px)/1.08 var(--font-display); letter-spacing: -.03em; }
.login-lead { margin: 0 0 24px; color: var(--muted); font-size: 13px; line-height: 1.65; }
.login-form { display: grid; gap: 8px; }
.login-form label { color: #40506a; font-size: 12px; font-weight: 600; }
.login-form input { width: 100%; height: 38px; padding: 0 11px; border: 1px solid var(--border); border-radius: var(--radius-sm); background: #fff; outline: none; }
.login-form input:focus { border-color: var(--blue); box-shadow: 0 0 0 3px rgba(58, 99, 216, .15); }
.login-form .btn { width: 100%; height: 38px; margin-top: 4px; }
.form-error { margin: 2px 0 0; padding: 8px 10px; border: 1px solid #f4b3b8; border-radius: var(--radius-sm); color: #9a2931; background: #fff1f2; font-size: 12px; }
.login-foot { margin: 18px 0 0; color: var(--muted); font-size: 11.5px; line-height: 1.6; }
.login-foot code { color: #40506a; }
.topbar { width: min(1120px, calc(100% - 48px)); margin: 0 auto; padding: 25px 0 18px; display: flex; align-items: center; justify-content: space-between; gap: 16px; border-bottom: 1px solid var(--border); }
.brand { display: grid; gap: 3px; }
.brand strong { font: 650 19px/1.2 var(--font-display); letter-spacing: -.01em; }
.shell { width: min(1120px, calc(100% - 48px)); margin: 0 auto; padding: 46px 0 58px; }
.hero { display: flex; align-items: end; justify-content: space-between; gap: 28px; margin-bottom: 34px; }
.hero h1 { margin: 9px 0 9px; font: 650 clamp(32px, 5vw, 50px)/1.05 var(--font-display); letter-spacing: -.035em; }
.hero p { max-width: 580px; margin: 0; color: var(--muted); font-size: 13px; line-height: 1.7; }
.stat { flex: none; display: grid; gap: 2px; padding: 12px 16px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--panel-strong); box-shadow: var(--shadow-soft); text-align: right; }
.stat strong { font: 650 26px/1 var(--font-display); color: var(--accent); }
.stat span { color: var(--muted); font-size: 11px; }
.groups { display: grid; gap: 28px; }
.conversation-head { display: flex; align-items: end; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
.conversation-id { display: inline-block; margin-top: 5px; color: #26354a; font-size: 12px; overflow-wrap: anywhere; }
.count { flex: none; color: var(--muted); font: 11px/1.4 var(--font-mono); }
.links { display: grid; gap: 10px; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); }
.link-card { display: flex; flex-direction: column; gap: 9px; min-height: 104px; padding: 15px 16px 14px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--panel-strong); box-shadow: var(--shadow-soft); text-decoration: none; transition: transform .14s ease, border-color .14s ease, box-shadow .14s ease; }
.link-card:hover { transform: translateY(-2px); border-color: var(--border-strong); box-shadow: 0 14px 28px -18px rgba(20, 33, 53, .38); }
.link-top { display: flex; align-items: start; justify-content: space-between; gap: 10px; }
.link-title { font: 650 14.5px/1.35 var(--font-display); letter-spacing: -.01em; }
.link-arrow { color: var(--accent); font: 18px/1 var(--font-mono); transition: transform .14s ease; }
.link-card:hover .link-arrow { transform: translateX(3px); }
.link-desc { margin: 0; color: var(--muted); font-size: 12px; line-height: 1.55; }
.link-meta { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; margin-top: auto; color: #728198; font: 10.5px/1.4 var(--font-mono); }
.frontend-id { color: #40506a; font-weight: 600; }
.url { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }
.token-badge { padding: 2px 6px; border: 1px solid #c4e5d2; border-radius: 999px; color: var(--ok); background: #e9f7ef; font: 600 9.5px/1.2 var(--font-ui); }
.empty { display: grid; place-items: center; gap: 5px; min-height: 160px; padding: 24px; border: 1px dashed var(--border-strong); border-radius: var(--radius-lg); color: var(--muted); background: rgba(255,255,255,.45); text-align: center; font-size: 12.5px; }
.empty strong { color: var(--fg); font: 600 13px/1.4 var(--font-display); }
.empty.small { min-height: 92px; margin: 0; }
.foot { width: min(1120px, calc(100% - 48px)); margin: 0 auto; padding: 0 0 30px; color: var(--muted); font: 10.5px/1.5 var(--font-mono); }
@media (max-width: 640px) {
  .topbar, .shell, .foot { width: min(100% - 32px, 1120px); }
  .hero { align-items: start; flex-direction: column; gap: 18px; }
  .stat { text-align: left; }
  .links { grid-template-columns: 1fr; }
  .login-card { padding: 24px; }
}
"""
