"""liorium 桥客户端（纯标准库，单文件）。

被注入到 ``PYTHONPATH``；Python 内核和 ``liorium-bridge`` CLI 都用它。
不 import liorium，因此可以在任意 venv / 系统 Python 里运行。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import (
    HTTPErrorProcessor,
    HTTPHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
)

TIMEOUT = float(os.environ.get("LIORIUM_BRIDGE_TIMEOUT", "3600"))
_OPENER = None


def _opener() -> OpenerDirector:
    """只装 HTTP handler 的 opener。

    桥只走 ``http://127.0.0.1``；不要用 ``build_opener`` 的默认 HTTPSHandler：
    它在 Windows 上每次构造都会扫描证书库（实测 1.2s），桥调用会被拖慢一个数量级。
    """
    global _OPENER
    if _OPENER is None:
        opener = OpenerDirector()
        opener.add_handler(ProxyHandler({}))
        opener.add_handler(HTTPHandler())
        opener.add_handler(HTTPErrorProcessor())
        _OPENER = opener
    return _OPENER


class BridgeError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"[{self.code}] {self.message}")


def _rpc(method: str, params: Mapping[str, Any] | None = None) -> Any:
    url = os.environ.get("LIORIUM_BRIDGE_URL")
    token = os.environ.get("LIORIUM_BRIDGE_TOKEN")
    if not url or not token:
        raise BridgeError(
            "not_configured",
            "缺少 LIORIUM_BRIDGE_URL / LIORIUM_BRIDGE_TOKEN（只能在 execute 启动的进程里用）",
        )
    body = json.dumps(
        {"method": method, "params": dict(params or {})}, ensure_ascii=False
    ).encode("utf-8")
    request = Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    opener = _opener()
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            raw = response.read()
    except HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            raise BridgeError("http_error", f"HTTP {exc.code}: {exc.reason}") from exc
        error = payload.get("error") or {}
        raise BridgeError(
            error.get("code", "http_error"), error.get("message", str(exc))
        ) from exc
    except URLError as exc:
        raise BridgeError("connection_error", str(exc)) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeError("bad_response", "桥返回的不是 JSON") from exc
    if not payload.get("ok"):
        error = payload.get("error") or {}
        raise BridgeError(error.get("code", "error"), error.get("message", "未知桥错误"))
    return payload.get("result")


class ToolProxy:
    def list(self) -> Any:
        return _rpc("tool.list")

    def call(self, name: str, args: Mapping[str, Any] | None = None) -> Any:
        return _rpc("tool.call", {"name": name, "args": dict(args or {})})

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def invoke(args: Mapping[str, Any] | None = None, **kwargs: Any) -> Any:
            merged = dict(args or {})
            merged.update(kwargs)
            return self.call(name, merged)

        return invoke


class VfsProxy:
    def stat(self, path: str) -> Any:
        return _rpc("vfs.stat", {"path": path})

    def exists(self, path: str) -> bool:
        return bool(_rpc("vfs.exists", {"path": path}))

    def list(self, path: str = "agent://") -> Any:
        return _rpc("vfs.list", {"path": path})

    def find(
        self, pattern: str, path: str = "agent://", include_projected: bool = False
    ) -> Any:
        return _rpc(
            "vfs.find",
            {
                "path": path,
                "pattern": pattern,
                "include_projected": include_projected,
            },
        )

    def search(
        self, pattern: str, path: str = "agent://", *, max_results: int = 50
    ) -> Any:
        """按正则搜索 VFS 文本；返回 ``{hits:[{path, display, line, text}], truncated, ...}``。"""
        return _rpc(
            "vfs.search",
            {"path": path, "pattern": pattern, "max_results": int(max_results)},
        )

    def tree(self, path: str = "agent://", max_depth: int = 3) -> Any:
        return _rpc("vfs.tree", {"path": path, "max_depth": max_depth})

    def read_text(self, path: str) -> Any:
        return _rpc("vfs.read_text", {"path": path})

    def read_bytes(self, path: str) -> bytes:
        payload = _rpc("vfs.read_bytes", {"path": path})
        return base64.b64decode(payload["base64"])

    def write_text(self, path: str, text: str) -> Any:
        return _rpc("vfs.write_text", {"path": path, "text": text})

    def write_bytes(self, path: str, data: bytes) -> Any:
        return _rpc(
            "vfs.write_bytes",
            {"path": path, "base64": base64.b64encode(data).decode("ascii")},
        )

    def edit_text(self, path: str, old: str, new: str) -> Any:
        return _rpc("vfs.edit_text", {"path": path, "old": old, "new": new})

    def mkdir(self, path: str) -> Any:
        return _rpc("vfs.mkdir", {"path": path})

    def remove(self, path: str, recursive: bool = False) -> Any:
        return _rpc("vfs.remove", {"path": path, "recursive": recursive})


def module_names() -> list[str]:
    """当前 execute 内核可用的模块代理名（能力包注册的，如 ``agile`` / ``equeue``）。"""
    return list(_rpc("execute.modules.names") or [])


def module_call(
    module: str,
    method: str,
    args: "tuple[Any, ...] | list[Any]" = (),
    kwargs: Mapping[str, Any] | None = None,
) -> Any:
    """调用能力包注册的模块方法（白名单在宿主侧校验）。"""
    return _rpc(
        "execute.module.call",
        {
            "module": str(module),
            "method": str(method),
            "args": list(args or ()),
            "kwargs": dict(kwargs or {}),
        },
    )


class ModuleProxy:
    """一个能力包模块的同步代理（内核里由 ``_ModuleProxy`` 转成 async）。"""

    def __init__(self, name: str) -> None:
        self._name = str(name)

    def __getattr__(self, method: str):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(*args: Any, **kwargs: Any) -> Any:
            return module_call(self._name, method, args, kwargs)

        return call

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<ModuleProxy {self._name!r}>"


class ArtifactsProxy:
    def list(self) -> Any:
        """列出已有 artifact 的元数据（不含正文）。"""
        return _rpc("artifacts.list")

    def get(self, artifact_id: str) -> Any:
        return _rpc("artifacts.get", {"id": artifact_id})

    def summary(self, artifact_id: str) -> Any:
        return _rpc("artifacts.summary", {"id": artifact_id})

    def exists(self, artifact_id: str) -> bool:
        return bool(_rpc("artifacts.exists", {"id": artifact_id}))

    def put(
        self,
        text: str,
        *,
        tool_name: str = "bridge",
        metadata: Mapping[str, Any] | None = None,
    ) -> Any:
        return _rpc(
            "artifacts.put",
            {"text": text, "tool_name": tool_name, "metadata": dict(metadata or {})},
        )

    def put_media(
        self, path: str, *, mime: str = "", cleanup: bool = False
    ) -> Any:
        return _rpc(
            "artifacts.put_media",
            {"path": str(path), "mime": str(mime or ""), "cleanup": bool(cleanup)},
        )


class HarnessProxy:
    def info(self) -> Any:
        return _rpc("harness.info")

    def log(self, level: str, message: str, **fields: Any) -> Any:
        return _rpc(
            "harness.log",
            {"level": level, "message": message, "fields": dict(fields)},
        )

    def emit(self, name: str, data: Mapping[str, Any] | None = None) -> Any:
        return _rpc("harness.emit", {"name": name, "data": dict(data or {})})

    def usage(self) -> Any:
        return _rpc("harness.usage")

    def status(self) -> Any:
        return _rpc("harness.status")


tool = ToolProxy()
vfs = VfsProxy()
artifacts = ArtifactsProxy()
harness = HarnessProxy()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_json(text: str | None) -> Any:
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise BridgeError("bad_request", f"参数不是合法 JSON: {exc}") from exc


def _print(value: Any, *, as_json: bool) -> None:
    if as_json or isinstance(value, (list, dict)):
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        return
    print(value)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="liorium-bridge",
        description="在 execute 启动的进程里调用当前 Agent 的工具 / VFS / artifacts / harness",
    )
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    rpc = sub.add_parser("rpc", help="调用任意桥方法")
    rpc.add_argument("method")
    rpc.add_argument("params", nargs="?", default="{}")

    tool = sub.add_parser("tool", help="工具")
    tool_sub = tool.add_subparsers(dest="tool_command", required=True)
    tool_sub.add_parser("list")
    call = tool_sub.add_parser("call")
    call.add_argument("name")
    call.add_argument("args", nargs="?", default="{}")

    vfs_p = sub.add_parser("vfs", help="VFS（只接受 scheme://）")
    vfs_sub = vfs_p.add_subparsers(dest="vfs_command", required=True)
    for name in ("stat", "exists", "list", "mkdir"):
        item = vfs_sub.add_parser(name)
        item.add_argument("path", nargs="?", default="agent://")
    remove_p = vfs_sub.add_parser("remove")
    remove_p.add_argument("path", nargs="?", default="agent://")
    remove_p.add_argument("--recursive", action="store_true")
    find = vfs_sub.add_parser("find")
    find.add_argument("pattern")
    find.add_argument("path", nargs="?", default="agent://")
    find.add_argument("--include-projected", action="store_true")
    search = vfs_sub.add_parser("search")
    search.add_argument("pattern")
    search.add_argument("path", nargs="?", default="agent://")
    search.add_argument("--max-results", type=int, default=50)
    tree = vfs_sub.add_parser("tree")
    tree.add_argument("path", nargs="?", default="agent://")
    tree.add_argument("--max-depth", type=int, default=3)
    read_text = vfs_sub.add_parser("read-text")
    read_text.add_argument("path")
    read_bytes = vfs_sub.add_parser("read-bytes")
    read_bytes.add_argument("path")
    write_text = vfs_sub.add_parser("write-text")
    write_text.add_argument("path")
    write_text.add_argument("text")
    write_bytes = vfs_sub.add_parser("write-bytes")
    write_bytes.add_argument("path")
    write_bytes.add_argument("base64")
    edit_text = vfs_sub.add_parser("edit-text")
    edit_text.add_argument("path")
    edit_text.add_argument("old")
    edit_text.add_argument("new")

    art = sub.add_parser("artifacts", help="artifact 存储")
    art_sub = art.add_subparsers(dest="artifacts_command", required=True)
    art_sub.add_parser("list")
    for name in ("get", "summary", "exists"):
        item = art_sub.add_parser(name)
        item.add_argument("id")
    put = art_sub.add_parser("put")
    put.add_argument("text")
    put.add_argument("--tool-name", default="bridge")
    put.add_argument("--metadata", default="{}")
    put_media = art_sub.add_parser("put-media")
    put_media.add_argument("path")
    put_media.add_argument("--mime", default="")
    put_media.add_argument("--cleanup", action="store_true")

    harness_p = sub.add_parser("harness", help="Agent 信息 / 事件 / 用量")
    harness_sub = harness_p.add_subparsers(dest="harness_command", required=True)
    harness_sub.add_parser("info")
    harness_sub.add_parser("usage")
    harness_sub.add_parser("status")
    log = harness_sub.add_parser("log")
    log.add_argument("level")
    log.add_argument("message")
    emit = harness_sub.add_parser("emit")
    emit.add_argument("name")
    emit.add_argument("data", nargs="?", default="{}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "rpc":
            result = _rpc(args.method, _load_json(args.params))
            _print(result, as_json=args.json)
        elif args.command == "tool":
            if args.tool_command == "list":
                for item in tool.list():
                    print(f"{item['name']}\t{item.get('description', '')}")
            else:
                _print(tool.call(args.name, _load_json(args.args)), as_json=True)
        elif args.command == "vfs":
            command = args.vfs_command
            if command == "stat":
                _print(vfs.stat(args.path), as_json=True)
            elif command == "exists":
                print(str(vfs.exists(args.path)).lower())
            elif command == "list":
                for item in vfs.list(args.path):
                    print(item["display"])
            elif command == "find":
                for item in vfs.find(
                    args.pattern,
                    args.path,
                    include_projected=args.include_projected,
                ):
                    print(item["display"])
            elif command == "search":
                payload = vfs.search(args.pattern, args.path, max_results=args.max_results)
                hits = payload.get("hits", []) if isinstance(payload, dict) else payload
                for item in hits:
                    print(f"{item['display']}:{item['line']}: {item['text']}")
                if isinstance(payload, dict) and payload.get("truncated"):
                    print(f"[已达到上限 {args.max_results} 条，结果被截断]")
            elif command == "tree":
                for item in vfs.tree(args.path, args.max_depth):
                    print(item["display"])
            elif command == "read-text":
                payload = vfs.read_text(args.path)
                print(payload["text"] if isinstance(payload, dict) else payload)
            elif command == "read-bytes":
                print(
                    base64.b64encode(vfs.read_bytes(args.path)).decode("ascii")
                )
            elif command == "write-text":
                _print(vfs.write_text(args.path, args.text), as_json=args.json)
            elif command == "write-bytes":
                _print(
                    vfs.write_bytes(args.path, base64.b64decode(args.base64)),
                    as_json=args.json,
                )
            elif command == "edit-text":
                _print(
                    vfs.edit_text(args.path, args.old, args.new),
                    as_json=args.json,
                )
            elif command == "mkdir":
                _print(vfs.mkdir(args.path), as_json=args.json)
            elif command == "remove":
                _print(vfs.remove(args.path, recursive=args.recursive), as_json=args.json)
        elif args.command == "artifacts":
            command = args.artifacts_command
            if command == "list":
                for item in artifacts.list():
                    print(
                        f"{item['uri']}\t{item.get('tool_name', '')}\t"
                        f"{item.get('content_type', '')}\t{item.get('size', 0)}"
                    )
            elif command == "get":
                payload = artifacts.get(args.id)
                print(payload.get("content", "") if isinstance(payload, dict) else payload)
            elif command == "summary":
                payload = artifacts.summary(args.id)
                print(payload.get("summary", "") if isinstance(payload, dict) else payload)
            elif command == "exists":
                print(str(artifacts.exists(args.id)).lower())
            elif command == "put":
                print(
                    artifacts.put(
                        args.text,
                        tool_name=args.tool_name,
                        metadata=_load_json(args.metadata),
                    )
                )
            elif command == "put-media":
                _print(
                    artifacts.put_media(
                        args.path, mime=args.mime, cleanup=args.cleanup
                    ),
                    as_json=True,
                )
        elif args.command == "harness":
            command = args.harness_command
            if command == "info":
                _print(harness.info(), as_json=True)
            elif command == "usage":
                _print(harness.usage(), as_json=True)
            elif command == "status":
                _print(harness.status(), as_json=True)
            elif command == "log":
                _print(harness.log(args.level, args.message), as_json=args.json)
            elif command == "emit":
                _print(harness.emit(args.name, _load_json(args.data)), as_json=args.json)
        return 0
    except BridgeError as exc:
        print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
