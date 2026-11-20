"""cloudflared 的定位 / 下载 / Quick Tunnel 监管。

只做三件事：

1. 找到可执行的 ``cloudflared``（配置 → 环境变量 → PATH → 缓存 → 可选下载）；
2. 启动 ``cloudflared tunnel --url http://127.0.0.1:<port>`` 并从 stderr 解析
   ``https://*.trycloudflare.com``；
3. 明确失败边界：下载失败、超时、进程退出都返回可读错误，不静默假装有公网地址。
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

__all__ = [
    "CLOUDFLARED_VERSION",
    "CloudflaredError",
    "CloudflaredTunnel",
    "asset_for_platform",
    "download_url",
    "resolve_cloudflared",
    "start_tunnel",
]

CLOUDFLARED_VERSION = "2026.11.1"
"""固定的 cloudflared 版本：Quick Tunnel 协议随版本变化，升级要显式改这里。"""

_RELEASE_BASE = "https://github.com/cloudflare/cloudflared/releases/download"
_TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024


class CloudflaredError(RuntimeError):
    """cloudflared 不可用（找不到 / 下载失败 / 启动失败）。"""


def _machine() -> str:
    return platform.machine().lower()


def asset_for_platform(
    system: str | None = None, machine: str | None = None
) -> tuple[str, bool]:
    """返回 ``(release 资产名, 是否需要解压 tar.gz)``；不支持的平台直接报错。"""
    system = (system or sys.platform).lower()
    machine = (machine or _machine()).lower()

    if system.startswith("win"):
        if machine in {"amd64", "x86_64"}:
            return "cloudflared-windows-amd64.exe", False
        if machine in {"x86", "i386", "i686"}:
            return "cloudflared-windows-386.exe", False
        raise CloudflaredError(f"不支持的 Windows 架构: {machine}")

    if system.startswith("darwin"):
        if machine in {"x86_64", "amd64"}:
            return "cloudflared-darwin-amd64.tgz", True
        if machine in {"arm64", "aarch64"}:
            return "cloudflared-darwin-arm64.tgz", True
        raise CloudflaredError(f"不支持的 macOS 架构: {machine}")

    if system.startswith("linux"):
        if machine in {"x86_64", "amd64"}:
            return "cloudflared-linux-amd64", False
        if machine in {"aarch64", "arm64"}:
            return "cloudflared-linux-arm64", False
        raise CloudflaredError(f"不支持的 Linux 架构: {machine}")

    raise CloudflaredError(f"不支持的平台: {system}/{machine}")


def download_url(asset: str, *, version: str = CLOUDFLARED_VERSION) -> str:
    return f"{_RELEASE_BASE}/{version}/{asset}"


def _proxy_url(proxy: str, url: str) -> str:
    """GitHub 镜像前缀拼接；兼容 ``https://gh-proxy.com/`` 与无尾斜杠写法。"""
    if not proxy.strip():
        return url
    return f"{proxy.strip().rstrip('/')}/{url}"


def _cache_path() -> Path:
    return Path.home() / ".liorium" / "bin" / (
        f"cloudflared-{CLOUDFLARED_VERSION}" + (".exe" if os.name == "nt" else "")
    )


_MACHO_MAGIC = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
}


def _looks_executable(head: bytes) -> bool:
    if os.name == "nt":
        return head[:2] == b"MZ"
    if head[:4] == b"\x7fELF":
        return True
    return head[:4] in _MACHO_MAGIC


