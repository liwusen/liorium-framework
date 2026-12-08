"""``AvatarFrontend``：一条会话的 Live2D live 页面（FastAPI 子应用 + WebSocket 协议 v1）。

职责边界（计划 §6.3）：

- 页面/静态资源/模型/TTS/ASR/VAD 全部由 :func:`liorium.avatar_interact.app.build_router`
  出来的子路由提供，本模块只管生命周期、token、广播与两条常驻泵；
- 事件流 → WS ``turn`` 帧；``avatar`` realm 的 emit → ``avatar.command`` /
  ``avatar.request_capabilities`` / ``avatar.state``；
- 多客户端同会话：每人一个 :class:`ClientConn`（队列上限 256，满了丢最旧）；
- 停机时先给所有客户端发 ``会话已停止`` 并 close(1001)，再摘掉 HTTP 挂载。
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from liorium.frontend import ConversationHandle, FrontendBase, FrontendSpec
from liorium.frontend.http import get_registry

from . import protocol
from .app import build_router
from .vad import register_vad_processor

__all__ = ["AvatarConfig", "AvatarFrontend", "ClientConn", "VadConfig"]

_LOG = logging.getLogger("liorium.avatar_interact.frontend")

QUEUE_MAXSIZE = 256
"""每个客户端的广播队列上限；满了丢最旧帧（页面靠下一帧自愈）。"""

CLIENT_CLOSE_TIMEOUT = 1.0
"""停机时等客户端自己 close(1001) 的上限；超时就交给卸载流程收尾。"""

DEFAULT_MODELS_DIR = "~/.liorium/models/live2d"


class VadConfig(BaseModel):
    """WS ``/vad`` 的开关与阈值。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    threshold: float = Field(default=0.5, ge=0.0, le=1.0)


class AvatarConfig(BaseModel):
    """一条 ``avatar`` frontend 条目的配置（``extra="forbid"``）。"""

    model_config = ConfigDict(extra="forbid")

    http_prefix: str = "/avatar/${conversation}"
    public_url: str = ""
    token: str = ""
    models_dir: str = DEFAULT_MODELS_DIR
    default_model: str = ""
    cubism_core_path: str = ""
    tts_provider: str = ""
    asr_provider: str = ""
    vad: VadConfig = Field(default_factory=VadConfig)
    max_message_bytes: int = Field(default=65536, ge=1)
    allowed_origins: list[str] = Field(default_factory=list)
    background: str = ""
    ptt_mode: bool = False
    tts_refer_wav: str = ""
    tts_prompt_text: str = ""
    tts_prompt_language: str = ""
    attachments_max_files: int = Field(default=10, ge=1)
    attachments_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1)
    attachments_ttl_seconds: float = Field(default=600.0, gt=0)


@dataclass(eq=False)
class ClientConn:
    """一个 WS 客户端的广播出口。

    ``eq=False`` 保证对象按身份哈希（``AvatarFrontend.clients`` 是 set）。
    """

    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=QUEUE_MAXSIZE))
    name: str = ""
    stop_code: int | None = None


