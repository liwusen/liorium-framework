"""GPT-SoVITS 外部服务管理。

进程管理选择**同步** ``subprocess.Popen``：服务生命周期跨越 CLI 多次调用，Popen 句柄可以
由本对象长期持有；异步入口用 ``asyncio.to_thread`` 把 Popen / 等端口 / terminate 挪到线程，
既不阻塞事件循环，也不需要裸 ``asyncio.create_task``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..errors import (
    SpeechConfigError,
    SpeechNetworkError,
    SpeechUnavailableError,
)
from ..providers.base import check_response, http_post, require_text, response_mime
from .discovery import (
    Installation,
    default_home,
    default_hub,
    find_best,
    find_for_root,
    v5_weight_paths,
)

log = logging.getLogger("liorium.speech.gpt_sovits.service")

#: 等待端口就绪的默认超时（秒）
START_TIMEOUT = 120.0
#: 等端口轮询间隔（秒）
PORT_POLL_INTERVAL = 0.2
#: 终止进程的宽限期（秒）
STOP_TIMEOUT = 10.0
#: HTTP 请求超时（秒）
HTTP_TIMEOUT = 120.0
#: 是否打印子进程输出（默认写日志文件）
LOG_FILE_NAME = "gpt-sovits.log"
#: 记录「本工具拉起的服务」的目录（<home>/run/gpt-sovits-<port>.json）
RUN_DIRNAME = "run"


def _is_windows() -> bool:
    return os.name == "nt"


def _state_path(port: int) -> Path:
    return default_home() / RUN_DIRNAME / f"gpt-sovits-{int(port)}.json"


def _read_owner_state(port: int) -> dict[str, Any] | None:
    """读「谁拉起的这个端口」；文件缺失/损坏返回 None。"""
    path = _state_path(port)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _write_owner_state(port: int, *, pid: int, root: str) -> None:
    path = _state_path(port)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"port": int(port), "pid": int(pid), "root": str(root), "at": time.time()},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError as exc:  # 记录失败只影响跨进程 stop，不影响服务本身
        log.warning("写入 GPT-SoVITS 归属记录失败: %s", exc)


def _clear_owner_state(port: int) -> None:
    try:
        _state_path(port).unlink()
    except OSError:
        pass


def _terminate_pid(pid: int) -> bool:
    """按 PID 优雅终止（用于跨进程 stop）；成功返回 True。"""
    try:
        import psutil
    except ModuleNotFoundError:
        return False
    try:
        process = psutil.Process(int(pid))
        process.terminate()
        try:
            process.wait(timeout=STOP_TIMEOUT)
        except psutil.TimeoutExpired:
            process.kill()
        return True
    except Exception as exc:  # noqa: BLE001 - 进程可能已退出/无权限
        log.warning("终止 GPT-SoVITS PID %s 失败: %s", pid, exc)
        return False


def _is_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    """TCP 端口是否已监听（不依赖 psutil，测试可 monkeypatch）。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _listening_pid(port: int) -> int | None:
    """尽力找到监听端口的 PID（复用外部服务时用于状态展示）。"""
    try:
        import psutil
    except ModuleNotFoundError:
        return None
    try:
        for connection in psutil.net_connections(kind="tcp"):
            if connection.status == psutil.CONN_LISTEN and connection.laddr.port == int(port):
                return int(connection.pid) if connection.pid else None
    except (OSError, psutil.Error):
        return None
    return None


def _get(cfg: Any, name: str, default: Any = None) -> Any:
    if isinstance(cfg, dict):
        return cfg.get(name, default)
    return getattr(cfg, name, default)


