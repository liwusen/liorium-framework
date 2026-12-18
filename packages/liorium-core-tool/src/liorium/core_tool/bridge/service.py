"""桥 RPC 的方法实现：tool / vfs / artifacts / harness。

所有方法都在宿主事件循环里执行（服务器线程通过 ``run_coroutine_threadsafe`` 投递）。
VFS 路径只接受 ``scheme://``；裸路径 / ``file://`` 直接报错，避免桥变成任意文件读写口。
"""

from __future__ import annotations

import base64
import io
import posixpath
import re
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
from liorium.core.media import (
    detect_media_mime,
    detect_signature,
    extension_mime,
    media_kind_for_mime,
    media_limit,
    normalize_mime,
)
from liorium.core.types import Audio, Binary, Image, Text, Video, content_kind, content_size
from liorium.core_tool.runner.modules import ExecuteModuleError
from liorium.core_tool.runtime import ToolRuntime, vfs_display
from liorium.core_tool.search import collect_vfs_hits
from liorium.vfs import VfsNode

from .errors import BridgeError

_MAX_TREE_DEPTH = 20


def _validate_image_bytes(raw: bytes) -> dict[str, Any]:
    """校验图片字节（签名 + Pillow 可解码）；返回尺寸信息。"""
    detected = detect_media_mime(raw)
    if detected == "image/svg+xml":
        raise BridgeError("bad_request", "图片数据不支持 SVG（需要光栅图片）")
    if detected is None or not detected.startswith("image/"):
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


def _extension_compatible(path: Path, declared_mime: str) -> bool:
    ext_mime = extension_mime(path)
    if ext_mime is None:
        return True
    if ext_mime == declared_mime:
        return True
    # .webm 可承载视频或音频 WebM；.ogg/.opus 同属 Ogg 容器。
    if {ext_mime, declared_mime} <= {"video/webm", "audio/webm"}:
        return True
    if {ext_mime, declared_mime} <= {"audio/ogg", "audio/opus"}:
        return True
    return False


