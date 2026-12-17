"""桥 RPC 的方法实现：tool / vfs / artifacts / harness。

所有方法都在宿主事件循环里执行（服务器线程通过 ``run_coroutine_threadsafe`` 投递）。
VFS 路径只接受 ``scheme://``；裸路径 / ``file://`` 直接报错，避免桥变成任意文件读写口。
"""

from __future__ import annotations

import base64
import binascii
import io
import posixpath
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from liorium.core.errors import (
    HarnessError,
    NodeNotFoundError,
    VfsError,
    VfsReadOnlyError,
)
from liorium.core.types import Binary, Image, Text, content_kind, content_size
from liorium.core_tool.runner.modules import ExecuteModuleError
from liorium.core_tool.runtime import ToolRuntime, vfs_display
from liorium.vfs import VfsNode

from .errors import BridgeError

_MAX_TREE_DEPTH = 20
#: toolMMOutput 单张图片的原始字节上限（base64 后仍可放进 16 MiB RPC）。
MAX_MM_IMAGE_BYTES = 8 * 1024 * 1024

_IMAGE_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def _detect_image_mime(raw: bytes) -> str:
    for magic, mime in _IMAGE_MAGIC:
        if raw.startswith(magic):
            return mime
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _probe_image(raw: bytes) -> dict[str, Any]:
    """校验图片字节并返回尺寸；没有 Pillow 时至少要求可识别的图片签名。"""

    detected = _detect_image_mime(raw)
    if not detected:
        raise BridgeError("bad_request", "图片数据不是支持的 PNG/JPEG/GIF/BMP/WebP")
    try:
        from PIL import Image as PILImage  # noqa: PLC0415 - 可选依赖，用到才导入
    except ImportError:
        return {"mime": detected, "width": None, "height": None}
    try:
        with PILImage.open(io.BytesIO(raw)) as image:
            image.verify()
        with PILImage.open(io.BytesIO(raw)) as image:
            width, height = int(image.width), int(image.height)
    except Exception as exc:  # noqa: BLE001 - 任何解码异常都算坏图
        raise BridgeError("bad_request", f"图片校验失败: {type(exc).__name__}: {exc}") from None
    return {"mime": detected, "width": width, "height": height}


