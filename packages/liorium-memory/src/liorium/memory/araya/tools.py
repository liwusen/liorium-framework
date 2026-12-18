"""Araya 内部维护工具集。

工具只交给维护循环的模型（``araya_*``），不进入 ``MemoryRealm.tools()``。
所有工具返回 JSON 字符串；可恢复错误返回 ``{"status":"error","error":"..."}``，
让模型重读后决定下一步。写操作统一记录到 ``ArayaToolContext.operations``。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, TYPE_CHECKING

from ..graph import FROM_EDGE
from ..store import normalize_memory_path, path_id

if TYPE_CHECKING:  # pragma: no cover - 仅类型
    from ..realm import MemoryRealm

MAX_TEXT_CHARS = 20_000
MAX_LIST_ITEMS = 100
MAX_OPERATIONS = 1_000


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _error(exc: Exception) -> str:
    return _dump({"status": "error", "error": str(exc)})


def _normalize_artifact_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("artifact_id 必须是字符串")
    raw = value.strip()
    if not raw:
        raise ValueError("artifact_id 不能为空")
    for prefix in ("artifacts://", "artifact://"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    if "://" in raw:
        raise ValueError(f"不支持的 artifact 引用: {value!r}")
    ident = raw.strip().strip("/")
    if not ident:
        raise ValueError("artifact_id 不能为空")
    return ident


def _require_line_number(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数（1-indexed，支持负数）")
    return value


def _select_artifact_lines(
    content: str,
    begin_line: int,
    end_line: int,
) -> tuple[str, int, int, int]:
    """按 ``read`` 行选择器语义选行并返回 ``(text, total, begin, end)``。"""
    if not content:
        return "", 0, 0, 0
    lines = content.split("\n")
    total = len(lines)

    def resolve(line_no: int) -> int:
        if line_no < 0:
            return total + line_no + 1
        return line_no

    first = max(1, resolve(begin_line))
    last = max(1, resolve(end_line))
    if first > last:
        first, last = last, first
    first = min(first, total)
    last = min(last, total)
    return "\n".join(lines[first - 1 : last]), total, first, last


def _safe_metadata(value: Any) -> Any:
    """JSON 安全的元数据副本；二进制 / 媒体本体绝不进工具结果。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name.lower() in {"base64", "data", "images", "videos", "audios"}:
                continue
            out[name] = _safe_metadata(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_safe_metadata(item) for item in value[:50]]
    return str(value)


def _artifact_fields(artifact: Any) -> tuple[str, str, list[Any], dict[str, Any]]:
    if isinstance(artifact, Mapping):
        content = artifact.get("content", "")
        content_type = str(artifact.get("content_type") or "text")
        media = artifact.get("media") or []
        if not media:
            media = artifact.get("images") or []
        metadata = artifact.get("metadata") or {}
    elif isinstance(artifact, str):
        content, content_type, media, metadata = artifact, "text", [], {}
    else:
        content = getattr(artifact, "content", "")
        content_type = str(getattr(artifact, "content_type", None) or "text")
        media = getattr(artifact, "media", None) or []
        metadata = getattr(artifact, "metadata", None) or {}
    text = content if isinstance(content, str) else ("" if content is None else str(content))
    if not isinstance(media, list):
        media = list(media) if isinstance(media, tuple) else []
    if not isinstance(metadata, Mapping):
        metadata = {}
    return text, content_type, media, dict(metadata)


def _serialize_tools(tools: list[Any], lock: asyncio.Lock) -> list[Any]:
    """同一轮维护的工具共用一把锁；LioriumAgent 并行调用工具时保持顺序语义。"""
    for tool in tools:
        coroutine = getattr(tool, "coroutine", None)
        if coroutine is None:
            continue

        @wraps(coroutine)
        async def _locked(*args: Any, __coroutine: Any = coroutine, **kwargs: Any) -> Any:
            async with lock:
                return await __coroutine(*args, **kwargs)

        try:
            tool.coroutine = _locked
        except Exception:  # noqa: BLE001 - 无法改写的工具保持原样；调用方仍可串行
            pass
    return tools


