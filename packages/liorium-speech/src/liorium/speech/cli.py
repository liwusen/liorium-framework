"""``liorium-speech`` 命令行：配置查看/修改、自检、GPT-SoVITS 服务与安装管理。

退出码：0 成功；1 配置/用法错误；2 运行时失败（网络/服务/依赖）；3 内部异常。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import inspect
import json
import logging
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import (
    SECRET_FIELDS,
    SpeechConfig,
    config_path,
    leaf_paths,
    load_config,
    mask_secret,
    masked_view,
    save_config,
    validate_config,
)
from .errors import (
    SpeechConfigError,
    SpeechError,
    SpeechUnavailableError,
)

log = logging.getLogger("liorium.speech.cli")

#: doctor 检查的可选依赖（import 名）。
_IMPORT_CHECKS: tuple[str, ...] = (
    "httpx",
    "edge_tts",
    "py7zr",
    "soundfile",
    "librosa",
    "funasr",
    "whisper",
    "torch",
)

MIN_PYTHON = (3, 11)


@dataclass(slots=True)
class DoctorCheck:
    name: str
    ok: bool
    detail: str = ""


@dataclass(slots=True)
class DoctorReport:
    """``doctor`` 的稳定输出（CI 断言 ``ok`` 与 ``checks[].name``）。"""

    ok: bool = True
    checks: list[DoctorCheck] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append(DoctorCheck(name=name, ok=ok, detail=detail))
        if not ok:
            self.ok = False

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [asdict(check) for check in self.checks]}


class _ArgumentParser(argparse.ArgumentParser):
    """把 argparse 的用法错误转成退出码 1（而不是 argparse 默认的 2）。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise SpeechConfigError(f"参数错误: {message}")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    try:
        parser = _build_parser()
        args = parser.parse_args(argv)
        return _dispatch(args)
    except SpeechConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except SpeechUnavailableError as exc:
        print(f"不可用: {exc}", file=sys.stderr)
        return 2
    except SpeechError as exc:
        print(f"失败: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一兜底
        log.exception("liorium-speech 内部错误")
        print(f"内部错误: {exc}", file=sys.stderr)
        return 3


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="liorium-speech",
        description="Liorium 语音：配置、TTS/ASR 自检与 GPT-SoVITS 管理",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="命令")

    config_parser = subparsers.add_parser("config", help="查看或修改配置")
    config_sub = config_parser.add_subparsers(dest="config_command", required=True)
    show = config_sub.add_parser("show", help="打印打码后的配置")
    show.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    set_parser = config_sub.add_parser("set", help="按点路径写入配置")
    set_parser.add_argument("path", help="点路径，例如 tts.provider")
    set_parser.add_argument("value", help="值（先按 JSON 解析，失败当字符串）")

    doctor = subparsers.add_parser("doctor", help="检查依赖、安装与选中 provider 配置")
    doctor.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")

    _add_gpt_sovits_parsers(subparsers)

    tts = subparsers.add_parser("tts", help="管理 GPT-SoVITS 服务进程")
    tts_sub = tts.add_subparsers(dest="tts_command", required=True)
    for action, help_text in (
        ("start", "启动服务（端口已监听则复用）"),
        ("stop", "停止本 CLI 拉起的服务"),
        ("status", "查看服务状态"),
    ):
        tts_sub.add_parser(action, help=help_text)
    return parser


def _add_gpt_sovits_parsers(subparsers: argparse._SubParsersAction) -> None:
    """惰性注册 ``gpt-sovits`` 子命令；模块缺失时给一个会报错的占位。"""
    try:
        from .gpt_sovits.cli import add_parsers as add_gpt_sovits_parsers
    except Exception as exc:  # noqa: BLE001 - 可选模块缺失/损坏都按不可用处理
        stub = subparsers.add_parser("gpt-sovits", help="GPT-SoVITS 安装管理（不可用）")
        stub.set_defaults(gpt_sovits_unavailable=str(exc))
        return
    try:
        add_gpt_sovits_parsers(subparsers)
    except Exception as exc:  # noqa: BLE001
        raise SpeechUnavailableError(f"gpt-sovits 子命令注册失败: {exc}") from exc


