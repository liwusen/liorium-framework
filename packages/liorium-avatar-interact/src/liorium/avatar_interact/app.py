"""``AvatarFrontend`` 的 FastAPI 路由：页面、静态资源、模型、WS、TTS/ASR/VAD。

安全边界（计划 §6.3）：

- token 来自 cookie ``liorium_avatar_token`` / ``Authorization: Bearer`` / ``?token=``，
  任何一路匹配即可；失败 401（WS 先发一帧 notice 再关闭）。
- ``allowed_origins`` 非空时 Origin 必须在白名单里（大小写不敏感、忽略尾斜杠）；
  为空时只接受同源（Origin 的 ``host:port`` == 请求 ``Host``）；没有 Origin 放行。
- 静态/模型路径一律 ``resolve()`` 后检查是否仍在根目录内，符号链接越界同样拒绝。

本模块不持有协议状态机之外的运行时：连接队列与广播在 :class:`AvatarFrontend` 里。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import mimetypes
import secrets
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Body,
    File,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.websockets import WebSocketDisconnected

from liorium.processor import get_processor_manager

from . import protocol
from .attachments import (
    StoredAttachment,
    delete_stored,
    list_stored,
    read_stored,
    store_upload,
)
from .commands import COMMANDS, filter_commands, parse_command, quick_action_for
from .quick import QUICK_ACTIONS, ptt_action, validate_payload

if TYPE_CHECKING:  # pragma: no cover - 只用于类型
    from .frontend import AvatarFrontend, ClientConn

__all__ = [
    "COOKIE_NAME",
    "MODEL_SUFFIX",
    "VAD_FRAME_BYTES",
    "build_router",
    "list_models",
]

_LOG = logging.getLogger("liorium.avatar_interact.app")

COOKIE_NAME = "liorium_avatar_token"
"""``GET /`` 成功后写的同源 cookie 名。"""

MODEL_SUFFIX = ".model3.json"
"""模型入口文件后缀（Live2D Cubism 4）。"""

MODEL_SCAN_DEPTH = 4
"""``/api/models`` 扫描 ``models_dir`` 的最大目录深度。"""

VAD_FRAME_BYTES = 2048
"""float32 × 512 @ 16k，恰好一帧。"""

VAD_READY_TIMEOUT = 120.0
"""等 VAD 子进程进入 ACTIVE 的上限（首次启动可能要下载/加载模型）。"""

VAD_DEGRADED_BACKOFF_SECONDS = 30.0
"""VAD 不可用时的重试间隔；期间连接保持，逐帧回 ``error`` 降级帧（Faust 同款）。"""

_WS_GONE = (WebSocketDisconnect, WebSocketDisconnected, RuntimeError)
"""发送/接收对端已消失时的异常族（Starlette 在 close 后发消息抛 RuntimeError 子类）。"""

BUILD_COMMAND = "npm run build -w liorium-avatar-web"

_ASSETS = "assets"

_MIME_BY_SUFFIX: dict[str, str] = {
    ".model3.json": "application/json",
    ".exp3.json": "application/json",
    ".physics3.json": "application/json",
    ".pose3.json": "application/json",
    ".cdi3.json": "application/json",
    ".json": "application/json",
    ".moc3": "application/octet-stream",
    ".mtn": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".map": "application/json",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
}


class TtsRequest(BaseModel):
    """``POST /tts`` 的 JSON 体。"""

    model_config = ConfigDict(extra="forbid")

    text: str = ""
    lang: str | None = None


class MessageRequest(BaseModel):
    """``POST /api/message`` 的 JSON 体（外部脚本投递文本/附件）。"""

    model_config = ConfigDict(extra="forbid")

    text: str = ""
    attachment_ids: list[str] = []
    message_id: str = ""


# ---------------------------------------------------------------------------
# 安全工具（token / Origin / 路径）
# ---------------------------------------------------------------------------


def _token_candidates(
    *, cookie: str | None, authorization: str | None, query: str | None
) -> list[str]:
    """三路 token 来源都收下，任意一路匹配即认证通过。"""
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
    except TypeError:  # 非 ASCII token 直接判失败，别让 compare_digest 抛出去
        return False


def _token_ok(frontend: "AvatarFrontend", candidates: list[str]) -> bool:
    expected = frontend.token
    if not expected:
        return False
    return any(_matches(item, expected) for item in candidates)


def _normalize_origin(value: str) -> str:
    return value.strip().rstrip("/").lower()


def _origin_ok(origin: str | None, host: str, allowed: list[str] | tuple[str, ...]) -> bool:
    """``allowed`` 非空看白名单；为空要求源与 Host 同源；没有 Origin 放行。"""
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


def _authorize_http(frontend: "AvatarFrontend", request: Request) -> None:
    """REST 守卫：先 401（token），再 403（Origin）。"""
    if not _token_ok(frontend, _request_token_candidates(request)):
        raise HTTPException(status_code=401, detail="unauthorized")
    if not _origin_ok(
        request.headers.get("origin"),
        request.headers.get("host", ""),
        frontend.config.allowed_origins,
    ):
        raise HTTPException(status_code=403, detail="forbidden origin")


def _ws_failure(frontend: "AvatarFrontend", ws: WebSocket) -> tuple[str, int] | None:
    """WS 握手期的认证结果；失败返回 ``(notice 文案, 关闭码)``。"""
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
    """把 URL 里的相对路径安全落到 ``base`` 内。

    拒绝：空串、``..``/空段、绝对路径（含 Windows 盘符）、``NUL``、以及 ``resolve()``
    后跑出 ``base`` 的符号链接。
    """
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


def mime_for(path: Path) -> str:
    """按后缀给模型/前端资源挑 MIME；未知后缀退回 ``guess_type``。"""
    name = path.name.lower()
    for suffix, mime in _MIME_BY_SUFFIX.items():
        if name.endswith(suffix):
            return mime
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _file_response(path: Path) -> Response:
    return FileResponse(path, media_type=mime_for(path))


# ---------------------------------------------------------------------------
# 模型扫描
# ---------------------------------------------------------------------------


def list_models(models_dir: str | Path, *, max_depth: int = MODEL_SCAN_DEPTH) -> list[str]:
    """递归扫 ``*.model3.json``（深度 ≤ ``max_depth``），返回相对 POSIX 路径。"""
    base = Path(models_dir).expanduser()
    if not base.is_dir():
        return []
    try:
        root = base.resolve()
    except OSError:
        return []
    found: list[str] = []

    def walk(directory: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                # 目录符号链接可能成环，文件符号链接不属模型目录，统一跳过。
                continue
            if entry.is_dir():
                walk(entry, depth + 1)
            elif entry.name.endswith(MODEL_SUFFIX) and entry.is_file():
                try:
                    found.append(entry.relative_to(root).as_posix())
                except ValueError:  # pragma: no cover - walk 起点就是 root
                    continue

    walk(root, 0)
    return found


# ---------------------------------------------------------------------------
# 状态帧
# ---------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    """把 status 快照转成 JSON 友好的普通对象（不依赖 pydantic）。"""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _agent_status(frontend: "AvatarFrontend") -> Any:
    try:
        status = frontend.handle.status()
    except RuntimeError:
        return {}
    except Exception:  # noqa: BLE001 - 状态查询失败不该拖垮连接
        _LOG.warning("读取 Agent 状态失败", exc_info=True)
        return {}
    return _jsonable(status)


def build_state_frame(frontend: "AvatarFrontend", ws: WebSocket) -> dict[str, Any]:
    """连接建立时的快照；``cubism_core_url`` 带挂载前缀（如 ``/f/avatar/alice/...``）。"""
    root_path = str(ws.scope.get("root_path") or "")
    cfg = frontend.config
    avatar = {
        "conversation": frontend.conversation,
        "tts": bool(cfg.tts_provider),
        "asr": bool(cfg.asr_provider),
        "vad": bool(cfg.vad.enabled),
        "cubism_core_url": frontend.cubism_core_url(root_path),
        "ptt_mode": bool(cfg.ptt_mode),
        "background": cfg.background,
        "attachments_max_files": cfg.attachments_max_files,
        "attachments_max_bytes": cfg.attachments_max_bytes,
    }
    return protocol.state_frame(
        status=_agent_status(frontend),
        models=list_models(cfg.models_dir),
        avatar=avatar,
    )


# ---------------------------------------------------------------------------
# WS 公共动作
# ---------------------------------------------------------------------------


async def _reject(ws: WebSocket, text: str, code: int) -> None:
    """握手期拒绝：accept → 一帧 notice → 关闭（浏览器能拿到原因）。"""
    try:
        await ws.accept()
        await ws.send_text(protocol.encode(protocol.notice(text)))
        await ws.close(code=code)
    except _WS_GONE:
        _LOG.debug("拒绝握手时客户端已断开", exc_info=True)


async def _send_notice(ws: WebSocket, text: str) -> None:
    await ws.send_text(protocol.encode(protocol.notice(text)))


# ---------------------------------------------------------------------------
# 命令 / 用量 / 附件辅助
# ---------------------------------------------------------------------------


async def _skill_names(frontend: "AvatarFrontend") -> tuple[str, ...]:
    """``handle.list_vfs("/skills")``；未挂 skills realm 时返回空（不报错）。"""
    try:
        names = await frontend.handle.list_vfs("/skills")
    except Exception:  # noqa: BLE001 - 技能补全是锦上添花，失败就空表
        _LOG.debug("列技能失败（忽略）：%s", frontend.conversation, exc_info=True)
        return ()
    return tuple(str(name) for name in names if str(name).strip())


async def _usage_payload(frontend: "AvatarFrontend") -> dict[str, Any]:
    snapshot = await frontend.handle.usage()
    return {
        "model": snapshot.model,
        "context_tokens": snapshot.context_tokens,
        "context_window": snapshot.context_window,
        "compact_threshold": snapshot.compact_threshold,
        "context_ratio": snapshot.context_ratio,
        "context_stale": snapshot.context_stale,
        "context_reported": snapshot.context_reported,
        "totals": _jsonable(snapshot.totals),
    }


def _attachment_ids(frame: Mapping[str, Any]) -> list[str]:
    raw = frame.get("attachment_ids")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(item).strip() for item in raw if str(item or "").strip()]


def _resolve_attachments(
    frontend: "AvatarFrontend", ids: list[str]
) -> tuple[list[Any], list[StoredAttachment], list[str]]:
    """把暂存 id 解析成 ``Attachment``；返回 ``(附件, 已落盘项, 丢失的 id)``。"""
    from liorium.frontend import Attachment

    attachments: list[Any] = []
    stored: list[StoredAttachment] = []
    missing: list[str] = []
    for attachment_id in ids:
        item = read_stored(frontend, attachment_id)
        if item is None:
            missing.append(attachment_id)
            continue
        data = item.path.read_bytes()
        attachments.append(
            Attachment(kind=item.kind, name=item.name, mime=item.mime, data=data)
        )
        stored.append(item)
    return attachments, stored, missing


def _drop_attachments(items: list[StoredAttachment]) -> None:
    for item in items:
        delete_stored(item)


async def _deliver_message(
    frontend: "AvatarFrontend",
    *,
    text: str,
    attachment_ids: list[str],
    message_id: str = "",
) -> str:
    """投递一条网页消息（WS `user_message` 与 `POST /api/message` 共用）。

    附件缺失抛 410；成功投递后删除暂存文件。正文不拼附件提示（`deliver` 自己加）。
    """
    attachments, stored, missing = _resolve_attachments(frontend, attachment_ids)
    if missing:
        raise HTTPException(
            status_code=410,
            detail=f"附件已过期或不存在：{', '.join(missing)}",
        )
    from liorium.frontend import Inbound

    fallback = f"web-{uuid.uuid4().hex[:12]}"
    mid = message_id.strip() or fallback
    await frontend.handle.deliver(
        Inbound(
            conversation=frontend.conversation,
            message_id=mid,
            sender="web",
            text=text,
            attachments=tuple(attachments),
        )
    )
    _drop_attachments(stored)
    return mid


WS_ACK_TTL = 10.0
"""WS 命令映射的存活上限：页面一直不回执时避免无限累积。"""


async def _safe_send(ws: WebSocket, frame: Mapping[str, Any]) -> None:
    try:
        await ws.send_text(protocol.encode(frame))
    except _WS_GONE:
        _LOG.debug("命令结果发送失败（连接已断开）", exc_info=True)


async def _start_command(
    frontend: "AvatarFrontend",
    ws: WebSocket,
    frame: Mapping[str, Any],
) -> None:
    """执行一条 WS ``command``。

    服务端命令立即回 ``command_result``；页面命令只广播 ``avatar.command`` 并登记
    ``ws_acks``，等 ``avatar.command_result`` 到达后再补发结果 —— 不能在收帧
    循环里等，否则回执那一帧永远读不进来。
    """
    ack_id = str(frame.get("id") or "")
    raw_name = str(frame.get("name") or "").strip()
    raw_args = str(frame.get("args") or "").strip()
    if not raw_name:
        await _safe_send(ws, protocol.command_result(ack_id, False, "命令不能为空"))
        return
    parsed = parse_command(raw_name if raw_name.startswith("/") else f"/{raw_name}")
    if parsed is None:
        await _safe_send(
            ws, protocol.command_result(ack_id, False, f"未知命令: {raw_name}")
        )
        return
    head, inline = parsed
    argument = f"{inline} {raw_args}".strip()

    if head.startswith("/skill:") or head == "/skill:":
        if not argument:
            await _safe_send(
                ws, protocol.command_result(ack_id, False, "/skill: 需要一个技能名")
            )
            return
        text = f"{head} {argument}".strip()
        fallback = f"web-{uuid.uuid4().hex[:12]}"
        from liorium.frontend import Inbound

        try:
            await frontend.handle.deliver(
                Inbound(
                    conversation=frontend.conversation,
                    message_id=fallback,
                    sender="web",
                    text=text,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 投递失败只回报给调用方
            await _safe_send(
                ws,
                protocol.command_result(
                    ack_id, False, f"{type(exc).__name__}: {exc}"
                ),
            )
            return
        await _safe_send(ws, protocol.command_result(ack_id, True, text))
        return

    spec = COMMANDS.get(head)
    if spec is None:
        await _safe_send(ws, protocol.command_result(ack_id, False, f"未知命令: {head}"))
        return

    if spec.handler == "quick":
        try:
            action_payload = quick_action_for(head, argument)
            assert action_payload is not None
            action, payload = action_payload
            clean = validate_payload(action, payload)
        except ValueError as exc:
            await _safe_send(ws, protocol.command_result(ack_id, False, str(exc)))
            return
        if ptt_action(action) and not frontend.config.ptt_mode:
            await _safe_send(ws, protocol.command_result(ack_id, False, "ptt_disabled"))
            return
        if not frontend.clients:
            await _safe_send(ws, protocol.command_result(ack_id, False, "no_client"))
            return
        command_id = frontend.broadcast_command(action, clean)
        frontend.ws_acks[command_id] = (
            ws,
            ack_id,
            asyncio.get_running_loop().time(),
        )
        return

    try:
        if head == "/help":
            lines = [
                f"{item.usage} — {item.detail}" for item in COMMANDS.values()
            ]
            lines.append("等价 REST：POST /api/quick/<action>")
            result = protocol.command_result(ack_id, True, "\n".join(lines))
        elif head == "/clear":
            await frontend.handle.reset_dialog()
            result = protocol.command_result(ack_id, True, "对话已清空")
        elif head == "/compact":
            ok = await frontend.handle.compact()
            result = protocol.command_result(
                ack_id, bool(ok), "压缩完成" if ok else "压缩未执行"
            )
        elif head == "/session":
            usage = await _usage_payload(frontend)
            text = (
                f"上下文 {usage['context_tokens']} / {usage['context_window']}"
                if usage["context_window"]
                else "上下文窗口未知"
            )
            if usage["context_stale"]:
                text += "（压缩后待重报）"
            result = protocol.command_result(ack_id, True, text)
        elif head == "/status":
            status = _agent_status(frontend)
            tools = ", ".join(frontend.handle.tool_names()) or "（无）"
            result = protocol.command_result(ack_id, True, f"{status}\n工具: {tools}")
        else:  # pragma: no cover - 注册表与实现不同步才会到这里
            result = protocol.command_result(ack_id, False, f"命令未实现: {head}")
    except Exception as exc:  # noqa: BLE001 - 单条命令失败只回报给调用方
        _LOG.warning("命令 %s 执行失败: %s", head, exc, exc_info=exc)
        result = protocol.command_result(
            ack_id, False, f"{type(exc).__name__}: {exc}"
        )
    await _safe_send(ws, result)


async def _handle_command_ack(
    frontend: "AvatarFrontend", frame: Mapping[str, Any]
) -> None:
    """页面回执：唤醒 REST 等待者，并给发起的 WS 补 ``command_result``。"""
    ack_id = str(frame.get("id") or "")
    ok = bool(frame.get("ok"))
    detail = str(frame.get("detail") or "")
    frontend.resolve_ack(ack_id, ok, detail)
    now = asyncio.get_running_loop().time()
    stale = [
        key
        for key, value in frontend.ws_acks.items()
        if now - value[2] > WS_ACK_TTL
    ]
    for key in stale:
        frontend.ws_acks.pop(key, None)
    pending = frontend.ws_acks.pop(ack_id, None)
    if pending is None:
        return
    ws, request_id, _ts = pending
    await _safe_send(ws, protocol.command_result(request_id, ok, detail))


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


def build_router(frontend: "AvatarFrontend") -> APIRouter:
    """构造挂在 ``http_prefix`` 下的子路由（不含前缀本身）。"""
    router = APIRouter()

    # -- 页面 -----------------------------------------------------------

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index(request: Request) -> Response:
        _authorize_http(frontend, request)
        index_html = frontend.web_dir / "index.html"
        if index_html.is_file():
            response: Response = FileResponse(
                index_html, media_type="text/html; charset=utf-8"
            )
        else:
            response = HTMLResponse(_missing_page_html(frontend), status_code=200)
        response.set_cookie(
            COOKIE_NAME,
            frontend.token,
            path="/",
            httponly=True,
            samesite="lax",
        )
        return response

    @router.get("/assets/{path:path}", include_in_schema=False)
    async def asset(path: str) -> Response:
        target = _safe_relative(frontend.web_dir / _ASSETS, path)
        if target is None or not target.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return _file_response(target)

    # -- 模型 -----------------------------------------------------------

    @router.get("/models/{path:path}", include_in_schema=False)
    async def model_file(path: str, request: Request) -> Response:
        _authorize_http(frontend, request)
        target = _safe_relative(frontend.models_dir, path)
        if target is None or not target.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return _file_response(target)

    @router.get("/api/models", include_in_schema=False)
    async def api_models(request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        return {
            "models": list_models(frontend.config.models_dir),
            "default": frontend.config.default_model,
        }

    @router.post("/api/quick/{action}", include_in_schema=False)
    async def quick(
        action: str,
        request: Request,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> Response:
        _authorize_http(frontend, request)
        spec = QUICK_ACTIONS.get(action)
        if spec is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "reason": "unknown_action",
                    "actions": sorted(QUICK_ACTIONS),
                },
            )
        if spec.requires_ptt and not frontend.config.ptt_mode:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "ptt_disabled"})
        try:
            clean = validate_payload(action, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        clients, ack = await frontend.request_command(action, clean)
        if not clients:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "no_client"})
        if ack is None:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "timeout"})
        if not ack.get("ok", True):
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "reason": "rejected",
                    "detail": str(ack.get("detail", "")),
                },
            )
        return {"ok": True, "action": action, "acked": clients}

    @router.get("/api/commands", include_in_schema=False)
    async def api_commands(request: Request, q: str = "") -> dict[str, Any]:
        _authorize_http(frontend, request)
        skills = await _skill_names(frontend)
        models = list_models(frontend.config.models_dir)
        return {"items": filter_commands(q, skills, models)}

    @router.get("/api/usage", include_in_schema=False)
    async def api_usage(request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        try:
            return await _usage_payload(frontend)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="会话尚未启动") from exc

    @router.post("/api/attachments", include_in_schema=False)
    async def api_attachments(
        request: Request, file: list[UploadFile] = File(...)
    ) -> dict[str, Any]:
        _authorize_http(frontend, request)
        cfg = frontend.config
        if not file:
            raise HTTPException(status_code=400, detail="没有文件")
        if len(file) > cfg.attachments_max_files:
            raise HTTPException(
                status_code=413,
                detail=f"附件最多 {cfg.attachments_max_files} 个",
            )
        if len(list_stored(frontend)) + len(file) > cfg.attachments_max_files:
            raise HTTPException(
                status_code=413,
                detail=f"附件最多 {cfg.attachments_max_files} 个",
            )
        items: list[dict[str, Any]] = []
        for upload in file:
            data = await upload.read()
            if not data:
                raise HTTPException(status_code=400, detail=f"空文件: {upload.filename}")
            if len(data) > cfg.attachments_max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"单文件最大 {cfg.attachments_max_bytes} 字节",
                )
            stored = store_upload(
                frontend,
                upload.filename or "file",
                upload.content_type or "",
                data,
            )
            items.append(stored.to_json())
        return {"items": items}

    @router.post("/api/message", include_in_schema=False)
    async def api_message(payload: MessageRequest, request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        text = payload.text
        ids = [item.strip() for item in payload.attachment_ids if item.strip()]
        if not text.strip() and not ids:
            raise HTTPException(status_code=400, detail="text 与 attachment_ids 不能都为空")
        message_id = await _deliver_message(
            frontend,
            text=text,
            attachment_ids=ids,
            message_id=payload.message_id,
        )
        return {"ok": True, "message_id": message_id}

    @router.get("/api/status", include_in_schema=False)
    async def api_status(request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        try:
            handle = frontend.handle
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="会话尚未启动") from exc
        return {
            "agent": _agent_status(frontend),
            "tools": list(handle.tool_names()),
            "usage": await _usage_payload(frontend),
        }

    @router.post("/api/session/clear", include_in_schema=False)
    async def api_clear(request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        try:
            await frontend.handle.reset_dialog()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="会话尚未启动") from exc
        return {"ok": True}

    @router.post("/api/session/compact", include_in_schema=False)
    async def api_compact(request: Request) -> dict[str, Any]:
        _authorize_http(frontend, request)
        try:
            ok = await frontend.handle.compact()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="会话尚未启动") from exc
        return {"ok": bool(ok)}

    @router.get("/api/cubism-core", include_in_schema=False)
    async def cubism_core(request: Request) -> Response:
        _authorize_http(frontend, request)
        path = frontend.cubism_core_path
        if path is None:
            raise HTTPException(status_code=404, detail="cubism core not configured")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="cubism core not found")
        return FileResponse(path, media_type="application/javascript")

    @router.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "conversation": frontend.conversation}

    # -- 语音 -----------------------------------------------------------

    @router.post("/tts", include_in_schema=False)
    async def tts(payload: TtsRequest, request: Request) -> Response:
        _authorize_http(frontend, request)
        text = payload.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="text 不能为空")
        import liorium.speech as speech

        try:
            audio, mime = await speech.synthesize(
                text, payload.lang, config=frontend.resolve_speech_config()
            )
        except speech.SpeechError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return Response(content=audio, media_type=mime or "application/octet-stream")

    @router.post("/asr", include_in_schema=False)
    async def asr(request: Request, file: UploadFile = File(...)) -> dict[str, str]:
        _authorize_http(frontend, request)
        audio = await file.read()
        if not audio:
            raise HTTPException(status_code=400, detail="音频不能为空")
        import liorium.speech as speech

        try:
            transcript = await speech.transcribe(
                audio,
                filename=file.filename or "audio.wav",
                mime=file.content_type or "audio/wav",
                config=frontend.resolve_speech_config(),
            )
        except speech.SpeechError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"status": "ok", "text": transcript.text}

    # -- WS：聊天 -------------------------------------------------------

    @router.websocket("/ws")
    async def ws_chat(ws: WebSocket) -> None:
        await _serve_chat(frontend, ws)

    # -- WS：VAD --------------------------------------------------------

    @router.websocket("/vad")
    async def ws_vad(ws: WebSocket) -> None:
        await _serve_vad(frontend, ws)

    return router


def _missing_page_html(frontend: "AvatarFrontend") -> str:
    web_dir = frontend.web_dir
    return (
        "<!doctype html>\n<html lang=\"zh-CN\"><meta charset=\"utf-8\">"
        "<title>Liorium Avatar</title>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:44rem;margin:3rem auto\">"
        "<h1>Live 页面尚未构建</h1>"
        f"<p>要提供页面，请先构建前端，再把产物放到 <code>{web_dir}</code>"
        f"（包含 <code>index.html</code> 与 <code>assets/</code>）：</p>"
        f"<pre>{BUILD_COMMAND}</pre>"
        "<p>或设置环境变量 <code>LIORIUM_AVATAR_WEB_DIST</code> 指向已有的构建目录。</p>"
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# WS：聊天协议
# ---------------------------------------------------------------------------


async def _serve_chat(frontend: "AvatarFrontend", ws: WebSocket) -> None:
    failure = _ws_failure(frontend, ws)
    if failure is not None:
        await _reject(ws, *failure)
        return

    await ws.accept()
    client = frontend.add_client(name=str(ws.client) if ws.client else "")
    # 队列与接收各用一个**长期复用**的 task：中途取消可能丢掉已投递的消息
    # （asyncio.Queue.get / anyio memory stream 的取消语义），所以只在收尾时取消。
    receive_task = asyncio.create_task(ws.receive())
    queue_task = asyncio.create_task(client.queue.get())
    try:
        try:
            await ws.send_text(protocol.encode(build_state_frame(frontend, ws)))
        except _WS_GONE:
            return
        hello_seen = False
        while True:
            done, _pending = await asyncio.wait(
                {receive_task, queue_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if queue_task in done:
                first = queue_task.result()
                queue_task = asyncio.create_task(client.queue.get())
                try:
                    if not await _drain_queue(ws, client, first):
                        return
                except _WS_GONE:
                    return
            if receive_task in done:
                try:
                    message = receive_task.result()
                except _WS_GONE:
                    return
                receive_task = asyncio.create_task(ws.receive())
                if message.get("type") == "websocket.disconnect":
                    return
                hello_seen, close_code = await _handle_incoming(
                    frontend, ws, message, hello_seen
                )
                if close_code is not None:
                    await ws.close(code=close_code)
                    return
    except _WS_GONE:
        return
    except Exception:  # noqa: BLE001 - 连接内的意外只影响这一个客户端
        _LOG.warning("WS 连接异常关闭：%s", frontend.conversation, exc_info=True)
        return
    finally:
        # 只取消、不 await：收尾里任何 await 都可能被取消，asyncio.gather 会用一个
        # 裸 CancelledError 替换掉 anyio 的取消信号（TestClient 会把它当成真取消）。
        receive_task.cancel()
        queue_task.cancel()
        frontend.forget_ws(ws)
        frontend.remove_client(client)


async def _drain_queue(ws: WebSocket, client: "ClientConn", first: Mapping[str, Any]) -> bool:
    """先发 ``first``（queue_task 已取走的那帧），再清空积压；``stop_code`` 后 close。"""
    await ws.send_text(protocol.encode(first))
    while True:
        try:
            frame = client.queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        await ws.send_text(protocol.encode(frame))
    if client.stop_code is not None:
        await ws.close(code=client.stop_code)
        return False
    return True


async def _handle_incoming(
    frontend: "AvatarFrontend",
    ws: WebSocket,
    message: Mapping[str, Any],
    hello_seen: bool,
) -> tuple[bool, int | None]:
    """处理一帧客户端消息；返回 ``(hello_seen, close_code)``。"""
    raw = message.get("text")
    if raw is None:
        _LOG.warning("WS 收到二进制帧（协议只收文本）：%s", frontend.conversation)
        return hello_seen, 1002
    if protocol.oversized(raw, frontend.config.max_message_bytes):
        _LOG.warning(
            "WS 消息超过 max_message_bytes=%d，关闭连接：%s",
            frontend.config.max_message_bytes,
            frontend.conversation,
        )
        return hello_seen, 1009
    try:
        frame = protocol.decode(raw)
    except protocol.ProtocolError as exc:
        if not hello_seen:
            _LOG.warning("WS 首帧不是合法 JSON，关闭连接: %s", exc)
            return hello_seen, 1002
        await _send_notice(ws, "无法解析的消息帧")
        return hello_seen, None

    if not hello_seen:
        reason = protocol.hello_error(frame)
        if reason is not None:
            _LOG.warning("WS 握手失败: %s", reason)
            return hello_seen, 1002
        return True, None

    return hello_seen, await _dispatch(frontend, ws, frame)


async def _dispatch(
    frontend: "AvatarFrontend",
    ws: WebSocket,
    frame: Mapping[str, Any],
) -> int | None:
    """协议 v1 的业务帧；返回非 None 表示关闭码。"""
    try:
        handle = frontend.handle
    except RuntimeError:
        await _send_notice(ws, "会话尚未启动")
        return None

    kind = frame.get("type")
    try:
        if kind == "user_message":
            text = protocol.message_text(frame)
            ids = _attachment_ids(frame)
            if not text.strip() and not ids:
                await _send_notice(ws, "空消息未发送")
                return None
            fallback = f"web-{uuid.uuid4().hex[:12]}"
            message_id = protocol.message_id(frame, fallback)
            try:
                await _deliver_message(
                    frontend,
                    text=text,
                    attachment_ids=ids,
                    message_id=message_id,
                )
            except HTTPException as exc:
                await _send_notice(ws, str(exc.detail))
                return None
            return None
        if kind == "interrupt":
            await handle.interrupt(reason="user")
            return None
        if kind == "reset_dialog":
            await handle.reset_dialog()
            return None
        if kind == "avatar.capabilities":
            capabilities = frame.get("capabilities")
            if not isinstance(capabilities, Mapping):
                capabilities = {}
            await handle.send_to_realm(
                "avatar", "avatar.report_capabilities", {"capabilities": dict(capabilities)}
            )
            return None
        if kind == "avatar.interaction":
            interaction = frame.get("interaction")
            if not isinstance(interaction, Mapping):
                interaction = {}
            await handle.send_to_realm(
                "avatar", "avatar.interaction", {"interaction": dict(interaction)}
            )
            return None
        if kind == "command":
            await _start_command(frontend, ws, frame)
            return None
        if kind == "avatar.command_result":
            await _handle_command_ack(frontend, frame)
            return None
    except Exception as exc:  # noqa: BLE001 - 单帧失败不拖垮连接
        _LOG.warning("处理 WS 帧 %r 失败: %s", kind, exc, exc_info=exc)
        await _send_notice(ws, f"处理失败: {type(exc).__name__}: {exc}")
        return None

    await _send_notice(ws, f"未知消息类型: {kind!r}")
    return None


# ---------------------------------------------------------------------------
# WS：VAD
# ---------------------------------------------------------------------------


async def _serve_vad(frontend: "AvatarFrontend", ws: WebSocket) -> None:
    failure = _ws_failure(frontend, ws)
    if failure is not None:
        await _reject(ws, *failure)
        return

    cfg = frontend.config
    await ws.accept()
    if not cfg.vad.enabled:
        await ws.close(code=1013)
        return

    lease: Any = None
    ready = False
    retry_after = 0.0
    last_error = ""

    def release_lease() -> None:
        nonlocal lease, ready
        if lease is not None:
            _release(lease)
            lease = None
        ready = False

    def mark_unavailable(exc: BaseException) -> None:
        nonlocal retry_after, last_error
        last_error = f"VAD 不可用: {exc}"
        retry_after = time.monotonic() + VAD_DEGRADED_BACKOFF_SECONDS
        _LOG.warning("%s（%s）", last_error, frontend.conversation)

    async def acquire_lease() -> None:
        nonlocal lease
        candidate: Any = None
        try:
            candidate = get_processor_manager().require(
                "VAD",
                requirer=f"avatar:{frontend.conversation}",
                config={"threshold": cfg.vad.threshold},
            )
            await candidate.acquire()
        except Exception as exc:  # noqa: BLE001 - 不可用时保持连接、回降级帧
            if candidate is not None:
                _release(candidate)
            mark_unavailable(exc)
            return
        lease = candidate

    async def ensure_ready() -> bool:
        nonlocal ready
        if lease is None or ready:
            return lease is not None
        try:
            await lease.wait_until_ready(timeout=VAD_READY_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - 子进程启动失败
            mark_unavailable(exc)
            release_lease()
            return False
        ready = True
        return True

    try:
        # 与 Faust 一样连接即持有 Processor 引用；不可用时只退避重试，不关闭连接。
        await acquire_lease()
        while True:
            try:
                message = await ws.receive()
            except WebSocketDisconnect:
                break
            if message.get("type") == "websocket.disconnect":
                break
            frame = message.get("bytes")
            if frame is None:
                _LOG.warning("VAD 只接受二进制帧：%s", frontend.conversation)
                await ws.close(code=1003)
                break
            if len(frame) != VAD_FRAME_BYTES:
                _LOG.warning(
                    "VAD 帧长度必须是 %d 字节（收到 %d）：%s",
                    VAD_FRAME_BYTES,
                    len(frame),
                    frontend.conversation,
                )
                await ws.close(code=1003)
                break

            if lease is None and time.monotonic() >= retry_after:
                await acquire_lease()
            if lease is not None and not ready:
                await ensure_ready()

            if lease is None or not ready:
                # Faust：连接不关，逐帧回 probability=0 + error，客户端据此显示不可用。
                await ws.send_text(
                    protocol.encode(
                        {
                            "probability": 0.0,
                            "is_speech": False,
                            "error": last_error or "VAD 正在恢复，请稍候",
                        }
                    )
                )
                continue

            try:
                result = await lease.invoke({"audio": bytes(frame)})
            except Exception as exc:  # noqa: BLE001 - 单帧失败只提示
                _LOG.warning("VAD invoke 失败: %s", exc, exc_info=exc)
                await _send_notice(ws, f"VAD 调用失败: {exc}")
                continue
            payload = result if isinstance(result, Mapping) else {}
            await ws.send_text(
                protocol.encode(
                    {
                        "probability": float(payload.get("probability") or 0.0),
                        "is_speech": bool(payload.get("is_speech")),
                    }
                )
            )
    except _WS_GONE:
        _LOG.debug("VAD 连接已断开", exc_info=True)
    finally:
        release_lease()


def _release(lease: Any) -> None:
    try:
        lease.release()
    except Exception:  # noqa: BLE001 - 断开路径尽力而为
        _LOG.debug("VAD lease 释放失败", exc_info=True)