def _split_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _parse_properties(value: Any) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return dict(value)
    parsed = json.loads(str(value))
    if not isinstance(parsed, dict):
        raise ValueError("properties 必须是 JSON 对象")
    return parsed


def _parse_refs(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("kb_refs 必须是路径列表")
        return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in text.split(",") if part.strip()]


def is_araya_path(path: Any) -> bool:
    """是否 Araya 自身产物（``/araya`` 及子树）；这些路径不参与变更判定 / 不建索引。"""
    raw = str(path or "").replace("\\", "/").strip()
    if not raw:
        return False
    try:
        norm = normalize_memory_path(raw)
    except ValueError:
        norm = raw
    return norm == "/araya" or norm.startswith("/araya/")


def _clamp_limit(value: Any, *, default: int = 50, maximum: int = 500) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(maximum, number))


def _clamp_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def query_changes(
    store: Any,
    *,
    since_ts: float,
    scope: str = "/",
    tags: Any = "",
    include_entities: bool = False,
    limit: int = 50,
    offset: int = 0,
    exclude_araya: bool = True,
    maximum: int = 500,
) -> dict[str, Any]:
    """公共变更查询：过滤 /araya 产物、分页并标记 ``truncated``。"""
    since = float(since_ts)
    scope_norm = normalize_memory_path(scope or "/")
    page_limit = _clamp_limit(limit, default=50, maximum=maximum)
    start = _clamp_offset(offset)
    items = store.changed_nodes(
        since,
        scope=scope_norm,
        tags=_split_tags(tags),
        include_entities=bool(include_entities),
        limit=None,
    )
    if exclude_araya and not (scope_norm == "/araya" or scope_norm.startswith("/araya/")):
        items = [item for item in items if not is_araya_path(item.get("path"))]
    page = items[start : start + page_limit]
    return {
        "since_ts": since,
        "count": len(page),
        "truncated": start + page_limit < len(items),
        "items": page,
    }


@dataclass
class ArayaToolContext:
    """一次维护循环的工具共享上下文。"""

    realm: "MemoryRealm"
    run_id: str
    window_start: float
    scan_ts: float
    last_successful_ts: float = 0.0
    operations: list[dict[str, Any]] = field(default_factory=list)
    artifacts: Any = None
    _tool_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def store(self) -> Any:
        store = self.realm.store
        if store is None:
            raise RuntimeError("MemoryRealm 没有启动，记忆 store 不可用")
        return store

    @property
    def graph(self) -> Any:
        return self.realm.graph

    def record(self, op: str, **details: Any) -> None:
        if len(self.operations) >= MAX_OPERATIONS:
            return
        item: dict[str, Any] = {"op": op}
        item.update({key: value for key, value in details.items() if value is not None})
        self.operations.append(item)


def _after_mutation(
    ctx: ArayaToolContext,
    path: str,
    *,
    indexed: bool,
) -> None:
    """维护写入后的既有管线通知（复用 realm 的索引 / 抽取，不另起一套）。"""
    realm = ctx.realm
    store = ctx.store
    try:
        realm._revision = store.revision()  # noqa: SLF001 - 同包维护路径
    except Exception:  # noqa: BLE001 - 修订刷新失败不影响已提交写入
        pass
    notify = getattr(realm, "_notify_indexer", None)
    if indexed and callable(notify):
        notify()
    schedule = getattr(realm, "_schedule_extraction", None)
    if indexed and callable(schedule):
        schedule(path)


