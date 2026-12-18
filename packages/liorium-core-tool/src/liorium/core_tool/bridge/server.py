"""回环桥 HTTP 服务器 + 子进程启动器注入。

- 只绑 ``127.0.0.1``，端口随机；
- 每次 ``BridgeServer`` 一个 bearer token，只经环境变量交给子进程；
- 请求 / 响应上限 16 MiB，单次 RPC 默认 3600s；
- 服务器线程把调用投回宿主事件循环，服务实现不需要跨线程锁。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hmac
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .errors import BridgeError
from .service import BridgeService

MAX_BODY = 16 * 1024 * 1024
#: 视频 process 可能持续数十分钟；与 execute 的 3600s 上限对齐。
RPC_TIMEOUT = float(os.environ.get("LIORIUM_BRIDGE_TIMEOUT", "3600"))
VERSION = 1


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")


def _make_handler(
    service: BridgeService,
    token: str,
    loop: asyncio.AbstractEventLoop,
    session_id: str,
):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "LioriumBridge/1"

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def handle(self) -> None:
            try:
                super().handle()
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                # 客户端超时/取消后写响应可能失败；不要污染 stderr。
                self.close_connection = True

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            try:
                return hmac.compare_digest(header.encode("utf-8"), expected.encode("utf-8"))
            except Exception:
                return False

        def _reply(self, status: int, payload: Any) -> None:
            body = _json_bytes(payload)
            if len(body) > MAX_BODY:
                status = 413
                body = _json_bytes(
                    {
                        "ok": False,
                        "error": {"code": "payload_too_large", "message": "响应超过 16 MiB"},
                    }
                )
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                # 客户端先超时/断开会走到这里；请求线程不应再抛栈。
                pass
            self.close_connection = True

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if urlsplit(self.path).path != "/health":
                self._reply(404, {"ok": False, "error": {"code": "not_found"}})
                return
            if not self._authorized():
                self._reply(401, {"ok": False, "error": {"code": "unauthorized"}})
                return
            self._reply(
                200,
                {"ok": True, "result": {"version": VERSION, "session": session_id}},
            )

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if urlsplit(self.path).path != "/rpc":
                self._reply(404, {"ok": False, "error": {"code": "not_found"}})
                return
            if not self._authorized():
                self._reply(401, {"ok": False, "error": {"code": "unauthorized"}})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0:
                self._reply(400, {"ok": False, "error": {"code": "bad_request"}})
                return
            if length > MAX_BODY:
                self._reply(
                    413,
                    {
                        "ok": False,
                        "error": {"code": "payload_too_large", "message": "请求超过 16 MiB"},
                    },
                )
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._reply(400, {"ok": False, "error": {"code": "bad_request"}})
                return
            if not isinstance(payload, Mapping):
                self._reply(400, {"ok": False, "error": {"code": "bad_request"}})
                return
            method = payload.get("method")
            params = payload.get("params") or {}
            if not isinstance(method, str) or not isinstance(params, Mapping):
                self._reply(400, {"ok": False, "error": {"code": "bad_request"}})
                return
            future = None
            try:
                future = asyncio.run_coroutine_threadsafe(
                    service.dispatch(method, dict(params)), loop
                )
                result = future.result(timeout=RPC_TIMEOUT)
            except concurrent.futures.TimeoutError:
                if future is not None:
                    future.cancel()
                self._reply(
                    504,
                    {"ok": False, "error": {"code": "rpc_timeout", "message": "RPC 超时"}},
                )
                return
            except BridgeError as exc:
                self._reply(
                    200,
                    {"ok": False, "error": {"code": exc.code, "message": exc.message}},
                )
                return
            except Exception as exc:  # noqa: BLE001 - 服务器线程不能抛栈
                self._reply(
                    200,
                    {
                        "ok": False,
                        "error": {
                            "code": "internal_error",
                            "message": f"{type(exc).__name__}: {exc}",
                        },
                    },
                )
                return
            self._reply(200, {"ok": True, "result": result})

    return Handler


class BridgeServer:
    """一个 ``ToolRuntime`` 一个桥；首次执行时懒启动。"""

    def __init__(self, runtime: Any, harness: Any = None) -> None:
        self._runtime = runtime
        self._harness = harness
        self._http: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._token = ""
        self._session_id = ""
        self._launcher_dir: Path | None = None
        self._staging_dir: Path | None = None
        self._client_dir = Path(__file__).with_name("client")
        self._closed = False
        self.url = ""

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("BridgeServer 已关闭")
        if self._http is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._token = secrets.token_urlsafe(32)
        self._session_id = uuid.uuid4().hex
        self._staging_dir = Path(tempfile.mkdtemp(prefix="liorium-bridge-media-"))
        service = BridgeService(
            self._runtime, self._harness, staging_dir=self._staging_dir
        )
        handler = _make_handler(service, self._token, self._loop, self._session_id)
        http = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        http.daemon_threads = True
        http.block_on_close = False
        self._http = http
        self.url = f"http://127.0.0.1:{http.server_address[1]}/rpc"
        self._thread = threading.Thread(
            target=http.serve_forever, name="liorium-bridge", daemon=True
        )
        self._thread.start()
        self._launcher_dir = Path(tempfile.mkdtemp(prefix="liorium-bridge-"))
        try:
            self._write_launchers()
        except Exception:
            await self.aclose()
            raise

    @property
    def token(self) -> str:
        return self._token

    @property
    def session_id(self) -> str:
        return self._session_id

    def env_overlay(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        if self._http is None:
            raise RuntimeError("BridgeServer 尚未 start()")
        env = dict(base or os.environ)
        old_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{self._client_dir}{os.pathsep}{old_pythonpath}"
            if old_pythonpath
            else str(self._client_dir)
        )
        old_path = env.get("PATH", "")
        launcher = str(self._launcher_dir) if self._launcher_dir else ""
        env["PATH"] = f"{launcher}{os.pathsep}{old_path}" if old_path else launcher
        env["LIORIUM_BRIDGE_URL"] = self.url
        env["LIORIUM_BRIDGE_TOKEN"] = self._token
        env["LIORIUM_BRIDGE_SESSION"] = self._session_id
        env["LIORIUM_BRIDGE_VERSION"] = str(VERSION)
        env["LIORIUM_BRIDGE_TIMEOUT"] = str(RPC_TIMEOUT)
        if self._staging_dir is not None:
            env["LIORIUM_BRIDGE_STAGING"] = str(self._staging_dir)
        return env

    def _write_launchers(self) -> None:
        if self._launcher_dir is None:
            return
        script = self._client_dir / "liorium_bridge.py"
        python = sys.executable
        posix = self._launcher_dir / "liorium-bridge"
        posix.write_text(
            "#!/bin/sh\n"
            f'exec "{python}" "{script}" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        try:
            posix.chmod(0o755)
        except OSError:
            pass
        cmd = self._launcher_dir / "liorium-bridge.cmd"
        cmd.write_text(
            "@echo off\r\n"
            f'"{python}" "{script}" %*\r\n',
            encoding="utf-8",
            newline="",
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        http, self._http = self._http, None
        thread, self._thread = self._thread, None
        if http is not None:
            # 不能在事件循环线程里同步 shutdown：正在处理的请求可能正等这个循环，
            # shutdown 等 handler 线程 ⇒ 死锁。放到线程里，让循环继续服务到它完成。
            await asyncio.to_thread(http.shutdown)
            http.server_close()
        if thread is not None and thread is not threading.current_thread():
            await asyncio.to_thread(thread.join, 5)
        launcher, self._launcher_dir = self._launcher_dir, None
        if launcher is not None:
            shutil.rmtree(launcher, ignore_errors=True)
        staging, self._staging_dir = self._staging_dir, None
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


__all__ = ["BridgeServer", "MAX_BODY", "RPC_TIMEOUT", "VERSION"]