def _dispatch(args: argparse.Namespace) -> int:
    command = args.command
    if command == "config":
        if args.config_command == "show":
            return _cmd_config_show(as_json=bool(args.as_json))
        return _cmd_config_set(args.path, args.value)
    if command == "doctor":
        return _cmd_doctor(as_json=bool(args.as_json))
    if command == "tts":
        return _cmd_tts(args.tts_command)
    if command == "gpt-sovits":
        return _cmd_gpt_sovits(args)
    raise SpeechConfigError(f"未知命令: {command}")


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def _cmd_config_show(*, as_json: bool) -> int:
    cfg = load_config()
    view = masked_view(cfg)
    if as_json:
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return 0
    print(f"配置文件: {config_path()}")
    for path, value in _flatten(view):
        print(f"{path} = {json.dumps(value, ensure_ascii=False)}")
    return 0


def _cmd_config_set(dotted: str, raw_value: str) -> int:
    cfg_path = config_path()
    cfg = load_config()
    leaves = leaf_paths()
    if dotted not in leaves:
        raise SpeechConfigError(f"未知配置项: {dotted}；可用项: {', '.join(leaves)}")
    value = _parse_cli_value(raw_value)
    data = cfg.model_dump()
    _assign_path(data, dotted, value)
    try:
        updated: SpeechConfig = validate_config(data, path=cfg_path)
    except SpeechConfigError:
        raise
    except ValidationError as exc:  # pragma: no cover - validate_config 已包装
        raise SpeechConfigError(f"配置校验失败: {cfg_path}: {exc}") from exc
    save_config(updated, cfg_path)
    shown = mask_secret(str(value)) if dotted.rsplit(".", 1)[-1] in SECRET_FIELDS else value
    print(f"已写入 {cfg_path}: {dotted} = {json.dumps(shown, ensure_ascii=False)}")
    return 0


def _parse_cli_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _assign_path(data: dict[str, Any], dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    node = data
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value


def _flatten(data: Mapping[str, Any], prefix: str = ""):
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, Mapping):
            yield from _flatten(value, path)
        else:
            yield path, value


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _cmd_doctor(*, as_json: bool) -> int:
    report = build_doctor_report()
    if as_json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
        return 0
    for check in report.checks:
        status = "ok" if check.ok else "FAIL"
        suffix = f": {check.detail}" if check.detail else ""
        print(f"[{status}] {check.name}{suffix}")
    print("总体: 通过" if report.ok else "总体: 有未通过项")
    return 0


def build_doctor_report(*, cfg: SpeechConfig | None = None) -> DoctorReport:
    """构造自检报告（不打印；供 CLI 与测试复用）。"""
    report = DoctorReport()
    version = ".".join(str(part) for part in sys.version_info[:3])
    current = sys.version_info[:2]
    report.add(
        name="python",
        ok=current >= MIN_PYTHON,
        detail=f"{version}（需要 >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}）",
    )
    for module in _IMPORT_CHECKS:
        available, detail = _check_import(module)
        report.add(name=module, ok=available, detail=detail)

    speech = cfg if cfg is not None else _load_config_for_doctor(report)
    extra_roots: list[Path] = []
    if speech is not None:
        root = speech.tts.gpt_sovits.root.strip()
        if root:
            extra_roots.append(Path(root).expanduser())
    report.checks.append(_gpt_sovits_installation_check(extra_roots))
    if speech is not None:
        report.checks.append(_tts_provider_check(speech))
        report.checks.append(_asr_provider_check(speech))
    report.ok = all(check.ok for check in report.checks)
    return report


def _load_config_for_doctor(report: DoctorReport) -> SpeechConfig | None:
    try:
        return load_config()
    except SpeechConfigError as exc:
        report.add(name="config", ok=False, detail=str(exc))
        return None


def _check_import(module: str) -> tuple[bool, str]:
    try:
        spec = importlib.util.find_spec(module)
    except Exception as exc:  # noqa: BLE001 - 损坏的安装可能抛任意异常
        return False, f"导入失败: {exc}"
    if spec is None:
        return False, "未安装（可选依赖）"
    return True, "已安装"


def _gpt_sovits_installation_check(extra_roots: list[Path] | None = None) -> DoctorCheck:
    try:
        from .gpt_sovits.discovery import discover_installations
    except Exception as exc:  # noqa: BLE001
        return DoctorCheck(
            name="gpt-sovits-install",
            ok=False,
            detail=f"发现器不可用: {exc}",
        )
    try:
        installations = list(discover_installations(extra_roots=extra_roots or []))
    except Exception as exc:  # noqa: BLE001
        return DoctorCheck(name="gpt-sovits-install", ok=False, detail=f"扫描失败: {exc}")
    if not installations:
        return DoctorCheck(name="gpt-sovits-install", ok=False, detail="未发现安装")
    roots = []
    for item in installations:
        root = getattr(item, "root", item)
        roots.append(str(root))
    return DoctorCheck(
        name="gpt-sovits-install",
        ok=True,
        detail=f"发现 {len(roots)} 套安装: {', '.join(roots[:3])}",
    )