def build_araya_tools(ctx: ArayaToolContext) -> list[Any]:
    """构造 Araya 内部工具集；返回的 LangChain 工具不进入 realm 的工具表。"""
    from langchain_core.tools import tool

    @tool("araya_time")
    async def araya_time() -> str:
        """返回本轮维护时间窗口与上次成功维护时间。"""
        import time as _time

        return _dump(
            {
                "status": "ok",
                "run_id": ctx.run_id,
                "now": _time.time(),
                "window_start": ctx.window_start,
                "scan_ts": ctx.scan_ts,
                "last_successful_ts": ctx.last_successful_ts,
            }
        )

    @tool("araya_changed_nodes")
    async def araya_changed_nodes(
        since_ts: float | None = None,
        scope: str = "/",
        tags: str = "",
        include_entities: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """按时间列出变更的记忆节点（默认从本轮 window_start 起，排除 /araya 产物）。

        Args:
            since_ts: 起始时间（epoch 秒）；省略用本轮 window_start。
            scope: 限定目录路径，默认整个记忆库。
            tags: 逗号分隔的标签过滤（需同时具备）。
            include_entities: 是否包含实体节点。
            limit: 本页条数（1-200）。
            offset: 跳过多少条。
        """
        try:
            since = ctx.window_start if since_ts is None else float(since_ts)
            result = await asyncio.to_thread(
                query_changes,
                ctx.store,
                since_ts=since,
                scope=scope or "/",
                tags=tags,
                include_entities=include_entities,
                limit=_clamp_limit(limit, default=50, maximum=200),
                offset=offset,
                exclude_araya=True,
                maximum=200,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)
        return _dump({"status": "ok", **result})

    @tool("araya_list_tree")
    async def araya_list_tree(path: str = "/", limit: int = 50, offset: int = 0) -> str:
        """分页列出记忆库目录一层（名字、路径、类型、说明、标签）。"""
        try:
            page_limit = _clamp_limit(limit, default=50, maximum=MAX_LIST_ITEMS)
            start = _clamp_offset(offset)
            nodes, total = await asyncio.to_thread(
                ctx.realm.list_dir, path or "/", limit=page_limit, offset=start
            )
            items = [
                {
                    "name": node.name,
                    "path": node.path,
                    "kind": node.kind,
                    "description": node.description,
                    "updated_at": node.updated_at,
                    "tags": list(node.tags),
                    "chunk_count": node.chunk_count,
                    "content_type": str(getattr(node, "content_type", "") or ""),
                }
                for node in nodes
            ]
            return _dump(
                {
                    "status": "ok",
                    "path": path or "/",
                    "total": total,
                    "offset": start,
                    "returned": len(items),
                    "truncated": start + len(items) < total,
                    "items": items,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_read_file")
    async def araya_read_file(path: str) -> str:
        """读取一条记忆文件正文；图片 / 音频 / 视频返回 ``memories://`` 引用，不内联二进制。"""
        try:
            norm = normalize_memory_path(path)
            entry = await asyncio.to_thread(ctx.store.read, norm)
            mime = str(entry.content_type or "").strip().lower().partition(";")[0]
            if mime.startswith(("image/", "audio/", "video/")):
                data = entry.data if entry.data is not None else (
                    entry.text.encode("utf-8") if entry.text is not None else b""
                )
                if mime.startswith("image/"):
                    label, field_name = "记忆图片", "image_refs"
                elif mime.startswith("audio/"):
                    label, field_name = "记忆音频", "audio_refs"
                else:
                    label, field_name = "记忆视频", "video_refs"
                ref = f"memories://{norm.lstrip('/')}"
                description = str(entry.description or "").strip()
                text = f"{label}: {norm}"
                if description:
                    text += f"\n描述: {description}"
                text += f" ({len(data)} bytes)"
                return _dump(
                    {
                        "kind": "multimodal_tool_result",
                        "text": text,
                        field_name: [ref],
                        "path": entry.path,
                        "content_type": entry.content_type,
                        "description": entry.description,
                        "bytes": len(data),
                    }
                )

            if entry.text is not None and (
                not mime or mime.startswith("text/")
            ):
                payload: dict[str, Any] = {
                    "status": "ok",
                    "path": entry.path,
                    "description": entry.description,
                    "updated_at": entry.updated_at,
                    "tags": list(entry.tags),
                    "content_type": entry.content_type,
                    "line_count": entry.line_count,
                }
                text = entry.text
                truncated = len(text) > MAX_TEXT_CHARS
                payload["text"] = text[:MAX_TEXT_CHARS] if truncated else text
                payload["truncated"] = truncated
                return _dump(payload)

            data_len = (
                len(entry.data)
                if entry.data is not None
                else len(entry.text.encode("utf-8"))
                if entry.text is not None
                else 0
            )
            return _dump(
                {
                    "status": "ok",
                    "path": entry.path,
                    "description": entry.description,
                    "updated_at": entry.updated_at,
                    "tags": list(entry.tags),
                    "content_type": entry.content_type,
                    "line_count": entry.line_count,
                    "text": None,
                    "bytes": data_len,
                    "truncated": False,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("artifact")
    async def artifact(artifact_id: Any, begin_line: Any, end_line: Any) -> str:
        """按 1-indexed 闭区间读取工具输出 artifact 的文本；图片 / 多模态只返回元数据。

        Args:
            artifact_id: 裸 id、``artifact://<id>`` 或 ``artifacts://<id>``。
            begin_line: 起始行（1-indexed，支持负数倒数）。
            end_line: 结束行（1-indexed，支持负数倒数；越界夹到有效范围）。
        """
        try:
            ident = _normalize_artifact_id(artifact_id)
            begin = _require_line_number(begin_line, "begin_line")
            end = _require_line_number(end_line, "end_line")
            store = ctx.artifacts
            getter = getattr(store, "get", None)
            if store is None or not callable(getter):
                raise RuntimeError("artifact store 不可用")
            found = getter(ident)
            if found is None:
                raise FileNotFoundError(f"找不到 artifact: {ident}")
            content, content_type, media, metadata = _artifact_fields(found)
            selected, total, first, last = _select_artifact_lines(content, begin, end)
            truncated = len(selected) > MAX_TEXT_CHARS
            payload: dict[str, Any] = {
                "status": "ok",
                "artifact_id": ident,
                "content_type": content_type,
                "total_lines": total,
                "begin_line": first,
                "end_line": last,
                "text": selected[:MAX_TEXT_CHARS] if truncated else selected,
                "truncated": truncated,
            }
            if media or content_type in {"image", "video", "audio", "multimodal"}:
                media_meta = [
                    {
                        "kind": str(item.get("kind") or "image"),
                        "mime": str(item.get("mime") or ""),
                        "bytes": int(item.get("bytes") or 0),
                    }
                    for item in media
                    if isinstance(item, Mapping)
                ]
                payload["media_count"] = (
                    len(media_meta) if media_meta else int(metadata.get("media_count") or 0)
                )
                payload["media"] = media_meta
                payload["metadata"] = _safe_metadata(metadata)
            return _dump(payload)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_write_file")
    async def araya_write_file(
        path: str,
        content: str,
        description: str = "",
        tags: str = "",
    ) -> str:
        """写入 / 覆盖记忆文件；``/araya/`` 下的产物强制不建索引与分块。"""
        try:
            norm = normalize_memory_path(path)
            if norm == "/":
                raise ValueError("不能写记忆根目录")
            indexed = not is_araya_path(norm)
            tag_list = _split_tags(tags) if str(tags or "").strip() else None
            node = await asyncio.to_thread(
                ctx.store.write,
                norm,
                str(content),
                description=(str(description) if str(description or "").strip() else None),
                declared_by="araya",
                tags=tag_list,
                index=indexed,
            )
            await asyncio.to_thread(_after_mutation, ctx, norm, indexed=indexed)
            ctx.record("write_file", path=norm, indexed=indexed)
            return _dump(
                {
                    "status": "ok",
                    "path": node.path,
                    "indexed": indexed,
                    "description": node.description,
                    "tags": list(node.tags),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_edit_file")
    async def araya_edit_file(path: str, old: str, new: str) -> str:
        """在记忆文件正文中精确替换一次文本片段（先读再改）。"""
        try:
            norm = normalize_memory_path(path)
            entry = await asyncio.to_thread(ctx.store.read, norm)
            if entry.text is None:
                raise ValueError(f"不是文本文件，不能文本替换: {norm}")
            if not old or old not in entry.text:
                raise ValueError(f"{norm} 中找不到要替换的片段")
            updated = entry.text.replace(str(old), str(new), 1)
            indexed = not is_araya_path(norm)
            node = await asyncio.to_thread(
                ctx.store.write,
                norm,
                updated,
                declared_by="araya",
                index=indexed,
            )
            await asyncio.to_thread(_after_mutation, ctx, norm, indexed=indexed)
            ctx.record("edit_file", path=norm, indexed=indexed)
            return _dump(
                {
                    "status": "ok",
                    "path": node.path,
                    "indexed": indexed,
                    "line_count": len(updated.splitlines()),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_delete_file")
    async def araya_delete_file(path: str, recursive: bool = False) -> str:
        """删除记忆文件或目录（目录必须显式 recursive=True）。"""
        try:
            norm = normalize_memory_path(path)
            result = await asyncio.to_thread(ctx.realm.delete, norm, recursive=bool(recursive))
            ctx.record("delete_file", path=norm, recursive=bool(recursive))
            return _dump({"status": "ok", **result})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_search_memory")
    async def araya_search_memory(
        query: str,
        scope: str = "/",
        top_k: int = 5,
        tags: str = "",
        return_mode: str = "compact",
    ) -> str:
        """在记忆库里做混合检索（复用现有 MemorySearch）。"""
        mode = str(return_mode or "compact").strip().lower()
        if mode not in ("compact", "snippets", "paths", "full"):
            return _error(ValueError(f"return_mode 只支持 compact/snippets/paths/full: {return_mode!r}"))
        try:
            hits = await ctx.realm.asearch(
                str(query),
                scope=scope or "/",
                top_k=max(1, min(50, int(top_k))),
                tags=_split_tags(tags),
                return_mode=mode,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)
        return _dump({"status": "ok", "items": hits, "count": len(hits), "truncated": False})

    @tool("araya_set_tags")
    async def araya_set_tags(path: str, tags: str) -> str:
        """整组替换一条记忆的标签（``managed_by="araya"``；空字符串清空）。"""
        try:
            norm = normalize_memory_path(path)
            node = await asyncio.to_thread(
                ctx.store.set_tags, norm, _split_tags(tags), managed_by="araya"
            )
            await asyncio.to_thread(_after_mutation, ctx, norm, indexed=False)
            ctx.record("set_tags", path=norm, tags=list(node.tags))
            return _dump({"status": "ok", "path": node.path, "tags": list(node.tags)})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_set_score")
    async def araya_set_score(path: str, score_patch: float) -> str:
        """设置一条记忆的检索权重补丁（-0.15 到 +0.15）。"""
        try:
            norm = normalize_memory_path(path)
            node = await asyncio.to_thread(ctx.store.set_score_patch, norm, float(score_patch))
            await asyncio.to_thread(_after_mutation, ctx, norm, indexed=False)
            ctx.record("set_score", path=norm, score_patch=node.score_patch)
            return _dump(
                {
                    "status": "ok",
                    "path": node.path,
                    "score_patch": node.score_patch,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_search")
    async def araya_graph_search(
        query: str = "",
        type_filter: str = "",
        top_k: int = 20,
    ) -> str:
        """按名字片段搜索实体 id（返回 id / 名字 / 类型 / 描述）。"""
        try:
            want = _clamp_limit(top_k, default=20, maximum=100)
            entities = await asyncio.to_thread(
                ctx.graph.search,
                str(query or ""),
                type_filter=(str(type_filter) if str(type_filter or "").strip() else None),
                top_k=want + 1,
            )
            truncated = len(entities) > want
            items = [entity.to_dict() for entity in entities[:want]]
            return _dump(
                {"status": "ok", "items": items, "count": len(items), "truncated": truncated}
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_list")
    async def araya_graph_list(
        what: str = "entities",
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """分页列出实体或关系（what=entities|relations）。"""
        try:
            kind = str(what or "entities").strip().lower()
            page_limit = _clamp_limit(limit, default=50, maximum=MAX_LIST_ITEMS)
            start = _clamp_offset(offset)
            if kind in ("entity", "entities"):
                all_items = await asyncio.to_thread(ctx.graph.iter_entities)
                payload_items = [entity.to_dict() for entity in all_items]
            elif kind in ("relation", "relations"):
                all_items = await asyncio.to_thread(ctx.graph.iter_relations)
                payload_items = [relation.to_dict() for relation in all_items]
            else:
                return _error(ValueError(f"what 只支持 entities/relations: {what!r}"))
            page = payload_items[start : start + page_limit]
            return _dump(
                {
                    "status": "ok",
                    "what": "entities" if kind.startswith("entit") else "relations",
                    "total": len(payload_items),
                    "offset": start,
                    "count": len(page),
                    "truncated": start + page_limit < len(payload_items),
                    "items": page,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_neighbors")
    async def araya_graph_neighbors(eid: str, depth: int = 1) -> str:
        """实体邻居（按深度 1-3；结果超过 100 条截断）。"""
        try:
            ident = str(eid or "").strip()
            if await asyncio.to_thread(ctx.graph.get, ident) is None:
                raise FileNotFoundError(f"实体不存在: {ident}")
            rows = await asyncio.to_thread(
                ctx.graph.neighbors, ident, max(1, min(3, int(depth)))
            )
            truncated = len(rows) > 100
            return _dump(
                {
                    "status": "ok",
                    "id": ident,
                    "depth": max(1, min(3, int(depth))),
                    "count": min(len(rows), 100),
                    "truncated": truncated,
                    "items": rows[:100],
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_detail")
    async def araya_graph_detail(eid: str) -> str:
        """实体（或路径节点）详情、关系计数与邻居预览。"""
        try:
            ident = str(eid or "").strip()
            payload = await asyncio.to_thread(ctx.graph.detail, ident)
            if payload is None:
                raise FileNotFoundError(f"实体不存在: {ident}")
            rendered = _dump(payload)
            truncated = len(rendered) > MAX_TEXT_CHARS
            if truncated:
                full_bytes = len(rendered)
                payload = {
                    "id": payload.get("id"),
                    "name": payload.get("name"),
                    "entity_type": payload.get("entity_type"),
                    "description": str(payload.get("description") or "")[:MAX_TEXT_CHARS],
                    "properties": {},
                    "kb_refs": list(payload.get("kb_refs") or [])[:20],
                    "created_at": payload.get("created_at"),
                    "updated_at": payload.get("updated_at"),
                    "relations_count": payload.get("relations_count"),
                    "neighbors": list(payload.get("neighbors") or [])[:5],
                    "truncated": True,
                    "full_bytes": full_bytes,
                }
            return _dump({"status": "ok", "item": payload, "truncated": truncated})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_entities_of")
    async def araya_graph_entities_of(path: str) -> str:
        """查询一条记忆文件关联的实体。"""
        try:
            norm = normalize_memory_path(path)
            entities = await asyncio.to_thread(ctx.graph.entities_of, norm)
            truncated = len(entities) > MAX_LIST_ITEMS
            items = [entity.to_dict() for entity in entities[:MAX_LIST_ITEMS]]
            return _dump(
                {
                    "status": "ok",
                    "path": norm,
                    "count": len(items),
                    "truncated": truncated,
                    "items": items,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_add")
    async def araya_graph_add(
        name: str,
        entity_type: str = "custom",
        description: str = "",
        kb_refs: Any = "",
        properties: Any = "",
    ) -> str:
        """新建实体，并把 kb_refs 里的记忆路径用 ``from`` 边连到它。"""
        try:
            refs = _parse_refs(kb_refs)
            normalized_refs: list[str] = []
            for ref in refs:
                norm = normalize_memory_path(ref)
                if await asyncio.to_thread(ctx.store.node, norm) is None:
                    raise FileNotFoundError(f"记忆路径不存在: {norm}")
                normalized_refs.append(norm)
            props = _parse_properties(properties)
            entity = await asyncio.to_thread(
                ctx.graph.add,
                str(name),
                str(entity_type or "custom"),
                description=str(description or ""),
                properties=props,
                kb_refs=normalized_refs,
            )
            for norm in normalized_refs:
                await asyncio.to_thread(
                    ctx.graph.add_relation, path_id(norm), entity.id, FROM_EDGE
                )
            ctx.record("graph_add", id=entity.id, name=entity.name, kb_refs=normalized_refs)
            return _dump({"status": "ok", "item": entity.to_dict()})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_merge")
    async def araya_graph_merge(keep_id: str, absorb_id: str) -> str:
        """合并两个同义实体（保留 keep_id，把 absorb_id 的边与字段并过去）。"""
        try:
            result = await asyncio.to_thread(ctx.graph.merge, str(keep_id), str(absorb_id))
            ctx.record("graph_merge", keep_id=str(keep_id), absorb_id=str(absorb_id))
            return _dump({"status": "ok", **result})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_graph_delete")
    async def araya_graph_delete(eid: str) -> str:
        """删除一个实体及其关系边。"""
        try:
            ident = str(eid or "").strip()
            deleted = await asyncio.to_thread(ctx.graph.delete, ident)
            if not deleted:
                raise FileNotFoundError(f"实体不存在: {ident}")
            ctx.record("graph_delete", id=ident)
            return _dump({"status": "ok", "id": ident, "deleted": True})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_relation_add")
    async def araya_relation_add(
        source_id: str,
        target_id: str,
        rel_type: str = "relates_to",
    ) -> str:
        """在两个节点之间新增一条关系边。"""
        try:
            key = await asyncio.to_thread(
                ctx.graph.add_relation,
                str(source_id),
                str(target_id),
                str(rel_type or "relates_to"),
            )
            ctx.record(
                "relation_add",
                source_id=str(source_id),
                target_id=str(target_id),
                type=str(rel_type or "relates_to"),
            )
            return _dump(
                {
                    "status": "ok",
                    "key": key,
                    "source_id": str(source_id),
                    "target_id": str(target_id),
                    "type": str(rel_type or "relates_to"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_relation_remove")
    async def araya_relation_remove(
        source_id: str,
        target_id: str,
        rel_type: str = "",
    ) -> str:
        """移除两个节点之间的关系边（rel_type 为空表示所有非树边类型）。"""
        try:
            removed = await asyncio.to_thread(
                ctx.graph.remove_relation,
                str(source_id),
                str(target_id),
                str(rel_type) if str(rel_type or "").strip() else None,
            )
            if removed:
                ctx.record(
                    "relation_remove",
                    source_id=str(source_id),
                    target_id=str(target_id),
                    type=str(rel_type or ""),
                )
            return _dump({"status": "ok", "removed": removed})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @tool("araya_relation_list")
    async def araya_relation_list(eid: str, limit: int = 100, offset: int = 0) -> str:
        """列出一个实体的关系（分页）。"""
        try:
            ident = str(eid or "").strip()
            if await asyncio.to_thread(ctx.graph.get, ident) is None:
                raise FileNotFoundError(f"实体不存在: {ident}")
            page_limit = _clamp_limit(limit, default=100, maximum=MAX_LIST_ITEMS)
            start = _clamp_offset(offset)
            relations = await asyncio.to_thread(ctx.graph.relations_of, ident)
            page = relations[start : start + page_limit]
            return _dump(
                {
                    "status": "ok",
                    "id": ident,
                    "total": len(relations),
                    "offset": start,
                    "count": len(page),
                    "truncated": start + page_limit < len(relations),
                    "items": [relation.to_dict() for relation in page],
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    tools = [
        araya_time,
        araya_changed_nodes,
        araya_list_tree,
        araya_read_file,
        artifact,
        araya_write_file,
        araya_edit_file,
        araya_delete_file,
        araya_search_memory,
        araya_set_tags,
        araya_set_score,
        araya_graph_search,
        araya_graph_list,
        araya_graph_neighbors,
        araya_graph_detail,
        araya_graph_entities_of,
        araya_graph_add,
        araya_graph_merge,
        araya_graph_delete,
        araya_relation_add,
        araya_relation_remove,
        araya_relation_list,
    ]
    return _serialize_tools(tools, ctx._tool_lock)


__all__ = [
    "ArayaToolContext",
    "MAX_LIST_ITEMS",
    "MAX_OPERATIONS",
    "MAX_TEXT_CHARS",
    "build_araya_tools",
    "is_araya_path",
    "query_changes",
]
