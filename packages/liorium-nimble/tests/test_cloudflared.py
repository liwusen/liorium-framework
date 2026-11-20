from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from liorium.nimble import cloudflared as cf


def test_asset_for_platform():
    assert cf.asset_for_platform("win32", "AMD64") == ("cloudflared-windows-amd64.exe", False)
    assert cf.asset_for_platform("linux", "x86_64") == ("cloudflared-linux-amd64", False)
    assert cf.asset_for_platform("linux", "aarch64") == ("cloudflared-linux-arm64", False)
    assert cf.asset_for_platform("darwin", "arm64") == ("cloudflared-darwin-arm64.tgz", True)
    with pytest.raises(cf.CloudflaredError):
        cf.asset_for_platform("plan9", "mips")


def test_download_url_and_proxy_prefix():
    url = cf.download_url("cloudflared-linux-amd64")
    assert url == (
        "https://github.com/cloudflare/cloudflared/releases/download/"
        "2026.11.1/cloudflared-linux-amd64"
    )
    assert cf._proxy_url("", url) == url
    assert cf._proxy_url("https://gh-proxy.com/", url) == f"https://gh-proxy.com/{url}"
    assert cf._proxy_url("https://gh-proxy.com", url) == f"https://gh-proxy.com/{url}"


async def test_resolve_explicit_binary(tmp_path: Path, monkeypatch):
    binary = tmp_path / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    binary.write_bytes(b"MZ" + b"\0" * 32 if os.name == "nt" else b"\x7fELF" + b"\0" * 32)
    monkeypatch.delenv("CLOUDFLARED", raising=False)
    resolved = await cf.resolve_cloudflared(explicit=str(binary), auto_download=False)
    assert resolved == binary


async def test_resolve_missing_without_download(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(cf, "_cache_path", lambda: tmp_path / "missing")
    monkeypatch.setattr(cf.shutil, "which", lambda _name: None)
    monkeypatch.delenv("CLOUDFLARED", raising=False)
    with pytest.raises(cf.CloudflaredError, match="找不到 cloudflared"):
        await cf.resolve_cloudflared(auto_download=False)


class _FakeProc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.stderr = asyncio.StreamReader()
        self.stdout = asyncio.StreamReader()
        self._done = asyncio.Event()
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode or 0


async def test_start_tunnel_parses_url(monkeypatch):
    proc = _FakeProc()
    proc.stderr.feed_data(
        b"INF |  https://example-test.trycloudflare.com  |\n"
    )
    proc.stderr.feed_eof()
    proc.stdout.feed_eof()

    async def fake_exec(*args, **kwargs):
        assert args[1:] == (
            "tunnel",
            "--url",
            "http://127.0.0.1:1234",
            "--no-autoupdate",
        )
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    tunnel = await cf.start_tunnel(Path("cloudflared"), "http://127.0.0.1:1234", timeout=2)
    assert tunnel.url == "https://example-test.trycloudflare.com"
    await tunnel.stop()
    assert proc.terminated


async def test_start_tunnel_timeout_kills(monkeypatch):
    proc = _FakeProc()
    proc.stderr.feed_eof()
    proc.stdout.feed_eof()

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(cf.CloudflaredError, match="超时"):
        await cf.start_tunnel(Path("cloudflared"), "http://127.0.0.1:1234", timeout=0.05)
    assert proc.terminated