def _is_executable_file(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    try:
        with path.open("rb") as handle:
            return _looks_executable(handle.read(4))
    except OSError:
        return False


def _candidates(config_path: str = "") -> Iterable[Path]:
    if config_path:
        yield Path(config_path).expanduser()
    env = os.environ.get("CLOUDFLARED", "").strip()
    if env:
        yield Path(env).expanduser()
    found = shutil.which("cloudflared")
    if found:
        yield Path(found)
    yield _cache_path()


async def resolve_cloudflared(
    *,
    explicit: str = "",
    auto_download: bool = True,
    github_proxy: str = "",
) -> Path:
    """定位可执行文件；缓存不存在且允许时下载固定版本。"""
    for candidate in _candidates(explicit):
        if _is_executable_file(candidate):
            return candidate
    if not auto_download:
        raise CloudflaredError(
            "找不到 cloudflared（可用 config.cloudflared_path、环境变量 CLOUDFLARED、PATH "
            "或 config.auto_download=true 自动下载）"
        )
    return await _download(github_proxy=github_proxy)


async def _download(*, github_proxy: str) -> Path:
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover - 基础依赖
        raise CloudflaredError("下载 cloudflared 需要 httpx") from exc

    asset, packed = asset_for_platform()
    url = download_url(asset)
    proxy = github_proxy or os.environ.get("GITHUB_PROXY", "")
    request_url = _proxy_url(proxy, url)
    target = _cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp_target = target.with_suffix(target.suffix + ".part")
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(300.0, connect=30.0),
        ) as client:
            async with client.stream("GET", request_url) as response:
                response.raise_for_status()
                total = 0
                with tmp_target.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_DOWNLOAD_BYTES:
                            raise CloudflaredError(
                                f"cloudflared 下载过大（>{_MAX_DOWNLOAD_BYTES} 字节），拒绝落盘"
                            )
                        handle.write(chunk)
    except CloudflaredError:
        tmp_target.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 - 网络错误统一成安装失败
        tmp_target.unlink(missing_ok=True)
        raise CloudflaredError(
            f"下载 cloudflared 失败（{request_url}）: {type(exc).__name__}: {exc}"
        ) from exc

    if not tmp_target.is_file() or tmp_target.stat().st_size == 0:
        tmp_target.unlink(missing_ok=True)
        raise CloudflaredError(f"下载 cloudflared 得到空响应: {request_url}")

    with tmp_target.open("rb") as handle:
        head = handle.read(4)
    if not packed and not _looks_executable(head):
        tmp_target.unlink(missing_ok=True)
        raise CloudflaredError(
            "下载内容不是可执行文件（可能是镜像站错误页），检查 github_proxy 配置"
        )
    if packed and head[:2] != b"\x1f\x8b":
        tmp_target.unlink(missing_ok=True)
        raise CloudflaredError(
            "下载内容不是 .tgz（可能是镜像站错误页），检查 github_proxy 配置"
        )

    if packed:
        with tarfile.open(tmp_target, "r:gz") as archive:
            member = next(
                (item for item in archive.getmembers() if item.name.endswith("cloudflared")),
                None,
            )
            if member is None:
                raise CloudflaredError(f"{asset} 里没有 cloudflared 可执行文件")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise CloudflaredError(f"{asset} 里的 cloudflared 无法读取")
            target.write_bytes(extracted.read())
            with target.open("rb") as handle:
                if not _looks_executable(handle.read(4)):
                    target.unlink(missing_ok=True)
                    raise CloudflaredError(f"{asset} 里的 cloudflared 不是可执行文件")
        tmp_target.unlink(missing_ok=True)
    else:
        os.replace(tmp_target, target)

    if not target.is_file() or target.stat().st_size == 0:
        raise CloudflaredError(f"cloudflared 落盘失败: {target}")
    if os.name != "nt":
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


@dataclass
class CloudflaredTunnel:
    """一个 Quick Tunnel 子进程；``url`` 在拿到公网地址后才有值。"""

    process: asyncio.subprocess.Process
    url: str
    local_url: str
    log: logging.Logger
    readers: list[asyncio.Task[Any]] = field(default_factory=list)

    async def stop(self) -> None:
        for task in self.readers:
            task.cancel()
        self.readers.clear()
        process = self.process
        if process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


async def start_tunnel(
    binary: Path,
    local_url: str,
    *,
    timeout: float = 20.0,
    log: logging.Logger | None = None,
) -> CloudflaredTunnel:
    """启动 Quick Tunnel 并等待公网地址；超时/提前退出都抛 :class:`CloudflaredError`。"""
    logger = log or logging.getLogger("liorium.nimble.tunnel")
    try:
        process = await asyncio.create_subprocess_exec(
            str(binary),
            "tunnel",
            "--url",
            local_url,
            "--no-autoupdate",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise CloudflaredError(f"启动 cloudflared 失败: {exc}") from exc

    url_future: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def _read(stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        while True:
            line = await stream.readline()
            if not line:
                return
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                logger.debug("cloudflared: %s", text)
            match = _TUNNEL_RE.search(text)
            if match and not url_future.done():
                url_future.set_result(match.group(0))

    readers = [
        asyncio.create_task(_read(process.stderr), name="nimble-cloudflared-stderr"),
        asyncio.create_task(_read(process.stdout), name="nimble-cloudflared-stdout"),
    ]
    wait_task = asyncio.create_task(process.wait(), name="nimble-cloudflared-wait")
    try:
        done, _ = await asyncio.wait(
            {url_future, wait_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if url_future in done and url_future.result():
            # 保留 readers 继续排空 stderr/stdout：cloudflared 会持续写日志，
            # 不读会填满管道并把它自己阻塞。停止时由 stop() 取消。
            return CloudflaredTunnel(
                process=process,
                url=url_future.result(),
                local_url=local_url,
                log=logger,
                readers=list(readers),
            )
        if wait_task in done:
            code = process.returncode
            raise CloudflaredError(f"cloudflared 提前退出（exit={code}）")
        raise CloudflaredError(f"等待 Quick Tunnel 地址超时（{timeout:.0f}s）")
    except BaseException:
        wait_task.cancel()
        for task in readers:
            task.cancel()
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        raise
