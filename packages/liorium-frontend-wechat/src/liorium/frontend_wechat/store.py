"""凭证与游标的落盘（0600 / 原子写）。

布局（``docs/design/pool.md`` §8.6）::

    ~/.liorium/wechat/<account>.json          # bot_token / ilink_bot_id / baseurl / ilink_user_id / saved_at
    ~/.liorium/wechat/<account>/cursor.json   # get_updates_buf
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .protocol import BASE_URL

__all__ = [
    "Credentials",
    "accounts_root",
    "clear_cursor",
    "credentials_path",
    "cursor_path",
    "delete_credentials",
    "load_credentials",
    "load_cursor",
    "save_credentials",
    "save_cursor",
]


@dataclass(frozen=True, slots=True)
class Credentials:
    bot_token: str
    baseurl: str = BASE_URL
    ilink_bot_id: str | None = None
    ilink_user_id: str | None = None
    saved_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> "Credentials":
        token = str(raw.get("bot_token") or "")
        if not token:
            raise ValueError("凭证缺少 bot_token")
        return cls(
            bot_token=token,
            baseurl=str(raw.get("baseurl") or BASE_URL),
            ilink_bot_id=(str(raw["ilink_bot_id"]) if raw.get("ilink_bot_id") else None),
            ilink_user_id=(str(raw["ilink_user_id"]) if raw.get("ilink_user_id") else None),
            saved_at=str(raw.get("saved_at") or ""),
        )


def accounts_root(root: str | Path | None = None) -> Path:
    return Path(root).expanduser() if root is not None else Path.home() / ".liorium" / "wechat"


def credentials_path(account: str, root: str | Path | None = None) -> Path:
    return accounts_root(root) / f"{_safe(account)}.json"


def cursor_path(account: str, root: str | Path | None = None) -> Path:
    return accounts_root(root) / _safe(account) / "cursor.json"


def load_credentials(account: str, root: str | Path | None = None) -> Credentials | None:
    path = credentials_path(account, root)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    try:
        return Credentials.from_dict(raw)
    except ValueError:
        return None


def save_credentials(
    credentials: Credentials,
    account: str,
    root: str | Path | None = None,
) -> Path:
    path = credentials_path(account, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = credentials.to_dict()
    if not payload.get("saved_at"):
        payload["saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return path


def delete_credentials(account: str, root: str | Path | None = None) -> bool:
    path = credentials_path(account, root)
    existed = path.is_file()
    if existed:
        path.unlink()
    clear_cursor(account, root)
    return existed


def load_cursor(account: str, root: str | Path | None = None) -> str | None:
    path = cursor_path(account, root)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    value = raw.get("get_updates_buf")
    return str(value) if value else None


def save_cursor(account: str, cursor: str, root: str | Path | None = None) -> Path:
    path = cursor_path(account, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"get_updates_buf": cursor, "updated_at": time.time()}
    _atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", mode=0o600)
    return path


def clear_cursor(account: str, root: str | Path | None = None) -> None:
    path = cursor_path(account, root)
    if path.is_file():
        path.unlink()


def _safe(account: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in account)
    return cleaned or "default"


def _atomic_write(path: Path, text: str, *, mode: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:  # pragma: no cover - Windows 上 chmod 语义有限
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:  # pragma: no cover
        pass
