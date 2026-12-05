"""``liorium-avatar``：单 profile 的独立 live 页面服务（不依赖 gateway）。

```bash
liorium-avatar --profile personas/alice.json [--conversation alice] \
               [--host 127.0.0.1] [--port 8090] [--log-level INFO] [--check]
```

独立模式复用同一套挂载表：根 app 只有 ``/healthz`` 与 ``/f`` 常驻分发器，avatar 子应用
照常通过 ``registry.mount_router`` 进来，所以页面真实路径是 ``/f<http_prefix>``。
``--check`` 只加载并校验 profile（不启动、不联网、不建 app）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from liorium.frontend.http import DynamicDispatcher, HttpMountRegistry, bind_loop, get_registry
from liorium.pool import AgentPool, PoolConfigError, PoolError, PoolLimits, PoolRoute

from .frontend import AvatarFrontend

__all__ = ["build_app", "build_parser", "main"]

_LOG = logging.getLogger("liorium.avatar_interact.cli")

EXIT_OK = 0
EXIT_CONFIG = 1

HTTP_WORKERS = 1
"""pool / Agent / 挂载表都是进程内单例，多 worker 会重复起一片森林。"""

DISPATCHER_PREFIX = "/f"
"""根 app 上的常驻分发器前缀（与 gateway 一致）。"""

_DEFAULT_MODELS_DIR = "~/.liorium/models/live2d"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="liorium-avatar",
        description="单 profile 的 Liorium Avatar live 页面（FastAPI + uvicorn）。",
    )
    parser.add_argument("--profile", metavar="PATH", required=True, help="Agent profile 路径")
    parser.add_argument(
        "--conversation",
        default=None,
        help="会话键（默认取 profile 文件名 stem）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8090, help="HTTP 监听端口（默认 8090）")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        help="日志级别（默认 INFO）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只加载并校验 profile，打印会话/前端/模型路径（不启动、不联网）",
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


def build_app(
    pool: Any,
    registry: HttpMountRegistry,
    *,
    route: PoolRoute,
    host: str = "127.0.0.1",
    port: int = 8090,
) -> FastAPI:
    """根 app：``/healthz`` + ``/f`` 分发器；lifespan 里加会话、停机时收干净。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bind_loop(asyncio.get_running_loop())
        try:
            await pool.add(route)
            _log_page_url(route.conversation, host, port)
            yield
        finally:
            with contextlib.suppress(Exception):
                await registry.close_all()
            with contextlib.suppress(Exception):
                await pool.stop()

    app = FastAPI(title="liorium avatar", lifespan=lifespan)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "conversation": route.conversation}

    app.mount(DISPATCHER_PREFIX, DynamicDispatcher(registry))
    registry.public_root = DISPATCHER_PREFIX
    return app


def _log_page_url(conversation: str, host: str, port: int) -> None:
    frontend = AvatarFrontend.active(conversation)
    if frontend is None:
        _LOG.warning(
            "会话 %s 没有启动 avatar 前端（profile 里可能没声明），无法打印页面 URL",
            conversation,
        )
        return
    # 分发器前缀（`/f`）由 registry.public_root 补齐，这里只给主机。
    origin = f"http://{host}:{port}"
    _LOG.info("avatar 页面：%s", frontend.page_url(origin=origin))


async def _serve(args: argparse.Namespace, conversation: str) -> int:
    import uvicorn

    profile = Path(args.profile).expanduser()
    route = PoolRoute(conversation=conversation, profile=str(profile))
    pool = AgentPool(path=None, routes={}, limits=PoolLimits())
    registry = get_registry()
    app = build_app(pool, registry, route=route, host=args.host, port=args.port)
    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        lifespan="on",
        workers=HTTP_WORKERS,
        log_level=args.log_level.lower(),
    )
    server = uvicorn.Server(config)
    _LOG.info(
        "liorium-avatar 监听 http://%s:%d（workers=%d，分发前缀 %s）",
        args.host,
        args.port,
        HTTP_WORKERS,
        DISPATCHER_PREFIX,
    )
    await server.serve()
    return EXIT_OK


def _check(args: argparse.Namespace, conversation: str) -> int:
    """加载并校验 profile：借一份临时 pool.json 走与运行时完全相同的校验路径。"""
    profile_path = Path(args.profile).expanduser()
    if not profile_path.is_file():
        _LOG.error("profile 不存在: %s", profile_path)
        return EXIT_CONFIG
    route = PoolRoute(conversation=conversation, profile=str(profile_path.resolve()))
    try:
        with tempfile.TemporaryDirectory(prefix="liorium-avatar-check-") as tmp:
            pool_file = Path(tmp) / "pool.json"
            pool_file.write_text(
                json.dumps(
                    {"version": 1, "routes": [route.model_dump()]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            AgentPool.load(pool_file)
    except (PoolError, PoolConfigError) as exc:
        _LOG.error("配置校验失败: %s", exc)
        return EXIT_CONFIG
    except Exception as exc:  # noqa: BLE001 - 未预期的配置期异常也要有退出码
        _LOG.error("配置校验失败: %s: %s", type(exc).__name__, exc, exc_info=exc)
        return EXIT_CONFIG

    _print_check(profile_path, conversation)
    return EXIT_OK


def _print_check(profile_path: Path, conversation: str) -> None:
    try:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):  # pragma: no cover - AgentPool.load 已经校验过
        raw = {}
    if not isinstance(raw, dict):
        raw = {}

    print(f"profile: {profile_path}")
    print(f"conversation: {conversation}")
    print(f"model: {raw.get('model') or '(provider default)'}")

    frontends = raw.get("frontends")
    if not isinstance(frontends, list):
        frontends = []
    print(f"frontends: {len(frontends)}")
    for entry in frontends:
        if isinstance(entry, dict):
            print(f"  - {entry.get('id')} <- {entry.get('source')}")

    avatar = next(
        (item for item in frontends if isinstance(item, dict) and item.get("id") == "avatar"),
        None,
    )
    config = avatar.get("config") if isinstance(avatar, dict) else None
    if not isinstance(config, dict):
        config = {}
    prefix = str(config.get("http_prefix") or "/avatar/${conversation}")
    print(f"avatar.http_prefix: {prefix.replace('${conversation}', conversation)}")
    models_dir = str(config.get("models_dir") or _DEFAULT_MODELS_DIR)
    print(f"avatar.models_dir: {Path(models_dir).expanduser()}")

    realms = raw.get("realms")
    print(f"realms: {len(realms) if isinstance(realms, list) else 0}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(args.log_level)
    conversation = args.conversation or Path(args.profile).expanduser().stem
    if args.check:
        return _check(args, conversation)
    try:
        return asyncio.run(_serve(args, conversation))
    except KeyboardInterrupt:  # pragma: no cover - Windows 兜底
        return EXIT_OK