def _inspect_media_path(path: Path, mime: str) -> dict[str, Any]:
    """校验普通文件、MIME / 后缀 / 签名 / 大小；返回 kind/mime/bytes 等信息。"""
    if not path.is_absolute():
        raise BridgeError("bad_request", f"媒体路径必须是绝对路径: {path}")
    try:
        if path.is_symlink() or not path.is_file():
            raise BridgeError("bad_request", f"媒体路径不是普通文件: {path}")
        size = path.stat().st_size
    except OSError as exc:
        raise BridgeError("bad_request", f"媒体文件不可读: {path}（{exc}）") from None
    if size <= 0:
        raise BridgeError("bad_request", f"媒体文件为空: {path}")

    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError as exc:
        raise BridgeError("bad_request", f"媒体文件不可读: {path}（{exc}）") from None

    declared = normalize_mime(mime)
    if declared:
        kind = media_kind_for_mime(declared)
        if kind is None:
            raise BridgeError(
                "bad_request", f"mime 必须是 image/* / video/* / audio/*，收到 {mime!r}"
            )
        if not _extension_compatible(path, declared):
            raise BridgeError(
                "bad_request",
                f"mime 与文件扩展名不符: 声明 {declared}，后缀 {path.suffix}",
            )
    else:
        detected = detect_media_mime(head)
        if detected is None:
            raise BridgeError("bad_request", "无法识别媒体类型；音频/视频必须显式提供 mime")
        kind = media_kind_for_mime(detected)
        if kind is None:
            raise BridgeError("bad_request", "无法识别媒体类型；音频/视频必须显式提供 mime")
        if kind != "image":
            raise BridgeError("bad_request", "音频/视频必须显式提供 mime")
        declared = detected

    assert kind is not None
    limit = media_limit(kind)
    if size > limit:
        raise BridgeError(
            "bad_request",
            f"{kind} 过大: {size} bytes，上限 {limit}",
        )

    info: dict[str, Any] = {"kind": kind, "mime": declared, "bytes": size}
    if kind == "image":
        if not _extension_compatible(path, declared):
            raise BridgeError(
                "bad_request",
                f"mime 与文件扩展名不符: 声明 {declared}，后缀 {path.suffix}",
            )
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise BridgeError("bad_request", f"媒体文件不可读: {path}（{exc}）") from None
        if detect_signature(head, declared) is None:
            raise BridgeError(
                "bad_request",
                f"文件头签名与 MIME 不符或无法识别: 声明 {declared}",
            )
        checked = _validate_image_bytes(raw)
        if normalize_mime(checked["mime"]) != declared:
            raise BridgeError(
                "bad_request",
                f"mime 与图片实际格式不符: 声明 {declared}，实际 {checked['mime']}",
            )
        info["width"] = checked.get("width")
        info["height"] = checked.get("height")
        info["mime"] = declared
        return info

    if detect_signature(head, declared) is None:
        raise BridgeError(
            "bad_request",
            f"文件头签名与 MIME 不符或无法识别: 声明 {declared}",
        )
    return info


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
    def __init__(
        self,
        runtime: ToolRuntime,
        harness: Any = None,
        *,
        staging_dir: Path | None = None,
    ) -> None:
        self._runtime = runtime
        self._harness = harness if harness is not None else runtime.harness
        self._modules = runtime.execute_modules
        self._staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._methods = {
            "tool.list": self.tool_list,
            "tool.call": self.tool_call,
            "execute.modules.names": self.execute_modules_names,
            "execute.module.call": self.execute_module_call,
            "vfs.stat": self.vfs_stat,
            "vfs.exists": self.vfs_exists,
            "vfs.list": self.vfs_list,
            "vfs.find": self.vfs_find,
            "vfs.search": self.vfs_search,
            "vfs.tree": self.vfs_tree,
            "vfs.read_text": self.vfs_read_text,
            "vfs.read_bytes": self.vfs_read_bytes,
            "vfs.write_text": self.vfs_write_text,
            "vfs.write_bytes": self.vfs_write_bytes,
            "vfs.edit_text": self.vfs_edit_text,
            "vfs.mkdir": self.vfs_mkdir,
            "vfs.remove": self.vfs_remove,
            "artifacts.get": self.artifacts_get,
            "artifacts.list": self.artifacts_list,
            "artifacts.summary": self.artifacts_summary,
            "artifacts.exists": self.artifacts_exists,
            "artifacts.put": self.artifacts_put,
            "artifacts.put_media": self.artifacts_put_media,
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

    @staticmethod
    def _node_kind(node: VfsNode) -> str:
        if node.is_directory:
            return "dir"
        if node.content is not None:
            return content_kind(node.content)
        meta_kind = str(node.meta.get("kind") or node.meta.get("content_type") or "").strip().lower()
        if meta_kind in ("text", "image", "video", "audio", "binary", "multimodal"):
            return meta_kind
        # provider 节点不在这里 eager 求值（可能读盘/读库）；至少不谎报 none。
        return "file" if node.provider is not None else "none"

    def _node_view(self, resolved: Any, path: str, node: VfsNode) -> dict[str, Any]:
        readonly = False
        try:
            found = self._runtime.vfs.resolve(path)
            readonly = bool(found.readonly or not found.node.writable)
        except VfsError:
            pass
        content = node.content
        size = content_size(content) if content is not None else int(node.meta.get("size") or 0)
        return {
            "path": path,
            "display": self._display(resolved, path),
            "name": node.name,
            "kind": self._node_kind(node),
            "size": size,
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

    async def vfs_search(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        pattern = _require_str(params, "pattern")
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise BridgeError("bad_request", f"正则表达式错误: {exc}") from exc
        try:
            limit = int(params.get("max_results", 50) or 50)
        except (TypeError, ValueError) as exc:
            raise BridgeError("bad_request", "max_results 必须是整数") from exc
        limit = max(1, min(limit, 1000))
        records = await collect_vfs_hits(self._runtime, regex, resolved, limit)
        out = [
            {
                "path": vfs_path,
                "display": self._display(resolved, vfs_path),
                "line": line_no,
                "text": line,
            }
            for vfs_path, line_no, line in records[:limit]
        ]
        return {
            "hits": out,
            "truncated": len(records) > limit,
            "pattern": pattern,
            "root": resolved.display,
        }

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
                    "kind": self._node_kind(node),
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
        elif isinstance(content, (Image, Video, Audio, Binary)):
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
        self._runtime.ensure_mounted_vfs_scheme(resolved)
        text = _require_text(params, "text")
        ack = await self._runtime.vfs_write_text(resolved.path, text)
        return {"path": resolved.path, "display": resolved.display, "ack": ack}

    async def vfs_write_bytes(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        self._runtime.ensure_mounted_vfs_scheme(resolved)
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
        self._runtime.ensure_mounted_vfs_scheme(resolved)
        old = _require_str(params, "old")
        new = _require_text(params, "new")
        ack = await self._runtime.vfs_edit_text(resolved.path, old, new)
        return {"path": resolved.path, "display": resolved.display, "ack": ack}

    async def vfs_mkdir(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        self._runtime.ensure_mounted_vfs_scheme(resolved)
        node = await self._runtime.vfs.mkdir(resolved.path)
        return self._node_view(resolved, resolved.path, node)

    async def vfs_remove(self, params: Mapping[str, Any]) -> Any:
        resolved = self._resolve(params)
        self._runtime.ensure_mounted_vfs_scheme(resolved)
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

    async def artifacts_list(self, params: Mapping[str, Any]) -> Any:
        del params
        store = self._runtime.artifacts
        list_ids = getattr(store, "list_ids", None)
        ids: list[str]
        if callable(list_ids):
            ids = [str(item) for item in list_ids()]
        else:
            # 协议没有强制 list_ids；有 /artifacts 挂载时退回 VFS 列举。
            try:
                nodes = await self._runtime.vfs.list("/artifacts")
            except VfsError:
                nodes = []
            ids = [node.name for node in nodes]
        out: list[dict[str, Any]] = []
        for artifact_id in ids:
            artifact = store.get(artifact_id)
            if artifact is None:
                continue
            if isinstance(artifact, str):
                out.append(
                    {
                        "id": artifact_id,
                        "uri": f"artifact://{artifact_id}",
                        "tool_name": "",
                        "content_type": "text",
                        "media_count": 0,
                        "size": len(artifact),
                    }
                )
                continue
            media_items = list(getattr(artifact, "media", []) or [])
            out.append(
                {
                    "id": getattr(artifact, "output_id", artifact_id),
                    "uri": f"artifact://{getattr(artifact, 'output_id', artifact_id)}",
                    "tool_name": str(getattr(artifact, "tool_name", "") or ""),
                    "content_type": str(getattr(artifact, "content_type", "text") or "text"),
                    "media_count": len(media_items),
                    "size": int(getattr(artifact, "size", 0) or 0),
                }
            )
        return out

    async def artifacts_get(self, params: Mapping[str, Any]) -> Any:
        artifact_id = self._artifact_id(params)
        artifact = self._runtime.artifacts.get(artifact_id)
        if artifact is None:
            raise BridgeError("artifact_not_found", f"找不到 artifact: {artifact_id}")
        if isinstance(artifact, str):
            return {"id": artifact_id, "content": artifact, "content_type": "text"}
        media_items = list(getattr(artifact, "media", []) or [])
        media_meta = [
            {
                "kind": str(item.get("kind") or "image"),
                "mime": str(item.get("mime") or ""),
                "bytes": int(item.get("bytes") or 0),
            }
            for item in media_items
            if isinstance(item, Mapping)
        ]
        return {
            "id": getattr(artifact, "output_id", artifact_id),
            "content": getattr(artifact, "content", ""),
            "tool_name": getattr(artifact, "tool_name", ""),
            "content_type": getattr(artifact, "content_type", "text"),
            "metadata": _jsonable(getattr(artifact, "metadata", {})),
            "media": media_meta,
            "media_count": len(media_meta),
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

    def _staging_allows_cleanup(self, path: Path) -> bool:
        if self._staging_dir is None:
            return False
        try:
            root = self._staging_dir.resolve()
            target = path.resolve()
            target.relative_to(root)
        except (OSError, ValueError):
            return False
        return target.parent == root or root in target.parents

    async def artifacts_put_media(self, params: Mapping[str, Any]) -> Any:
        """校验并保存一份媒体；RPC 只传路径，不传字节。"""
        raw_path = _require_str(params, "path")
        mime_param = params.get("mime", "")
        if not isinstance(mime_param, str):
            raise BridgeError("bad_request", "参数 'mime' 需要字符串")
        cleanup = _optional_bool(params, "cleanup")
        path = Path(raw_path)
        if not path.is_absolute():
            raise BridgeError("bad_request", f"媒体路径必须是绝对路径: {raw_path}")
        if cleanup and not self._staging_allows_cleanup(path):
            raise BridgeError(
                "bad_request",
                "cleanup=True 只允许删除 LIORIUM_BRIDGE_STAGING 内的暂存文件",
            )
        try:
            info = _inspect_media_path(path, mime_param)
            meta: dict[str, Any] = {}
            if info.get("width") is not None:
                meta["width"] = info["width"]
            if info.get("height") is not None:
                meta["height"] = info["height"]
            artifact_id = self._runtime.artifacts.put_media(
                info["kind"],
                path=str(path),
                mime=str(info["mime"]),
                tool_name=str(params.get("tool_name") or "execute"),
                meta=meta,
            )
        finally:
            if cleanup and self._staging_allows_cleanup(path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        return {
            "id": artifact_id,
            "uri": f"artifact://{artifact_id}",
            "kind": info["kind"],
            "mime": info["mime"],
            "bytes": info["bytes"],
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
