"""``liorium-speech gpt-sovits ...`` 子命令。

安装/升级进度写 stderr（人类可读），``--json`` 时结果写 stdout；Ctrl+C 会取消并清理临时目录。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

from ..config import load_config, save_config
from ..errors import (
    SpeechConfigError,
    SpeechError,
    SpeechNetworkError,
    SpeechRateLimitError,
    SpeechUnavailableError,
)
from . import installer
from .discovery import Installation, find_best, find_for_root, inspect_root, normalize_model
from .service import GptSovitsService

ACTIONS = ("status", "install", "upgrade", "verify", "remove")


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="以 JSON 输出结果",
    )


def add_parsers(subparsers: Any) -> None:
    """注册 ``gpt-sovits`` 子命令（``tts start|stop|status`` 由顶层 cli 负责）。"""
    parser = subparsers.add_parser(
        "gpt-sovits",
        help="管理 GPT-SoVITS 安装与服务",
        description="GPT-SoVITS V5 安装、升级、校验、卸载与服务状态。",
    )
    _add_json_flag(parser)
    actions = parser.add_subparsers(dest="gpt_action", required=True)

    status_parser = actions.add_parser("status", help="查看安装与服务状态")
    _add_json_flag(status_parser)

    install_parser = actions.add_parser("install", help="下载并安装 V5 全量包")
    install_parser.add_argument(
        "--variant",
        choices=("standard", "nvidia50"),
        default="standard",
        help="显卡变体（50 系选 nvidia50）",
    )
    _add_json_flag(install_parser)

    upgrade_parser = actions.add_parser("upgrade", help="下载 V5 增量包并升级")
    _add_json_flag(upgrade_parser)

    verify_parser = actions.add_parser("verify", help="校验 V5 安装文件")
    verify_parser.add_argument("--root", default=None, help="安装根（默认用配置/自动发现）")
    _add_json_flag(verify_parser)

    remove_parser = actions.add_parser("remove", help="删除安装根")
    remove_parser.add_argument("--root", default=None, help="安装根（默认用配置/自动发现）")
    remove_parser.add_argument("--yes", action="store_true", help="确认删除")
    _add_json_flag(remove_parser)


def _use_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _progress_printer() -> Callable[[str, float | None, str], None]:
    def callback(stage: str, percent: float | None, detail: str) -> None:
        if percent is None:
            line = f"[{stage}] {detail}"
        else:
            line = f"[{stage}] {percent:5.1f}%  {detail}"
        print(line, file=sys.stderr, flush=True)

    return callback


def _gpt_config(config: Any) -> Any:
    tts = getattr(config, "tts", None)
    return getattr(tts, "gpt_sovits", None) if tts is not None else None


def _hub_for(cfg: Any) -> Path:
    root = Path(str(getattr(cfg, "root", "") or "")).expanduser()
    if (root / "api.py").is_file():
        return root.parent
    return root


def _resolve_install(cfg: Any, explicit: str | None = None) -> Installation | None:
    if explicit:
        return find_for_root(explicit) or find_best(Path(explicit).expanduser())
    root = str(getattr(cfg, "root", "") or "")
    install = find_for_root(root)
    if install is not None:
        return install
    if root:
        install = find_best(Path(root).expanduser())
        if install is not None:
            return install
    return None


def _save_install(cfg: Any, config: Any, install: Installation) -> str | None:
    """把安装根与可用底模写回配置；返回写入的路径（失败抛 SpeechConfigError）。"""
    model = "v5turbo" if "v5turbo" in install.available_models else (
        install.available_models[0] if install.available_models else normalize_model(
            getattr(cfg, "model", None)
        )
    )
    if not hasattr(cfg, "root"):
        return None
    cfg.root = str(install.root)
    cfg.model = model
    path = save_config(config)
    return str(path)


def _status_payload(cfg: Any, config: Any) -> dict[str, Any]:
    service = GptSovitsService(cfg, speech=config)
    return service.status_sync()


def _handle_status(args: argparse.Namespace, cfg: Any, config: Any) -> int:
    payload = _status_payload(cfg, config)
    if _use_json(args):
        _print_json(payload)
        return 0
    install = payload.get("install") or {}
    if install:
        print(f"安装: {install.get('root')} ({install.get('kind')}, {install.get('variant')})")
        weights = ", ".join(install.get("weights") or []) or "无"
        print(f"权重: {weights}")
        print(f"说明: {install.get('detail')}")
    else:
        print("安装: 未找到")
    state = "运行中" if payload.get("running") else "未运行"
    print(
        f"服务: {state}  端口={payload.get('port')}  pid={payload.get('pid')}  "
        f"自有进程={payload.get('owns_process')}  {payload.get('detail')}"
    )
    return 0


def _handle_install(args: argparse.Namespace, cfg: Any, config: Any) -> int:
    hub = _hub_for(cfg)
    install = installer.install(
        args.variant,
        progress=_progress_printer(),
        hub=hub,
    )
    saved = _save_install(cfg, config, install)
    payload = {"install": install.as_dict(), "config": saved}
    if _use_json(args):
        _print_json(payload)
    else:
        print(f"安装完成: {install.root}")
        if saved:
            print(f"已写入配置: {saved}")
    return 0


def _handle_upgrade(args: argparse.Namespace, cfg: Any, config: Any) -> int:
    hub = _hub_for(cfg)
    install = installer.upgrade(
        progress=_progress_printer(),
        hub=hub,
        root=getattr(cfg, "root", None),
    )
    saved = _save_install(cfg, config, install)
    payload = {"install": install.as_dict(), "config": saved}
    if _use_json(args):
        _print_json(payload)
    else:
        print(f"升级完成: {install.root}")
        if saved:
            print(f"已写入配置: {saved}")
    return 0


def _handle_verify(args: argparse.Namespace, cfg: Any, config: Any) -> int:
    install = _resolve_install(cfg, args.root)
    root = install.root if install is not None else Path(str(getattr(cfg, "root", ""))).expanduser()
    report = installer.verify(root)
    if _use_json(args):
        _print_json(report.as_dict())
    elif report.ok:
        print(f"校验通过: {report.root}")
        print(f"权重: {', '.join(report.weights)}")
    else:
        print(f"校验失败: {report.root}", file=sys.stderr)
        print(report.detail, file=sys.stderr)
    return 0 if report.ok else 1


def _handle_remove(args: argparse.Namespace, cfg: Any, config: Any) -> int:
    if not args.yes:
        raise SpeechConfigError("删除 GPT-SoVITS 安装需要 --yes 确认")
    install = _resolve_install(cfg, args.root)
    if install is None:
        raise SpeechConfigError("未找到可删除的 GPT-SoVITS 安装")
    installer.remove(install.root, yes=True)
    if _use_json(args):
        _print_json({"removed": str(install.root)})
    else:
        print(f"已删除: {install.root}")
    return 0


_HANDLERS: dict[str, Callable[[argparse.Namespace, Any, Any], int]] = {
    "status": _handle_status,
    "install": _handle_install,
    "upgrade": _handle_upgrade,
    "verify": _handle_verify,
    "remove": _handle_remove,
}


def _exit_code(exc: SpeechError) -> int:
    if isinstance(exc, (SpeechNetworkError, SpeechRateLimitError, SpeechUnavailableError)):
        return 2
    return 1


def run(args: argparse.Namespace, config: Any = None) -> int:
    """执行 ``gpt-sovits`` 子命令；返回进程退出码。"""
    action = getattr(args, "gpt_action", None) or getattr(args, "action", None)
    handler = _HANDLERS.get(str(action or ""))
    if handler is None:
        print(f"未知 gpt-sovits 子命令: {action}", file=sys.stderr)
        return 2

    if config is None:
        config = load_config()
    cfg = _gpt_config(config)
    if cfg is None:
        raise SpeechConfigError("配置缺少 tts.gpt_sovits 小节")

    try:
        return handler(args, cfg, config)
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 1
    except installer.InstallCancelled as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except SpeechError as exc:
        if _use_json(args):
            _print_json({"status": "error", "error": str(exc)})
        else:
            print(f"错误: {exc}", file=sys.stderr)
        return _exit_code(exc)


__all__ = ["ACTIONS", "add_parsers", "run"]
