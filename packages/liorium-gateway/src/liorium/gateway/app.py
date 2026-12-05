"""``liorium-gateway``：读 ``pool.json``，起一片森林，等信号，反序停机。

设计依据：``docs/design/pool.md`` §9。默认同时启动 HTTP 宿主（``--host``/``--port``，
``--no-http`` 关闭）；要看配置是否可用就 ``--check``（不启动、不联网、不建 app）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path

from liorium.pool import AgentPool, PoolConfigError, PoolError

_LOG = logging.getLogger("liorium.gateway")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_PARTIAL = 2

_DEFAULT_DIRS = (".liorium",)


def resolve_pool_path(explicit: str | Path | None = None, *, cwd: Path | None = None) -> Path:
    """``--pool`` > ``./.liorium/pool.json`` > ``~/.liorium/pool.json``。"""
    if explicit is not None:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise PoolConfigError(f"pool 文件不存在: {path}")
        return path
    base = Path.cwd() if cwd is None else Path(cwd)
    candidates = [base / ".liorium" / "pool.json", Path.home() / ".liorium" / "pool.json"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise PoolConfigError(
        "找不到 pool.json：用 --pool 指定，或放到 "
        + " / ".join(str(item) for item in candidates)
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="liorium-gateway",
        description="从 pool.json 启动一片 Liorium Agent 森林（一会话一 Agent + N 前端）。",
    )
    parser.add_argument("--pool", metavar="PATH", default=None, help="pool.json 路径")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址（默认 127.0.0.1）")
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="HTTP 监听端口（默认 8080；workers 固定为 1）",
    )
    parser.add_argument(
        "--no-http",
        action="store_true",
        help="只启动 Agent 森林，不启动 HTTP 宿主",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        help="日志级别（默认 INFO）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只加载并校验 pool.json 与全部 profile（不启动、不联网）",
    )
    return parser


def _configure_logging(level: str) -> None:
    """只在没有根 handler 时配置日志（嵌入方 / pytest 已有 handler 时不劫持）。"""
    root = logging.getLogger()
    if root.handlers:
        return
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(args.log_level)
    try:
        path = resolve_pool_path(args.pool)
        pool = AgentPool.load(path)
    except (PoolConfigError, PoolError) as exc:
        _LOG.error("配置加载失败: %s", exc)
        return EXIT_CONFIG
    except Exception as exc:  # noqa: BLE001 - 未预期的配置期异常也要有退出码
        _LOG.error("配置加载失败: %s: %s", type(exc).__name__, exc, exc_info=exc)
        return EXIT_CONFIG

    if args.check:
        print(f"pool: {path}")
        print(f"conversations: {len(pool.conversations())}")
        for route in pool.routes():
            print(f"  - {route.conversation} -> {route.profile}")
        return EXIT_OK

    try:
        return asyncio.run(
            _serve(pool, host=args.host, port=args.port, http=not args.no_http)
        )
    except KeyboardInterrupt:  # pragma: no cover - Windows 兜底
        return EXIT_OK


async def _serve(
    pool: AgentPool,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    http: bool = False,
) -> int:
    """``http=False`` 时保持旧的「只起森林」行为；CLI 默认走 HTTP。"""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    _install_signals(loop, stop)

    if http:
        from liorium.gateway.http_host import serve as http_serve

        report = await http_serve(pool, host, port, stop_event=stop)
        failed = getattr(report, "failed", ())
        return EXIT_OK if not failed else EXIT_PARTIAL

    report = await pool.start()
    for key, error in report.failed:
        _LOG.error("会话 %s 启动失败: %s", key, error)
    _LOG.info(
        "gateway 已启动：%d 个会话（失败 %d 个）",
        len(report.started),
        len(report.failed),
    )
    try:
        await stop.wait()
    finally:
        _LOG.info("gateway 停机中…")
        with contextlib.suppress(Exception):
            await asyncio.shield(pool.stop())
        _LOG.info("gateway 已停止")
    return EXIT_OK if not report.failed else EXIT_PARTIAL


def _install_signals(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    names = ["SIGINT", "SIGTERM"]
    if hasattr(signal, "SIGBREAK"):  # Windows：Ctrl+Break
        names.append("SIGBREAK")
    for name in names:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
            continue
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        try:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        except (ValueError, OSError):  # pragma: no cover - 非主线程等
            continue


__all__ = ["build_parser", "main", "resolve_pool_path"]