def _tts_provider_check(cfg: SpeechConfig) -> DoctorCheck:
    section = cfg.tts
    name = section.provider
    missing: list[str] = []
    if name == "openai":
        if not section.openai.api_key.strip():
            missing.append("tts.openai.api_key")
        if not section.openai.base_url.strip():
            missing.append("tts.openai.base_url")
    elif name == "mimo":
        if not section.mimo.api_key.strip():
            missing.append("tts.mimo.api_key")
    elif name == "deepseek":
        if not section.deepseek.api_key.strip():
            missing.append("tts.deepseek.api_key")
    elif name == "faustbot_cloud":
        if not section.faustbot_cloud.base_url.strip():
            missing.append("tts.faustbot_cloud.base_url")
        if not section.faustbot_cloud.service_key.strip():
            missing.append("tts.faustbot_cloud.service_key")
        if not (section.faustbot_cloud.refer_wav or section.gpt_sovits.refer_wav).strip():
            missing.append("tts.faustbot_cloud.refer_wav")
    elif name == "gpt-sovits":
        root = Path(section.gpt_sovits.root).expanduser()
        if not root.exists():
            missing.append(f"tts.gpt_sovits.root（{root} 不存在）")
    detail = "已配置" if not missing else "缺少: " + ", ".join(missing)
    return DoctorCheck(name="tts.provider", ok=not missing, detail=f"{name}: {detail}")


def _asr_provider_check(cfg: SpeechConfig) -> DoctorCheck:
    section = cfg.asr
    name = section.provider
    missing: list[str] = []
    if name == "openai":
        if not section.openai.api_key.strip():
            missing.append("asr.openai.api_key")
        if not section.openai.base_url.strip():
            missing.append("asr.openai.base_url")
    elif name == "mimo":
        if not section.mimo.api_key.strip():
            missing.append("asr.mimo.api_key")
    elif name == "deepseek":
        if not section.deepseek.api_key.strip():
            missing.append("asr.deepseek.api_key")
    elif name == "faustbot_cloud":
        if not section.faustbot_cloud.base_url.strip():
            missing.append("asr.faustbot_cloud.base_url")
        if not section.faustbot_cloud.service_key.strip():
            missing.append("asr.faustbot_cloud.service_key")
    elif name == "funasr":
        if not section.funasr.model.strip():
            missing.append("asr.funasr.model")
    elif name == "whisper":
        if not section.whisper.model.strip():
            missing.append("asr.whisper.model")
    detail = "已配置" if not missing else "缺少: " + ", ".join(missing)
    return DoctorCheck(name="asr.provider", ok=not missing, detail=f"{name}: {detail}")


# ---------------------------------------------------------------------------
# tts / gpt-sovits（惰性委派）
# ---------------------------------------------------------------------------


def _cmd_tts(action: str) -> int:
    async def run() -> Any:
        try:
            from .gpt_sovits.service import GptSovitsService
        except Exception as exc:  # noqa: BLE001 - 可选模块
            raise SpeechUnavailableError(f"GPT-SoVITS 服务模块不可用: {exc}") from exc
        cfg = load_config()
        service = GptSovitsService(cfg.tts.gpt_sovits, speech=cfg)
        method = getattr(service, action, None)
        if method is None:
            raise SpeechUnavailableError(f"GPT-SoVITS 服务不支持操作: {action}")
        return await method()

    result = _run_async(run())
    _print_service_result(action, result)
    return 0


def _print_service_result(action: str, result: Any) -> None:
    if result is None:
        print(f"{action}: 完成")
        return
    if isinstance(result, Mapping):
        for key, value in result.items():
            print(f"{key}: {value}")
        return
    print(f"{action}: {result}")


def _cmd_gpt_sovits(args: argparse.Namespace) -> int:
    unavailable = getattr(args, "gpt_sovits_unavailable", None)
    if unavailable:
        raise SpeechUnavailableError(f"gpt-sovits 子命令不可用: {unavailable}")
    try:
        from .gpt_sovits.cli import run as run_gpt_sovits
    except Exception as exc:  # noqa: BLE001
        raise SpeechUnavailableError(f"gpt-sovits 子命令不可用: {exc}") from exc
    result = run_gpt_sovits(args)
    if inspect.isawaitable(result):
        result = _run_async(result)
    return int(result or 0)


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    coro.close()
    raise SpeechError("liorium-speech CLI 不能在运行中的事件循环内调用")
