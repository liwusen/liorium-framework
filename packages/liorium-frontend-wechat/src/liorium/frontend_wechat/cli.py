"""``liorium-wechat``：登录 / 状态 / 登出（独立 console script）。

登录是**一次性动作**，不该混进常驻的 ``liorium-gateway``（``docs/design/pool.md`` §8.6）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from .login import LoginError, login, probe_token
from .recognize import RecognizeTimeout, recognize
from .protocol import BASE_URL
from .store import (
    credentials_path,
    cursor_path,
    delete_credentials,
    load_credentials,
    load_cursor,
)

__all__ = ["main"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="liorium-wechat", description="微信 Bot（官方 iLink Bot API）凭证管理"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    login_parser = sub.add_parser("login", help="扫码登录并保存凭证")
    login_parser.add_argument("--account", default="default", help="本地账号别名（默认 default）")
    login_parser.add_argument("--base-url", default=BASE_URL, help="API 根地址")
    login_parser.add_argument("--force", action="store_true", help="覆盖已有凭证")
    login_parser.add_argument("--no-qr", action="store_true", help="只打印二维码内容/URL")
    login_parser.add_argument("--timeout", type=float, default=600.0, help="等待扫码的秒数")

    recognize_parser = sub.add_parser(
        "recognize",
        aliases=["recognise", "recogise"],
        help="连上微信，打印第一条消息的 wxid 后退出（不写游标）",
    )
    recognize_parser.add_argument("--account", default="default")
    recognize_parser.add_argument(
        "--timeout", type=float, default=120.0, help="等待首条消息的秒数（默认 120）"
    )

    status_parser = sub.add_parser("status", help="查看本地凭证与游标")
    status_parser.add_argument("--account", default="default")
    status_parser.add_argument("--probe", action="store_true", help="联网探测 token 是否有效")

    logout_parser = sub.add_parser("logout", help="删除本地凭证与游标")
    logout_parser.add_argument("--account", default="default")
    logout_parser.add_argument("--yes", action="store_true", help="不询问直接删除")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "login":
        return _login(args)
    if args.command in ("recognize", "recognise", "recogise"):
        return _recognize(args)
    if args.command == "status":
        return _status(args)
    return _logout(args)


def _login(args: argparse.Namespace) -> int:
    try:
        asyncio.run(
            login(
                args.account,
                base_url=args.base_url,
                force=args.force,
                no_qr=args.no_qr,
                timeout=args.timeout,
            )
        )
    except LoginError as exc:
        print(f"登录失败: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        print("已取消", file=sys.stderr)
        return 130
    return 0


def _recognize(args: argparse.Namespace) -> int:
    try:
        asyncio.run(recognize(args.account, timeout=args.timeout))
    except RecognizeTimeout:
        print("超时：没有收到任何用户消息（让好友给 Bot 发一条再试）", file=sys.stderr)
        return 2
    except LoginError as exc:
        print(f"识别失败: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        print("已取消", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - 网络错误也要有可读退出
        print(f"识别失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


def _status(args: argparse.Namespace) -> int:
    credentials = load_credentials(args.account)
    if credentials is None:
        print(f"账号 {args.account!r} 未登录（{credentials_path(args.account)}）")
        return 1
    print(f"account:   {args.account}")
    print(f"file:      {credentials_path(args.account)}")
    print(f"bot_id:    {credentials.ilink_bot_id or '-'}")
    print(f"user_id:   {credentials.ilink_user_id or '-'}")
    print(f"baseurl:   {credentials.baseurl}")
    print(f"saved_at:  {credentials.saved_at or '-'}")
    cursor = load_cursor(args.account)
    print(f"cursor:    {'有' if cursor else '无'}（{cursor_path(args.account)}）")
    if args.probe:
        ret = asyncio.run(probe_token(credentials))
        print(f"probe:     ret={ret} {'有效' if ret == 0 else '需要重新登录'}")
        return 0 if ret == 0 else 1
    return 0


def _logout(args: argparse.Namespace) -> int:
    if not args.yes:
        answer = input(f"删除账号 {args.account!r} 的凭证与游标？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("已取消")
            return 0
    existed = delete_credentials(args.account)
    print("已删除" if existed else "没有凭证可删")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