class GptSovitsService:
    """管理一个 GPT-SoVITS ``api.py`` 子进程，并代理合成/参考音 HTTP 调用。"""

    def __init__(self, cfg: Any, *, speech: Any = None) -> None:
        self.cfg = cfg
        self.speech = speech
        self.port = int(_get(cfg, "port", 5000) or 5000)
        self.device = str(_get(cfg, "device", "cuda") or "cuda")
        self._proc: subprocess.Popen[bytes] | None = None
        self._owns_process = False
        self._log_handle: Any = None
        self._detail = "未启动"
        self._lock = threading.RLock()

    # ── 安装发现 ────────────────────────────────────────────────

    @property
    def root(self) -> Path:
        """配置里的 ``root``（默认 tts-hub 容器，可能是安装根也可能是容器）。"""
        raw = str(_get(self.cfg, "root", "") or "").strip()
        return Path(raw).expanduser() if raw else default_hub()

    def resolve_installation(self) -> Installation | None:
        """把配置 root 解析成一套安装：先当安装根，再当 tts-hub 容器。"""
        root = self.root
        install = find_for_root(root)
        if install is not None:
            return install
        if root.is_dir():
            install = find_best(root)
            if install is not None:
                return install
        return find_best(default_hub())

    # ── 状态 ────────────────────────────────────────────────────

    def _owned_pid(self) -> int | None:
        """本工具拉起的服务 PID（跨进程：先看内存句柄，再看归属记录）。

        只认「归属记录里的 PID 确实在监听这个端口，且 root 对得上」，避免误杀别人
        （例如用户自己开的 webui 或另一套安装）。
        """
        proc = self._proc
        if proc is not None and proc.poll() is None:
            if _is_port_open(self.port):
                return int(proc.pid)
            return None
        state = _read_owner_state(self.port)
        if not state:
            return None
        try:
            pid = int(state.get("pid") or 0)
        except (TypeError, ValueError):
            return None
        if pid <= 0 or not _is_port_open(self.port):
            return None
        listening = _listening_pid(self.port)
        if listening is not None and listening != pid:
            return None
        if str(state.get("root") or "") != str(self.root):
            return None
        return pid

    def status_sync(self) -> dict[str, Any]:
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            running = _is_port_open(self.port)
            install = self.resolve_installation()
            owned_pid = self._owned_pid()
            if owned_pid is not None:
                pid = owned_pid
            elif self._proc is not None:
                pid = self._proc.pid if alive else None
            else:
                pid = _listening_pid(self.port) if running else None
            if running and owned_pid is None:
                detail = "端口已监听，复用现有 GPT-SoVITS 服务"
            elif running:
                detail = self._detail
            elif self._proc is not None and alive:
                detail = "进程已启动，端口尚未就绪"
            else:
                detail = self._detail
            return {
                "running": running,
                "port": self.port,
                "pid": pid,
                "owns_process": owned_pid is not None,
                "install": install.as_dict() if install is not None else None,
                "detail": detail,
            }

    async def status(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.status_sync)

    # ── 启停 ────────────────────────────────────────────────────

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def _open_log(self) -> Any:
        """子进程输出写日志文件；打不开时退回 DEVNULL。"""
        try:
            directory = default_home() / "logs"
            directory.mkdir(parents=True, exist_ok=True)
            self._log_handle = (directory / LOG_FILE_NAME).open("ab", buffering=0)
            return self._log_handle
        except OSError:
            return subprocess.DEVNULL

    def _close_log(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is None or handle is subprocess.DEVNULL:
            return
        try:
            handle.close()
        except OSError:
            pass

    def _terminate_process(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    log.warning("GPT-SoVITS 进程 %s 无法终止", proc.pid)

    def _wait_ready(self, timeout: float) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if _is_port_open(self.port):
                return
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                raise SpeechUnavailableError(
                    f"GPT-SoVITS 进程提前退出（exit={proc.returncode}），详见 "
                    f"{default_home() / 'logs' / LOG_FILE_NAME}"
                )
            if time.monotonic() >= deadline:
                raise SpeechUnavailableError(
                    f"等待 GPT-SoVITS 端口 {self.port} 超时（{timeout:.0f}s）"
                )
            time.sleep(PORT_POLL_INTERVAL)

    def _start_sync(self, timeout: float) -> dict[str, Any]:
        with self._lock:
            if _is_port_open(self.port):
                if self._owned_pid() is not None:
                    self._detail = "端口已监听（本工具此前拉起的服务）"
                else:
                    self._detail = "端口已监听，复用现有 GPT-SoVITS 服务"
                log.info("端口 %s 已监听，复用现有服务", self.port)
                return self.status_sync()

            if self._proc is not None and self._proc.poll() is None:
                self._wait_ready(timeout)
                self._detail = f"服务已就绪，端口 {self.port}"
                return self.status_sync()

            install = self.resolve_installation()
            if install is None:
                raise SpeechUnavailableError(
                    f"未找到 GPT-SoVITS 安装：{self.root}（请先执行 liorium-speech gpt-sovits install）"
                )
            if not _is_windows():
                raise SpeechUnavailableError("GPT-SoVITS 服务只支持 Windows（runtime 内含 python.exe）")

            runtime_python = install.root / "runtime" / "python.exe"
            if not runtime_python.is_file():
                raise SpeechUnavailableError(
                    f"安装缺少 runtime\\python.exe: {runtime_python}（安装不完整，请重新安装）"
                )
            args = [
                str(runtime_python),
                "api.py",
                "-p",
                str(self.port),
                "-d",
                self.device,
                "--bind_addr",
                "127.0.0.1",
            ]
            # V5 安装必须显式给权重：api.py 不给 `-s/-g` 会回落到包内默认权重，
            # 服务能起来但音色/底模都不对。旧版安装保持包内默认（与 faust 的 legacy 一致）。
            if install.is_v5:
                sovits, gpt = v5_weight_paths(install, _get(self.cfg, "model", ""))
                args.extend(["-s", str(sovits), "-g", str(gpt)])
            self._detail = "正在启动 GPT-SoVITS..."
            log.info("启动 GPT-SoVITS: %s (cwd=%s)", " ".join(args), install.root)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._proc = subprocess.Popen(
                    args,
                    cwd=str(install.root),
                    stdout=self._open_log(),
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
            except OSError as exc:
                raise SpeechUnavailableError(f"启动 GPT-SoVITS 失败: {exc}") from exc
            self._owns_process = True

            try:
                self._wait_ready(timeout)
            except BaseException:
                self._terminate_process()
                _clear_owner_state(self.port)
                self._close_log()
                self._proc = None
                self._owns_process = False
                self._detail = "启动失败"
                raise
            # 归属记录让下一次 CLI 调用（新进程）也能 status/stop 到自己拉起的服务。
            _write_owner_state(self.port, pid=int(self._proc.pid), root=str(install.root))
            self._detail = f"服务已就绪，端口 {self.port}"
            return self.status_sync()

    async def start(self, *, timeout: float = START_TIMEOUT) -> dict[str, Any]:
        """启动或复用服务；返回状态快照。"""
        return await asyncio.to_thread(self._start_sync, timeout)

    def _stop_sync(self) -> dict[str, Any]:
        with self._lock:
            pid = self._owned_pid()
            if pid is None:
                self._detail = "未持有进程，无需停止"
                return self.status_sync()
            if self._proc is not None and self._proc.poll() is None:
                self._terminate_process()
            else:
                _terminate_pid(pid)
            _clear_owner_state(self.port)
            self._close_log()
            self._proc = None
            self._owns_process = False
            self._detail = "已停止"
            return self.status_sync()

    async def stop(self) -> dict[str, Any]:
        """只终止自己拉起的进程；复用的外部服务不会被杀掉。"""
        return await asyncio.to_thread(self._stop_sync)

    # ── HTTP 代理 ───────────────────────────────────────────────

    def _reference_values(
        self,
        refer_wav: str | Path | None,
        prompt_text: str | None,
        prompt_language: str | None,
    ) -> tuple[Path, str, str]:
        selected = (
            refer_wav if refer_wav is not None else _get(self.cfg, "refer_wav", "")
        )
        raw_path = str(selected or "")
        if not raw_path.strip():
            raise SpeechConfigError("未配置 GPT-SoVITS 参考音频 refer_wav")
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.is_file():
            raise SpeechConfigError(f"GPT-SoVITS 参考音频不存在: {path}")

        raw_prompt = prompt_text if prompt_text is not None else _get(self.cfg, "prompt_text", "")
        prompt = str(raw_prompt or "").strip()
        if not prompt:
            raise SpeechConfigError("未配置 GPT-SoVITS 参考音频文本 prompt_text")
        selected_language = (
            prompt_language
            if prompt_language is not None
            else _get(self.cfg, "prompt_language", "zh")
        )
        language = str(selected_language).strip() or "zh"
        return path, prompt, language

    async def ensure_reference(
        self,
        refer_wav: str | Path | None = None,
        prompt_text: str | None = None,
        prompt_language: str | None = None,
    ) -> None:
        """调用 ``/change_refer`` 设置参考音（每次合成都可安全重复调用）。"""
        path, prompt, language = self._reference_values(refer_wav, prompt_text, prompt_language)
        response = await http_post(
            f"http://127.0.0.1:{self.port}/change_refer",
            label="GPT-SoVITS 设置参考音",
            json={
                "refer_wav_path": str(path),
                "prompt_text": prompt,
                "prompt_language": language,
            },
            timeout=30.0,
        )
        check_response(response, label="GPT-SoVITS 设置参考音")

    async def synthesize(self, text: str, lang: str | None = None) -> tuple[bytes, str]:
        """``POST /`` → ``(音频字节, MIME)``。"""
        payload = {
            "text": require_text(text),
            "text_language": str(lang or "zh"),
        }
        try:
            response = await http_post(
                self.endpoint,
                label="GPT-SoVITS 合成",
                json=payload,
                timeout=HTTP_TIMEOUT,
            )
        except SpeechNetworkError:
            raise
        check_response(response, label="GPT-SoVITS 合成")
        return response.content, response_mime(response, "audio/wav")


__all__ = [
    "GptSovitsService",
    "HTTP_TIMEOUT",
    "PORT_POLL_INTERVAL",
    "START_TIMEOUT",
    "STOP_TIMEOUT",
]