def _decode_image_base64(params: Mapping[str, Any]) -> tuple[bytes, str, dict[str, Any]]:
    """解 base64 / data URL，校验大小、签名、MIME 与实际图片。"""

    encoded = _require_str(params, "image_base64").strip()
    if encoded.startswith("data:"):
        _, separator, encoded = encoded.partition(",")
        if not separator:
            raise BridgeError("bad_request", "图片 data URL 缺少 base64 数据")
    try:
        raw = base64.b64decode("".join(encoded.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BridgeError("bad_request", f"图片 base64 非法: {exc}") from None
    if not raw:
        raise BridgeError("bad_request", "图片数据为空")
    if len(raw) > MAX_MM_IMAGE_BYTES:
        raise BridgeError(
            "bad_request",
            f"图片过大: {len(raw)} bytes，上限 {MAX_MM_IMAGE_BYTES}",
        )
    info = _probe_image(raw)
    requested = str(params.get("mime") or "").strip().lower()
    if requested == "image/jpg":
        requested = "image/jpeg"
    if requested and not requested.startswith("image/"):
        raise BridgeError("bad_request", f"mime 必须是 image/*，收到 {requested!r}")
    if requested and requested != info["mime"]:
        raise BridgeError(
            "bad_request",
            f"mime 与图片实际格式不符: 声明 {requested}，实际 {info['mime']}",
        )
    return raw, str(info["mime"]), info


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {key: _jsonable(item) for key, item in asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def _require_str(params: Mapping[str, Any], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str) or not value:
        raise BridgeError("bad_request", f"参数 {name!r} 需要非空字符串")
    return value


def _require_text(params: Mapping[str, Any], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str):
        raise BridgeError("bad_request", f"参数 {name!r} 需要字符串")
    return value


def _optional_bool(params: Mapping[str, Any], name: str, default: bool = False) -> bool:
    value = params.get(name, default)
    return bool(value)


class BridgeService:
    def __init__(self, runtime: ToolRuntime, harness: Any = None) -> None:
        self._runtime = runtime
        self._harness = harness if harness is not None else runtime.harness
        self._modules = runtime.execute_modules
        self._methods = {
            "tool.list": self.tool_list,
            "tool.call": self.tool_call,
            "execute.modules.names": self.execute_modules_names,
            "execute.module.call": self.execute_module_call,
            "vfs.stat": self.vfs_stat,
            "vfs.exists": self.vfs_exists,
            "vfs.list": self.vfs_list,
            "vfs.find": self.vfs_find,
            "vfs.tree": self.vfs_tree,
            "vfs.read_text": self.vfs_read_text,
            "vfs.read_bytes": self.vfs_read_bytes,
            "vfs.write_text": self.vfs_write_text,
            "vfs.write_bytes": self.vfs_write_bytes,
            "vfs.edit_text": self.vfs_edit_text,
            "vfs.mkdir": self.vfs_mkdir,
            "vfs.remove": self.vfs_remove,
            "artifacts.get": self.artifacts_get,
            "artifacts.summary": self.artifacts_summary,
            "artifacts.exists": self.artifacts_exists,
            "artifacts.put": self.artifacts_put,
            "artifacts.put_image": self.artifacts_put_image,
            "harness.info": self.harness_info,
            "harness.log": self.harness_log,
            "harness.emit": self.harness_emit,
            "harness.usage": self.harness_usage,
            "harness.status": self.harness_status,
        }

    async def dispatch(self, method: str, params: Mapping[str, Any] | None) -> Any:
        handler = self._methods.get(str(method or ""))
        if handler is None:
            raise BridgeError("method_not_found", f"未知方法: {method!r}")
        payload = dict(params or {})
        try:
            result = await handler(payload)
        except BridgeError:
            raise
        except HarnessError as exc:
            raise BridgeError("harness_error", str(exc)) from exc
        except NodeNotFoundError as exc:
            raise BridgeError("not_found", str(exc)) from exc
        except VfsReadOnlyError as exc:
            raise BridgeError("readonly", str(exc)) from exc
        except VfsError as exc:
            raise BridgeError("vfs_error", str(exc)) from exc
        except FileNotFoundError as exc:
            raise BridgeError("not_found", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 桥不能把内部栈泄给子进程
            raise BridgeError(
                "internal_error", f"{type(exc).__name__}: {exc}"
            ) from exc
        return _jsonable(result)

    # ------------------------------------------------------------------
    # 路径
    # ------------------------------------------------------------------

    def _resolve(self, params: Mapping[str, Any]) -> Any:
        raw = _require_str(params, "path")
        resolved = self._runtime.resolve_path(raw)
        if not resolved.is_vfs:
            raise BridgeError(
                "bad_request",
                f"VFS 路径必须带 scheme://（收到 {raw!r}）；真实文件用 execute / Shell 工具",
            )
        return resolved

    def _display(self, resolved: Any, path: str) -> str:
        return vfs_display(path, resolved.scheme)

    def _node_view(self, resolved: Any, path: str, node: VfsNode) -> dict[str, Any]:
        readonly = False
        try:
            found = self._runtime.vfs.resolve(path)
            readonly = bool(found.readonly or not found.node.writable)
        except VfsError:
            pass
        content = node.content
        return {
            "path": path,
            "display": self._display(resolved, path),
            "name": node.name,
            "kind": "dir" if node.is_directory else content_kind(content) if content else "none",
            "size": content_size(content) if content is not None else 0,
            "writable": bool(node.writable and not readonly),
            "readonly": bool(node.readonly or readonly),
            "description": node.description,
        }

    @staticmethod
    def _join(base: str, name: str) -> str:
        return posixpath.join(base.rstrip("/") or "/", name)

    # ------------------------------------------------------------------
    # execute 模块代理（2026-12-04）
    # ------------------------------------------------------------------

    def _require_modules(self) -> Any:
        if self._modules is None:
            raise BridgeError(
                "modules_unavailable",
                "当前 ToolRuntime 没有 execute 模块注册表（能力包未装配）",
            )
        return self._modules

    async def execute_modules_names(self, params: Mapping[str, Any]) -> Any:
        del params
        return self._require_modules().names()

    async def execute_module_call(self, params: Mapping[str, Any]) -> Any:
        name = _require_str(params, "module")
        method = _require_str(params, "method")
        args = params.get("args") or []
        kwargs = params.get("kwargs") or {}
        if not isinstance(args, (list, tuple)):
            raise BridgeError("bad_request", "execute.module.call 的 args 必须是数组")
        if not isinstance(kwargs, Mapping):
            raise BridgeError("bad_request", "execute.module.call 的 kwargs 必须是对象")
        try:
            return await self._require_modules().call(name, method, list(args), dict(kwargs))
        except ExecuteModuleError as exc:
            raise BridgeError("module_error", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 模块自己的异常也要变成可读错误帧
            raise BridgeError(
                "module_error", f"{type(exc).__name__}: {exc}"
            ) from exc

    # ------------------------------------------------------------------
    # tool
    # ------------------------------------------------------------------

    def _require_harness(self) -> Any:
        if self._harness is None:
            raise BridgeError("harness_unavailable", "当前 ToolRuntime 没有 harness 端口")
        return self._harness

    async def tool_list(self, params: Mapping[str, Any]) -> Any:
        del params
        return list(self._require_harness().list_tools())

    async def tool_call(self, params: Mapping[str, Any]) -> Any:
        name = _require_str(params, "name")
        args = params.get("args") or {}
        if not isinstance(args, Mapping):
            raise BridgeError("bad_request", "tool.call 的 args 必须是对象")
        if name in ("execute", "job"):
            raise BridgeError(
                "recursion_forbidden",
                f"不允许从被执行的代码递归调用 {name}",
            )
        return await self._require_harness().invoke_tool(name, args)

    # ------------------------------------------------------------------
    # vfs
    # ------------------------------------------------------------------

    async def vfs_stat(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        node = await self._runtime.vfs.stat(resolved.path)
        return None if node is None else self._node_view(resolved, resolved.path, node)

    async def vfs_exists(self, params: Mapping[str, Any]) -> bool:
        resolved = self._resolve(params)
        try:
            return await self._runtime.vfs.stat(resolved.path) is not None
        except NodeNotFoundError:
            return False

    async def vfs_list(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        children = await self._runtime.vfs.list(resolved.path)
        return [
            self._node_view(resolved, self._join(resolved.path, child.name), child)
            for child in children
        ]

    async def vfs_find(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        pattern = _require_str(params, "pattern")
        include_projected = _optional_bool(params, "include_projected")
        paths = await self._runtime.vfs.find(
            pattern, root=resolved.path, include_projected=include_projected
        )
        return [
            {
                "path": path,
                "display": self._display(resolved, path),
                "name": posixpath.basename(path),
            }
            for path in paths
        ]

    async def vfs_tree(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        try:
            max_depth = int(params.get("max_depth", 3))
        except (TypeError, ValueError) as exc:
            raise BridgeError("bad_request", "max_depth 必须是整数") from exc
        max_depth = max(1, min(max_depth, _MAX_TREE_DEPTH))
        base = resolved.path.rstrip("/") or "/"
        out: list[dict[str, Any]] = []
        for path, node in await self._runtime.vfs.walk(resolved.path):
            relative = path[len(base) :].lstrip("/")
            depth = 0 if not relative else relative.count("/") + 1
            if depth > max_depth:
                continue
            out.append(
                {
                    "path": path,
                    "display": self._display(resolved, path),
                    "name": node.name,
                    "kind": "dir" if node.is_directory else "file",
                    "depth": depth,
                }
            )
        return out

    async def vfs_read_text(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        text = await self._runtime.vfs_read_text(resolved.path)
        if text is None:
            raise BridgeError("not_text", f"{resolved.display} 不是文本节点")
        return {"path": resolved.path, "display": resolved.display, "text": text}

    async def vfs_read_bytes(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        content = await self._runtime.vfs.read(resolved.path)
        if content is None:
            raise BridgeError("not_text", f"{resolved.display} 是目录")
        if isinstance(content, Text):
            raw = content.text.encode("utf-8")
            kind = "text"
        elif isinstance(content, (Image, Binary)):
            raw = content.data
            kind = content_kind(content)
        else:  # pragma: no cover - 内容模型已封闭
            raise BridgeError("not_text", f"{resolved.display} 的内容类型不支持")
        return {
            "path": resolved.path,
            "display": resolved.display,
            "kind": kind,
            "size": len(raw),
            "base64": base64.b64encode(raw).decode("ascii"),
        }

    async def vfs_write_text(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        text = _require_text(params, "text")
        ack = await self._runtime.vfs_write_text(resolved.path, text)
        return {"path": resolved.path, "display": resolved.display, "ack": ack}

    async def vfs_write_bytes(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        encoded = _require_text(params, "base64")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception as exc:
            raise BridgeError("bad_request", f"base64 解码失败: {exc}") from exc
        await self._runtime.vfs.write(
            resolved.path, Binary(raw, "application/octet-stream")
        )
        return {"path": resolved.path, "display": resolved.display}

    async def vfs_edit_text(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        old = _require_str(params, "old")
        new = _require_text(params, "new")
        ack = await self._runtime.vfs_edit_text(resolved.path, old, new)
        return {"path": resolved.path, "display": resolved.display, "ack": ack}

    async def vfs_mkdir(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        node = await self._runtime.vfs.mkdir(resolved.path)
        return self._node_view(resolved, resolved.path, node)

    async def vfs_remove(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        ok, message = await self._runtime.vfs.remove(
            resolved.path, recursive=_optional_bool(params, "recursive")
        )
        return {
            "path": resolved.path,
            "display": resolved.display,
            "removed": ok,
            "message": message,
        }

    # ------------------------------------------------------------------
    # artifacts
    # ------------------------------------------------------------------

    def _artifact_id(self, params: Mapping[str, Any]) -> str:
        return _require_str(params, "id")

    async def artifacts_get(self, params: Mapping[str, Any]) -> Any:
        artifact_id = self._artifact_id(params)
        artifact = self._runtime.artifacts.get(artifact_id)
        if artifact is None:
            raise BridgeError("artifact_not_found", f"找不到 artifact: {artifact_id}")
        if isinstance(artifact, str):
            return {"id": artifact_id, "content": artifact, "content_type": "text"}
        return {
            "id": getattr(artifact, "output_id", artifact_id),
            "content": getattr(artifact, "content", ""),
            "tool_name": getattr(artifact, "tool_name", ""),
            "content_type": getattr(artifact, "content_type", "text"),
            "metadata": _jsonable(getattr(artifact, "metadata", {})),
            "image_count": len(getattr(artifact, "images", []) or []),
        }

    async def artifacts_summary(self, params: Mapping[str, Any]) -> Any:
        artifact_id = self._artifact_id(params)
        return {
            "id": artifact_id,
            "summary": self._runtime.artifacts.summary(artifact_id),
            "exists": bool(self._runtime.artifacts.exists(artifact_id)),
        }

    async def artifacts_exists(self, params: Mapping[str, Any]) -> bool:
        return bool(self._runtime.artifacts.exists(self._artifact_id(params)))

    async def artifacts_put(self, params: Mapping[str, Any]) -> Any:
        text = _require_text(params, "text")
        metadata = params.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            raise BridgeError("bad_request", "artifacts.put 的 metadata 必须是对象")
        artifact_id = self._runtime.artifacts.put(
            text,
            tool_name=str(params.get("tool_name") or "bridge"),
            metadata=dict(metadata),
        )
        return {"id": artifact_id}

    async def artifacts_put_image(self, params: Mapping[str, Any]) -> Any:
        """校验并保存一张图片；返回 ``artifact://`` 引用而不是原始字节。"""

        raw, mime, info = _decode_image_base64(params)
        artifact_id = self._runtime.artifacts.put_multimodal(
            {
                "text": "",
                "images": [{"data": raw, "mime": mime}],
                "meta": {
                    "width": info["width"],
                    "height": info["height"],
                    "bytes": len(raw),
                },
            },
            tool_name=str(params.get("tool_name") or "execute"),
        )
        return {
            "id": artifact_id,
            "uri": f"artifact://{artifact_id}",
            "mime": mime,
            "bytes": len(raw),
            "width": info["width"],
            "height": info["height"],
        }

    # ------------------------------------------------------------------
    # harness
    # ------------------------------------------------------------------

    async def harness_info(self, params: Mapping[str, Any]) -> Any:
        del params
        return self._require_harness().info()

    async def harness_log(self, params: Mapping[str, Any]) -> Any:
        level = str(params.get("level") or "info")
        message = _require_str(params, "message")
        fields = params.get("fields") or {}
        if not isinstance(fields, Mapping):
            raise BridgeError("bad_request", "harness.log 的 fields 必须是对象")
        self._require_harness().log(level, message, **dict(fields))
        return {"ok": True}

    async def harness_emit(self, params: Mapping[str, Any]) -> Any:
        name = _require_str(params, "name")
        data = params.get("data") or {}
        if not isinstance(data, Mapping):
            raise BridgeError("bad_request", "harness.emit 的 data 必须是对象")
        self._require_harness().emit(name, dict(data))
        return {"ok": True}

    async def harness_usage(self, params: Mapping[str, Any]) -> Any:
        del params
        return await self._require_harness().usage()

    async def harness_status(self, params: Mapping[str, Any]) -> Any:
        del params
        return self._require_harness().status()


__all__ = ["BridgeService"]