class AvatarFrontend(FrontendBase):
    """一条会话的 live 页面前端实例。"""

    id = "avatar"
    Config = AvatarConfig

    #: 进程内已启动的实例（``conversation -> frontend``），供独立 CLI 打印页面 URL。
    _active: dict[str, "AvatarFrontend"] = {}

    def __init__(self, spec: FrontendSpec) -> None:
        super().__init__(spec)
        cfg = AvatarConfig.model_validate(spec.config)
        prefix = cfg.http_prefix.replace("${conversation}", spec.conversation)
        if not prefix.startswith("/"):
            raise ValueError(f"http_prefix 必须以 / 开头：{prefix!r}")
        cfg.http_prefix = prefix.rstrip("/") or "/"
        self.config = cfg
        self.conversation = spec.conversation
        self.token = cfg.token
        self.clients: set[ClientConn] = set()
        self._mount_owner = f"{spec.id}:{spec.conversation}"
        self._mounted = False
        self._web_dir = self._resolve_web_dir()
        self.speech_config: Any = None
        """``tts_provider`` / ``asr_provider`` 覆盖后的 ``SpeechConfig``（首次用时解析）。"""
        self.pending_acks: dict[str, asyncio.Future] = {}
        """``avatar.command`` 的 id → 等待页面回执的 future（3s 超时后丢弃）。"""
        self.ws_acks: dict[str, tuple[Any, str]] = {}
        """WS ``command`` 的关联：``avatar.command`` id → (请求连接, 请求 id)。

        WS 命令不能阻塞收帧循环（回执本身就是下一帧），所以这里只登记映射，
        由 ``avatar.command_result`` 到达时补发 ``command_result``。
        """

    def _index_url(self) -> str:
        """主索引在同一个 Gateway 上：没有 public_url 时用相对地址，换主机也能点开。"""
        if self.config.public_url.strip():
            return self.page_url()
        return f"{self.public_path()}/?token={quote(self.token, safe='')}"

    def describe(self) -> dict[str, object]:
        """前端目录详情：页面地址与连接数（不返回 token）。"""
        return {
            "http_prefix": self.prefix,
            "page_path": self.public_path(),
            "clients": len(self.clients),
            "vad": self.config.vad.enabled,
            "ptt_mode": self.config.ptt_mode,
            "default_model": self.config.default_model,
            "tts_provider": self.config.tts_provider,
            "asr_provider": self.config.asr_provider,
        }

    # -- 派生路径 -------------------------------------------------------

    @staticmethod
    def _resolve_web_dir() -> Path:
        """``LIORIUM_AVATAR_WEB_DIST`` 优先，否则包内 ``web/``（构建产物由 CI 拷入）。"""
        override = os.environ.get("LIORIUM_AVATAR_WEB_DIST", "").strip()
        if override:
            return Path(override).expanduser()
        return Path(__file__).with_name("web")

    @property
    def web_dir(self) -> Path:
        return self._web_dir

    @property
    def models_dir(self) -> Path:
        return Path(self.config.models_dir).expanduser()

    @property
    def cubism_core_path(self) -> Path | None:
        raw = self.config.cubism_core_path.strip()
        return Path(raw).expanduser() if raw else None

    @property
    def prefix(self) -> str:
        return self.config.http_prefix

    # -- 页面 URL -------------------------------------------------------

    def cubism_core_url(self, root_path: str = "") -> str:
        """配置了本地 Core 时的页面内绝对路径（未配置给空串，前端回落 CDN）。"""
        if self.cubism_core_path is None:
            return ""
        base = str(root_path or "").rstrip("/")
        return f"{base}/api/cubism-core"

    def public_path(self) -> str:
        """挂载前缀 → 对外可见路径（含宿主分发器前缀，例如 `/f/avatar/alice`）。"""
        return get_registry().url_path(self.prefix)

    def resolve_speech_config(self) -> Any:
        """加载 ``liorium.speech`` 配置，并用 ``tts_provider`` / ``asr_provider`` 覆盖。

        覆盖只改「选哪个 provider」，端点/密钥仍来自同一份 ``speech.json``；
        配置在首次使用时解析并缓存（改配置需要重启前端）。
        """
        if self.speech_config is not None:
            return self.speech_config
        import liorium.speech as speech

        config = speech.load_config()
        updates: dict[str, Any] = {}
        for kind, provider in (
            ("tts", self.config.tts_provider),
            ("asr", self.config.asr_provider),
        ):
            name = str(provider or "").strip().lower()
            if not name:
                continue
            section = getattr(config, kind)
            updates[kind] = section.model_copy(update={"provider": name})
        if updates:
            config = config.model_copy(update=updates)
        voice: dict[str, Any] = {}
        for field_name, value in (
            ("refer_wav", self.config.tts_refer_wav),
            ("prompt_text", self.config.tts_prompt_text),
            ("prompt_language", self.config.tts_prompt_language),
        ):
            text = str(value or "").strip()
            if text:
                voice[field_name] = text
        if voice:
            gpt_sovits = config.tts.gpt_sovits.model_copy(update=voice)
            config = config.model_copy(
                update={"tts": config.tts.model_copy(update={"gpt_sovits": gpt_sovits})}
            )
        self.speech_config = config
        return config

    def page_url(self, *, origin: str | None = None) -> str:
        """页面 URL：``public_url`` 优先，否则按 ``LIORIUM_GATEWAY_PORT`` 拼主机端口。

        ``origin`` 只给 ``scheme://host:port``（独立 CLI 传 ``http://127.0.0.1:8090``）；
        分发器前缀（`/f`）由 registry 的 ``public_root`` 补齐，不在这里重复。
        没有主机信息时返回相对地址（不带端口，调用方应写清这一点）。
        """
        token = quote(self.token, safe="")
        public = self.config.public_url.strip()
        if public:
            if "token=" in public:
                return public
            separator = "&" if "?" in public else "?"
            return f"{public}{separator}token={token}"

        path = self.public_path()
        if origin:
            base = origin.rstrip("/") + path
        else:
            port = os.environ.get("LIORIUM_GATEWAY_PORT", "").strip()
            if port:
                base = f"http://127.0.0.1:{port}{path}"
            else:
                base = path
        return f"{base}/?token={token}"

    # -- 生命周期 -------------------------------------------------------

    async def on_start(self, handle: ConversationHandle) -> None:
        cfg = self.config
        self.token = cfg.token or secrets.token_urlsafe(24)
        if cfg.vad.enabled:
            try:
                register_vad_processor()
            except Exception as exc:  # noqa: BLE001 - 名字冲突不该阻断页面
                _LOG.warning("VAD Processor 注册失败（继续运行）: %s", exc)

        await get_registry().mount_router(
            cfg.http_prefix,
            build_router(self),
            owner=self._mount_owner,
        )
        self._mounted = True
        type(self)._active[self.conversation] = self
        self.add_index_link(
            "Avatar",
            self._index_url(),
            description="Live2D 语音 / 文字对话页面",
            order=10,
        )

        self.spawn(
            self._pump_events(handle),
            name=f"avatar:{self.conversation}:events",
        )
        self.spawn(
            self._pump_realm(handle),
            name=f"avatar:{self.conversation}:realm",
        )
        self.spawn(
            self._cleanup_attachments(),
            name=f"avatar:{self.conversation}:attachments",
        )
        self._log_page_url()

    async def on_stop(self) -> None:
        await self.stop_clients()
        self.clients.clear()
        for future in list(self.pending_acks.values()):
            if not future.done():
                future.cancel()
        self.pending_acks.clear()
        self.ws_acks.clear()
        self._clear_attachments()
        type(self)._active.pop(self.conversation, None)
        if not self._mounted:
            return
        self._mounted = False
        try:
            await get_registry().unmount_owner(self._mount_owner)
        except Exception:  # noqa: BLE001 - 停机阶段尽力而为
            _LOG.warning("卸载 avatar HTTP 挂载失败: %s", self._mount_owner, exc_info=True)

    def _log_page_url(self) -> None:
        url = self.page_url()
        if url.startswith("/"):
            _LOG.info(
                "avatar 页面（会话 %s）：相对地址 %s"
                "（未设置 LIORIUM_GATEWAY_PORT，无法拼出主机端口）",
                self.conversation,
                url,
            )
        else:
            _LOG.info("avatar 页面（会话 %s）：%s", self.conversation, url)

    # -- 客户端管理 -----------------------------------------------------

    @classmethod
    def active(cls, conversation: str) -> "AvatarFrontend | None":
        """进程内已启动的实例（独立 CLI 用它拿 token 与实时前缀）。"""
        return cls._active.get(conversation)

    def add_client(self, *, name: str = "") -> ClientConn:
        client = ClientConn(name=name)
        self.clients.add(client)
        return client

    def remove_client(self, client: ClientConn) -> None:
        self.clients.discard(client)

    def forget_ws(self, ws: Any) -> None:
        """连接断开时丢掉它发起的 WS 命令映射（避免 WebSocket 对象泄漏）。"""
        if not self.ws_acks:
            return
        stale = [key for key, value in self.ws_acks.items() if value[0] is ws]
        for key in stale:
            self.ws_acks.pop(key, None)

    def broadcast(self, frame: Mapping[str, Any]) -> None:
        """给所有客户端入队一帧；单客户端队列满时丢最旧（含 warning）。"""
        for client in list(self.clients):
            self._enqueue(client, frame)

    def _enqueue(self, client: ClientConn, frame: Mapping[str, Any]) -> None:
        try:
            client.queue.put_nowait(dict(frame))
        except asyncio.QueueFull:
            try:
                dropped = client.queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover - 单线程下不可达
                dropped = {}
            _LOG.warning(
                "WS 客户端队列已满（%d），丢弃最旧帧 %r：%s",
                QUEUE_MAXSIZE,
                dropped.get("type") if isinstance(dropped, Mapping) else None,
                self.conversation,
            )
            client.queue.put_nowait(dict(frame))

    def broadcast_command(self, command: str, payload: Mapping[str, Any] | None = None) -> str:
        """广播一条 ``avatar.command``（不等回执）；返回 ack id。"""
        ack_id = secrets.token_hex(8)
        self.broadcast(
            {
                "type": "avatar.command",
                "id": ack_id,
                "command": command,
                "payload": dict(payload or {}),
            }
        )
        return ack_id

    async def request_command(
        self,
        command: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float = 3.0,
    ) -> tuple[int, dict[str, Any] | None]:
        """广播一条 ``avatar.command`` 并等首个页面回执。

        返回 ``(客户端数, 回执 | None)``：没有客户端直接返回 ``(0, None)``；
        有客户端但超时返回 ``(n, None)``。页面回执带同一个 ``id``，重复/迟到的
        只记 debug。
        """
        clients = len(self.clients)
        if not clients:
            return 0, None
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        # 先注册 future 再广播，避免页面几乎立刻回执时找不到等待者。
        ack_id = secrets.token_hex(8)
        self.pending_acks[ack_id] = future
        self.broadcast(
            {
                "type": "avatar.command",
                "id": ack_id,
                "command": command,
                "payload": dict(payload or {}),
            }
        )
        try:
            result = await asyncio.wait_for(future, timeout)
            return clients, dict(result or {})
        except asyncio.TimeoutError:
            _LOG.warning(
                "avatar.command 等回执超时（%.1fs）：%s command=%s",
                timeout,
                self.conversation,
                command,
            )
            return clients, None
        finally:
            self.pending_acks.pop(ack_id, None)

    def resolve_ack(self, ack_id: str, ok: bool, detail: str = "") -> bool:
        """页面回执落点；返回 ``True`` 表示命中了等待中的请求。"""
        future = self.pending_acks.get(str(ack_id or ""))
        if future is None or future.done():
            _LOG.debug("忽略迟到/重复的命令回执：%s id=%s", self.conversation, ack_id)
            return False
        future.set_result({"ok": bool(ok), "detail": str(detail or "")})
        return True

    async def _cleanup_attachments(self) -> None:
        from .attachments import cleanup

        while True:
            await asyncio.sleep(60.0)
            try:
                cleanup(self, ttl_seconds=self.config.attachments_ttl_seconds)
            except Exception:  # noqa: BLE001 - 清理失败不该拖垮会话
                _LOG.debug("附件清理失败：%s", self.conversation, exc_info=True)

    def _clear_attachments(self) -> None:
        import shutil

        from .attachments import attachment_dir, list_stored

        for item in list_stored(self):
            try:
                item.path.unlink()
            except OSError:
                pass
        try:
            shutil.rmtree(attachment_dir(self), ignore_errors=True)
        except OSError:  # pragma: no cover - 停机路径尽力而为
            pass

    async def stop_clients(self, *, text: str = "会话已停止", code: int = 1001) -> None:
        """通知所有客户端并让连接协程自己 close；最多等 ``CLIENT_CLOSE_TIMEOUT``。"""
        if not self.clients:
            return
        frame = protocol.notice(text)
        for client in list(self.clients):
            self._enqueue(client, frame)
            client.stop_code = code
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CLIENT_CLOSE_TIMEOUT
        while self.clients and loop.time() < deadline:
            await asyncio.sleep(0.02)

    # -- 常驻泵 ---------------------------------------------------------

    async def _pump_events(self, handle: ConversationHandle) -> None:
        """Agent 事件流 → ``turn`` 帧（14 类原样透传）。"""
        async for event in handle.events():
            self.broadcast(protocol.turn_frame(event.to_dict()))

    async def _pump_realm(self, handle: ConversationHandle) -> None:
        """``avatar`` realm 的 emit → ``avatar.command`` / capabilities / state。"""
        async for outbound in handle.outbound(
            sources=("realm",),
            kinds=("realm",),
            realms=("avatar",),
        ):
            self.broadcast(protocol.realm_frame(outbound.name or "", outbound.data))
