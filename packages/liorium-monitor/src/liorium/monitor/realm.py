"""``MonitorRealm``：给单个 Agent 的调试控制台提供只读事实与受控操作。

约束（见 docs/plans/2026-12-06-agent-monitor.md）：

- 不注册工具、不挂 VFS、不写 prompt 片段 —— 不改变 Agent 的能力面；
- ``on_message`` 立即执行，长工具走 ``ctx.spawn`` job；
- 不修改 ``RealmManager.send_lock``；handler 只做校验 / 即时 VFS / 调度。
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import posixpath
import secrets
from collections.abc import Mapping
from typing import Any

from liorium.core.errors import RealmError, VfsError
from liorium.core.types import Text, content_kind, content_size
from liorium.core.uri import normalize_vfs_path, parse
from liorium.realm_base import BaseRealm, RealmContext, RealmMessage

from .protocol import (
    ACTION_SET,
    MonitorRealmConfig,
    json_size,
    jsonable,
    now_ms,
)

__all__ = ["MonitorRealm"]

_STREAM_ROOT = "/stream"
"""StreamRealm 的 VFS 挂载点；未安装 stream realm 时不存在。"""

_STREAM_PROFILE_DIR = f"{_STREAM_ROOT}/profiles"
_STREAM_MAX_SEGMENTS = 500
_STREAM_DEFAULT_SEGMENTS = 100


class MonitorRealm(BaseRealm):
    """单 Agent 的 monitor RPC 端点（无工具、无挂载）。"""

    id = "monitor"
    instance_scope = "agent"
    state_scope = "agent"
    Config = MonitorRealmConfig

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        self.cfg = MonitorRealmConfig.model_validate(self.config)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._handlers = {
            "harness.info": self._harness_info,
            "harness.status": self._harness_status,
            "harness.usage": self._harness_usage,
            "harness.realms": self._harness_realms,
            "harness.realm": self._harness_realm,
            "harness.queues": self._harness_queues,
            "harness.prompts": self._harness_prompts,
            "tools.list": self._tools_list,
            "tools.invoke": self._tools_invoke,
            "tools.job": self._tools_job,
            "tools.jobs": self._tools_jobs,
            "vfs.mounts": self._vfs_mounts,
            "vfs.list": self._vfs_list,
            "vfs.stat": self._vfs_stat,
            "vfs.read": self._vfs_read,
            "vfs.write": self._vfs_write,
            "vfs.mkdir": self._vfs_mkdir,
            "vfs.remove": self._vfs_remove,
            "vfs.find": self._vfs_find,
            "stream.overview": self._stream_overview,
            "stream.detail": self._stream_detail,
            "stream.segment": self._stream_segment,
        }
        self._stream_index_cache: dict[str, tuple[tuple[str, ...], list[dict[str, Any]]]] = {}
        self._stream_config_cache: dict[str, tuple[str, dict[str, Any] | None]] = {}

    # -- 生命周期 -------------------------------------------------------

    async def on_start(self) -> None:
        self._jobs.clear()
        self._stream_index_cache.clear()
        self._stream_config_cache.clear()

    async def on_stop(self) -> None:
        for job in self._jobs.values():
            if job["state"] == "running":
                job["state"] = "cancelled"
                job["finished_at"] = now_ms()
        self._jobs.clear()
        self._stream_index_cache.clear()
        self._stream_config_cache.clear()

    # -- 消息入口 -------------------------------------------------------

    async def on_message(self, message: RealmMessage) -> Any:
        handler = self._handlers.get(message.name)
        if handler is None or message.name not in ACTION_SET:
            raise RealmError(f"unknown action: {message.name}")
        data = message.data
        if not isinstance(data, Mapping):
            raise RealmError(f"{message.name} 的 params 必须是对象")
        return await handler(dict(data))

    # -- harness --------------------------------------------------------

    async def _harness_info(self, _params: dict[str, Any]) -> Any:
        harness = self._require_harness()
        info = dict(harness.info())
        ctx = self._ctx()
        info["inbox_dir"] = str(ctx.inbox_dir) if ctx.inbox_dir is not None else None
        info["conversation"] = ctx.conversation_id
        return jsonable(info)

    async def _harness_status(self, _params: dict[str, Any]) -> Any:
        return jsonable(self._require_harness().status())

    async def _harness_usage(self, _params: dict[str, Any]) -> Any:
        return jsonable(await self._require_harness().usage())

    async def _harness_realms(self, _params: dict[str, Any]) -> Any:
        status = jsonable(self._require_harness().status())
        realms = status.get("realms", []) if isinstance(status, Mapping) else []
        return {"realms": realms}

    async def _harness_realm(self, params: dict[str, Any]) -> Any:
        harness = self._require_harness()
        realm_id = self._require_str(params, "id")
        detail = getattr(harness, "realm_detail", None)
        if not callable(detail):
            raise RealmError("当前 harness 不支持 realm 详情")
        return {"realm": jsonable(detail(realm_id))}

    async def _harness_queues(self, _params: dict[str, Any]) -> Any:
        harness = self._require_harness()
        queues = getattr(harness, "queues", None)
        if not callable(queues):
            raise RealmError("当前 harness 不支持输入队列视图")
        return jsonable(queues())

    async def _harness_prompts(self, _params: dict[str, Any]) -> Any:
        harness = self._require_harness()
        prompts = getattr(harness, "system_prompts", None)
        if not callable(prompts):
            raise RealmError("当前 harness 不支持 system prompt 视图")
        return jsonable(prompts())

    # -- tools ----------------------------------------------------------

    async def _tools_list(self, _params: dict[str, Any]) -> Any:
        tools: list[dict[str, Any]] = []
        for item in self._require_harness().list_tools():
            name = str(getattr(item, "name", "") or "")
            if not name:
                continue
            schema = getattr(item, "schema", None)
            tools.append(
                {
                    "name": name,
                    "description": str(getattr(item, "description", "") or ""),
                    "schema": jsonable(schema) if schema is not None else {},
                    "invokable": True,
                }
            )
        return {"tools": tools}

    async def _tools_invoke(self, params: dict[str, Any]) -> Any:
        harness = self._require_harness()
        name = self._require_str(params, "name")
        args = params.get("args", {})
        if not isinstance(args, Mapping):
            raise RealmError("tools.invoke 的 args 必须是对象")
        names = {str(getattr(item, "name", "") or "") for item in harness.list_tools()}
        if name not in names:
            raise RealmError(f"工具不存在: {name}")
        running = sum(1 for job in self._jobs.values() if job["state"] == "running")
        if running >= self.cfg.max_concurrent_jobs:
            raise RealmError(
                f"并发工具调用已达上限 {self.cfg.max_concurrent_jobs}，请等待现有 job 结束"
            )
        job_id = self._new_job_id()
        job: dict[str, Any] = {
            "id": job_id,
            "name": name,
            "args": jsonable(dict(args)),
            "state": "running",
            "started_at": now_ms(),
            "finished_at": None,
            "result": None,
            "error": None,
            "result_truncated": False,
            "result_size": 0,
        }
        self._jobs[job_id] = job
        self._evict_jobs()
        # 工具调用不属于回合：用空白 context，避免 LangChain 的 child run 冒泡进
        # 主 Agent 的事件流（与 RealmTaskScope 的约束一致）。
        self._ctx().tasks.spawn(
            self._run_job(job),
            name=f"monitor:job:{job_id}",
            context=contextvars.Context(),
        )
        return {"job_id": job_id}

    async def _run_job(self, job: dict[str, Any]) -> None:
        try:
            result = await self._require_harness().invoke_tool(
                str(job["name"]), dict(job["args"]), allow_execute=True
            )
            value = jsonable(result)
            size = len(value) if isinstance(value, str) else json_size(value)
            job["result_size"] = size
            if size > self.cfg.job_result_max_chars:
                text = value if isinstance(value, str) else json.dumps(
                    value, ensure_ascii=False, default=str
                )
                job["result"] = text[: self.cfg.job_result_max_chars]
                job["result_truncated"] = True
            else:
                job["result"] = value
            job["state"] = "done"
        except asyncio.CancelledError:
            job["state"] = "cancelled"
            job["finished_at"] = now_ms()
            raise
        except Exception as exc:  # noqa: BLE001 - job 错误必须落表，不能炸事件循环
            job["state"] = "error"
            job["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if job["finished_at"] is None:
                job["finished_at"] = now_ms()

    async def _tools_job(self, params: dict[str, Any]) -> Any:
        job_id = self._require_str(params, "id")
        job = self._jobs.get(job_id)
        if job is None:
            raise RealmError(f"job 不存在: {job_id}")
        return {"job": job}

    async def _tools_jobs(self, params: dict[str, Any]) -> Any:
        limit = params.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            limit = 50
        limit = min(limit, self.cfg.max_jobs)
        jobs = list(self._jobs.values())[-limit:]
        jobs.reverse()
        return {"jobs": jobs}

    # -- vfs ------------------------------------------------------------

    async def _vfs_mounts(self, _params: dict[str, Any]) -> Any:
        mounts: list[dict[str, Any]] = []
        for prefix, node in self._ctx().vfs.mounts.items():
            mount = node.mount
            mounts.append(
                {
                    "prefix": str(prefix),
                    "readonly": bool(node.readonly),
                    "description": str(node.description or ""),
                    "owner_id": str(mount.owner_id) if mount is not None else "",
                }
            )
        mounts.sort(key=lambda item: item["prefix"])
        return {"mounts": mounts}

    async def _vfs_list(self, params: dict[str, Any]) -> Any:
        raw = params.get("path", "/")
        path = self._vfs_path(raw if isinstance(raw, str) else "/")
        children = await self._ctx().vfs.list(path)
        nodes = [
            await self._node_payload(child, self._join(path, child.name))
            for child in children
        ]
        return {"path": path, "nodes": nodes}

    async def _vfs_stat(self, params: dict[str, Any]) -> Any:
        path = self._vfs_path(self._require_str(params, "path"))
        node = await self._ctx().vfs.stat(path)
        if node is None:
            raise VfsError(f"VFS 节点不存在: {path}")
        return {"node": await self._node_payload(node, path)}

    async def _vfs_read(self, params: dict[str, Any]) -> Any:
        path = self._vfs_path(self._require_str(params, "path"))
        content = await self._ctx().vfs.read(path)
        if content is None:
            raise VfsError(f"{path} 是目录，不能读取")
        if isinstance(content, Text):
            raw = content.text.encode("utf-8")
            size = len(raw)
            if size > self.cfg.max_read_bytes:
                text = raw[: self.cfg.max_read_bytes].decode("utf-8", errors="ignore")
                return {"kind": "text", "text": text, "size": size, "truncated": True}
            return {"kind": "text", "text": content.text, "size": size, "truncated": False}
        size = len(content.data)
        kind = content_kind(content)
        if size > self.cfg.max_read_bytes:
            return {"kind": kind, "mime": content.mime, "size": size, "too_large": True}
        return {
            "kind": kind,
            "mime": content.mime,
            "base64": base64.b64encode(content.data).decode("ascii"),
            "size": size,
        }

    async def _vfs_write(self, params: dict[str, Any]) -> Any:
        path = self._vfs_path(self._require_str(params, "path"))
        text = params.get("text")
        if not isinstance(text, str):
            raise RealmError("vfs.write 的 text 必须是字符串")
        size = len(text.encode("utf-8"))
        if size > self.cfg.max_write_bytes:
            raise RealmError(
                f"写入内容 {size} 字节超过上限 {self.cfg.max_write_bytes}"
            )
        ack = await self._ctx().vfs.write_async(path, Text(text))
        result: dict[str, Any] = {"path": path, "bytes": size}
        if ack:
            result["ack"] = ack
        return result

    async def _vfs_mkdir(self, params: dict[str, Any]) -> Any:
        path = self._vfs_path(self._require_str(params, "path"))
        await self._ctx().vfs.mkdir(path)
        return {"path": path}

    async def _vfs_remove(self, params: dict[str, Any]) -> Any:
        path = self._vfs_path(self._require_str(params, "path"))
        recursive = params.get("recursive", False)
        if not isinstance(recursive, bool):
            raise RealmError("vfs.remove 的 recursive 必须是布尔值")
        ok, message = await self._ctx().vfs.remove(path, recursive)
        return {"ok": bool(ok), "message": str(message)}

    async def _vfs_find(self, params: dict[str, Any]) -> Any:
        pattern = self._require_str(params, "pattern")
        raw_root = params.get("root", "/")
        root = self._vfs_path(raw_root if isinstance(raw_root, str) else "/")
        paths = await self._ctx().vfs.find(pattern, root)
        return {"paths": list(paths)}

    # -- stream inspector ------------------------------------------------

    async def _stream_overview(self, _params: dict[str, Any]) -> Any:
        """列出 ``stream://`` 下的 watch 与离线 process 结果；未挂载时返回 available=false。"""
        ctx = self._ctx()
        try:
            root = await ctx.vfs.stat(_STREAM_ROOT)
        except VfsError:
            root = None
        if root is None or not root.is_directory:
            return {
                "available": False,
                "root": _STREAM_ROOT,
                "watches": [],
                "results": [],
                "profiles": [],
                "counts": {"watches": 0, "results": 0},
            }

        watches: list[dict[str, Any]] = []
        for watch_id in await self._stream_owners("watches"):
            payload = await self._stream_json(
                f"{_STREAM_ROOT}/watches/{watch_id}/status.json"
            )
            watches.append(self._stream_watch_summary(watch_id, payload or {}))

        results: list[dict[str, Any]] = []
        for process_id in await self._stream_owners("results"):
            payload = await self._stream_json(
                f"{_STREAM_ROOT}/results/{process_id}/manifest.json"
            )
            results.append(self._stream_result_summary(process_id, payload or {}))

        # 活动 watch 置顶；其次按最近状态更新时间。两段稳定排序比复合 key 更直观。
        watches.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        watches.sort(
            key=lambda item: 0
            if str(item.get("state") or "") in {"running", "starting"}
            else 1
        )
        results.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return {
            "available": True,
            "root": _STREAM_ROOT,
            "watches": watches,
            "results": results,
            "profiles": await self._stream_profile_names(),
            "counts": {"watches": len(watches), "results": len(results)},
        }

    async def _stream_detail(self, params: dict[str, Any]) -> Any:
        """读取时间轴索引；完整片段由 ``stream.segment`` 按需读取。"""
        kind = str(params.get("kind") or "").strip()
        if kind not in {"watch", "result"}:
            raise RealmError("stream.detail.kind 只能是 watch / result")
        owner_id = params.get("id")
        if not isinstance(owner_id, str) or not _stream_safe_id(owner_id):
            raise RealmError("stream.detail.id 必须是合法的 stream id")
        raw_limit = params.get("limit", _STREAM_DEFAULT_SEGMENTS)
        limit = _stream_int(raw_limit, _STREAM_DEFAULT_SEGMENTS)
        limit = max(1, min(limit, _STREAM_MAX_SEGMENTS))
        profiles = await self._stream_profile_names()

        if kind == "watch":
            status = await self._stream_json(
                f"{_STREAM_ROOT}/watches/{owner_id}/status.json"
            )
            if status is None:
                raise VfsError(f"没有 watch: {owner_id}")
            segments, total = await self._stream_segments("watches", owner_id, limit)
            return {
                "available": True,
                "kind": "watch",
                "id": owner_id,
                "status": self._stream_watch_summary(owner_id, status),
                "segments": segments,
                "segment_total": total,
                "config": await self._stream_latest_config("watches", owner_id, segments),
                "profiles": profiles,
                "summary": "",
            }

        manifest = await self._stream_json(
            f"{_STREAM_ROOT}/results/{owner_id}/manifest.json"
        )
        if manifest is None:
            raise VfsError(f"没有 process 结果: {owner_id}")
        # 离线结果的 manifest 已经是完整时间轴；不要再枚举 / 读取 297 份 metadata。
        segments, total = _stream_manifest_segments(manifest, owner_id, limit)
        summary = await self._stream_text(
            f"{_STREAM_ROOT}/results/{owner_id}/summary.md"
        )
        return {
            "available": True,
            "kind": "result",
            "id": owner_id,
            "manifest": self._stream_result_summary(owner_id, manifest),
            "segments": segments,
            "segment_total": total,
            "config": await self._stream_latest_config("results", owner_id, segments),
            "profiles": profiles,
            "summary": summary or "",
        }

    async def _stream_segment(self, params: dict[str, Any]) -> Any:
        """按需读取一个完整 segment metadata；图片仍由 ``vfs.read`` 单独读取。"""
        kind = str(params.get("kind") or "").strip()
        if kind not in {"watch", "result"}:
            raise RealmError("stream.segment.kind 只能是 watch / result")
        owner_id = params.get("id")
        if not isinstance(owner_id, str) or not _stream_safe_id(owner_id):
            raise RealmError("stream.segment.id 必须是合法的 stream id")
        segment_id = params.get("segment_id")
        if not isinstance(segment_id, str) or not _stream_safe_id(segment_id):
            raise RealmError("stream.segment.segment_id 必须是合法的 segment id")
        kind_dir = "watches" if kind == "watch" else "results"
        base = f"{_STREAM_ROOT}/{kind_dir}/{owner_id}/segments/{segment_id}"
        metadata = await self._stream_json(f"{base}/metadata.json")
        if metadata is None:
            raise VfsError(f"没有 segment: {segment_id}")
        return {"segment": _stream_segment_payload(kind_dir, owner_id, segment_id, metadata)}

    async def _stream_latest_config(
        self, kind_dir: str, owner_id: str, segments: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        if not segments:
            return None
        latest_id = str(segments[-1].get("segment_id") or "")
        if not latest_id:
            return None
        cache_key = f"{kind_dir}/{owner_id}"
        cached = self._stream_config_cache.get(cache_key)
        if cached is not None and cached[0] == latest_id:
            return cached[1]
        metadata = await self._stream_json(
            f"{_STREAM_ROOT}/{kind_dir}/{owner_id}/segments/{latest_id}/metadata.json"
        )
        config = _stream_dict(metadata.get("config")) if metadata else None
        self._stream_config_cache[cache_key] = (latest_id, config)
        return config

    async def _stream_owners(self, kind: str) -> list[str]:
        try:
            nodes = await self._ctx().vfs.list(f"{_STREAM_ROOT}/{kind}")
        except VfsError:
            return []
        return sorted(
            node.name
            for node in nodes
            if node.is_directory and _stream_safe_id(node.name)
        )

    async def _stream_profile_names(self) -> list[str]:
        try:
            nodes = await self._ctx().vfs.list(_STREAM_PROFILE_DIR)
        except VfsError:
            return []
        return sorted(
            node.name[:-5]
            for node in nodes
            if not node.is_directory and node.name.endswith(".json")
        )

    async def _stream_segments(
        self, kind_dir: str, owner_id: str, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        base = f"{_STREAM_ROOT}/{kind_dir}/{owner_id}/segments"
        try:
            nodes = await self._ctx().vfs.list(base)
        except VfsError:
            return [], 0
        nodes_by_id = {
            node.name: node
            for node in nodes
            if node.is_directory and _stream_safe_id(node.name)
        }
        segment_ids = tuple(sorted(nodes_by_id))
        cache_key = f"{kind_dir}/{owner_id}"
        cached = self._stream_index_cache.get(cache_key)
        if cached is not None and cached[0] == segment_ids:
            segments = list(cached[1])
        else:
            segments: list[dict[str, Any]] = []
            for segment_id in segment_ids:
                node = nodes_by_id[segment_id]
                meta = node.meta if isinstance(node.meta, Mapping) else {}
                if "start_ms" in meta and "end_ms" in meta:
                    # Stream VFS 的 list() 已经读过 metadata；不要再读第二遍。
                    segments.append(
                        _stream_segment_index_from_meta(
                            kind_dir, owner_id, segment_id, meta
                        )
                    )
                    continue
                metadata = await self._stream_json(f"{base}/{segment_id}/metadata.json")
                if metadata is not None:
                    segments.append(
                        _stream_segment_index(kind_dir, owner_id, segment_id, metadata)
                    )
            segments.sort(
                key=lambda item: (
                    _stream_int(item.get("start_ms"), 0),
                    _stream_int(item.get("end_ms"), 0),
                    str(item.get("segment_id") or ""),
                )
            )
            self._stream_index_cache[cache_key] = (segment_ids, list(segments))
        total = len(segment_ids)
        if len(segments) > limit:
            segments = segments[-limit:]
        return segments, total

    async def _stream_json(self, path: str) -> dict[str, Any] | None:
        text = await self._stream_text(path)
        if text is None:
            return None
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    async def _stream_text(self, path: str) -> str | None:
        try:
            content = await self._ctx().vfs.read(path)
        except VfsError:
            return None
        return content.text if isinstance(content, Text) else None

    @staticmethod
    def _stream_watch_summary(
        watch_id: str, status: Mapping[str, Any]
    ) -> dict[str, Any]:
        resolved_id = str(status.get("watch_id") or watch_id)
        return {
            "watch_id": resolved_id,
            "state": str(status.get("state") or "unknown"),
            "source": str(status.get("source") or ""),
            "profile": str(status.get("profile") or ""),
            "config_fingerprint": str(status.get("config_fingerprint") or ""),
            "created_at": str(status.get("created_at") or ""),
            "updated_at": str(status.get("updated_at") or ""),
            "segment_count": _stream_int(status.get("segment_count"), 0),
            "last_segment_id": status.get("last_segment_id"),
            "queue_depth": _stream_int(status.get("queue_depth"), 0),
            "asr_status": str(status.get("asr_status") or "idle"),
            "error": status.get("error"),
            "degraded_reasons": _stream_str_list(status.get("degraded_reasons")),
            "missing": _stream_str_list(status.get("missing")),
            "vfs": str(status.get("vfs") or f"stream://watches/{resolved_id}/"),
            "delivery": _stream_dict(status.get("delivery")),
            "source_info": _stream_dict(status.get("source_info")),
            "events": _stream_dict_list(status.get("events"))[-12:],
        }

    @staticmethod
    def _stream_result_summary(
        process_id: str, manifest: Mapping[str, Any]
    ) -> dict[str, Any]:
        resolved_id = str(manifest.get("process_id") or process_id)
        segments = manifest.get("segments")
        count = len(segments) if isinstance(segments, list) else 0
        return {
            "process_id": resolved_id,
            "source": str(manifest.get("source") or ""),
            "profile": str(manifest.get("profile") or ""),
            "created_at": str(manifest.get("created_at") or ""),
            "expires_at": str(manifest.get("expires_at") or ""),
            "segment_count": count,
            "manifest_uri": f"stream://results/{resolved_id}/manifest.json",
            "summary_uri": str(
                manifest.get("summary_uri")
                or f"stream://results/{resolved_id}/summary.md"
            ),
            "degraded": _stream_str_list(manifest.get("degraded")),
            "missing": _stream_str_list(manifest.get("missing")),
        }

    # -- 辅助 -----------------------------------------------------------

    def _ctx(self) -> RealmContext:
        if self.ctx is None:
            raise RealmError("monitor realm 尚未 start()")
        return self.ctx

    def _require_harness(self) -> Any:
        harness = self._ctx().harness
        if harness is None:
            raise RealmError("monitor realm 没有 harness 端口")
        return harness

    @staticmethod
    def _require_str(params: Mapping[str, Any], key: str) -> str:
        value = params.get(key)
        if not isinstance(value, str) or not value.strip():
            raise RealmError(f"{key} 必须是非空字符串")
        return value

    @staticmethod
    def _vfs_path(raw: str) -> str:
        parsed = parse(raw)
        if not parsed.is_vfs:
            return normalize_vfs_path(parsed.path)
        if parsed.scheme == "agent":
            return normalize_vfs_path(parsed.path)
        return parsed.vfs_path()

    @staticmethod
    def _join(parent: str, name: str) -> str:
        return posixpath.join(parent.rstrip("/") or "/", name)

    async def _node_payload(self, node: Any, path: str) -> dict[str, Any]:
        readonly = bool(node.readonly)
        try:
            resolved = self._ctx().vfs.resolve(path)
        except Exception:  # noqa: BLE001 - 列表里的 provider 节点可能按路径解析失败
            resolved = None
        if resolved is not None:
            readonly = bool(resolved.readonly or node.readonly)
        content = node.content
        payload: dict[str, Any] = {
            "name": node.name,
            "path": path,
            "is_directory": bool(node.is_directory),
            "is_symbolic": bool(node.is_symbolic),
            "is_lazy": bool(node.is_lazy),
            "is_mount_point": bool(node.is_mount_point),
            "writable": bool(node.writable and not readonly),
            "removable": bool(node.removable and not readonly and not node.is_mount_point),
            "readonly": readonly,
            "description": str(node.description or ""),
            "meta": jsonable(node.meta or {}),
            "content_kind": content_kind(content) if content is not None else None,
            "size": content_size(content) if content is not None else None,
        }
        return payload

    def _new_job_id(self) -> str:
        while True:
            job_id = secrets.token_hex(4)
            if job_id not in self._jobs:
                return job_id

    def _evict_jobs(self) -> None:
        if len(self._jobs) <= self.cfg.max_jobs:
            return
        for job_id, job in list(self._jobs.items()):
            if len(self._jobs) <= self.cfg.max_jobs:
                return
            if job["state"] != "running":
                self._jobs.pop(job_id, None)


def _stream_safe_id(value: str) -> bool:
    text = str(value or "")
    return (
        bool(text)
        and len(text) <= 128
        and ".." not in text
        and all(char.isalnum() or char in "-_." for char in text)
    )


def _stream_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _stream_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _stream_str_list(value: Any) -> list[str]:
    if not isinstance(value, list | tuple | set | frozenset):
        return []
    return [str(item) for item in value]


def _stream_dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list | tuple):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _stream_manifest_segments(
    manifest: Mapping[str, Any], owner_id: str, limit: int
) -> tuple[list[dict[str, Any]], int]:
    """离线结果直接用 manifest 生成时间轴，不触碰 segment 目录。"""
    refs = [
        item for item in manifest.get("segments") or () if isinstance(item, Mapping)
    ]
    segments: list[dict[str, Any]] = []
    for raw in refs:
        segment_id = str(raw.get("segment_id") or "")
        if not segment_id or not _stream_safe_id(segment_id):
            continue
        frames = [item for item in raw.get("frames") or () if isinstance(item, str)]
        full = [item for item in raw.get("full_resolution") or () if isinstance(item, str)]
        start = _stream_int(raw.get("start_ms"), 0)
        end = _stream_int(raw.get("end_ms"), 0)
        segments.append(
            {
                "segment_id": segment_id,
                "vfs": f"stream://results/{owner_id}/segments/{segment_id}",
                "metadata_uri": str(
                    raw.get("metadata_uri")
                    or f"stream://results/{owner_id}/segments/{segment_id}/metadata.json"
                ),
                "start_ms": start,
                "end_ms": end,
                "duration_ms": max(0, end - start),
                "frame_count": len(frames),
                "full_resolution_count": len(full),
                "degraded": [],
                "missing": [],
            }
        )
    segments.sort(
        key=lambda item: (
            _stream_int(item.get("start_ms"), 0),
            _stream_int(item.get("end_ms"), 0),
            str(item.get("segment_id") or ""),
        )
    )
    total = len(segments)
    if len(segments) > limit:
        segments = segments[-limit:]
    return segments, total


def _stream_segment_index_from_meta(
    kind_dir: str,
    owner_id: str,
    segment_id: str,
    meta: Mapping[str, Any],
) -> dict[str, Any]:
    base = f"stream://{kind_dir}/{owner_id}/segments/{segment_id}"
    start = _stream_int(meta.get("start_ms"), 0)
    end = _stream_int(meta.get("end_ms"), 0)
    return {
        "segment_id": segment_id,
        "vfs": base,
        "metadata_uri": f"{base}/metadata.json",
        "start_ms": start,
        "end_ms": end,
        "duration_ms": max(0, end - start),
        "frame_count": _stream_int(meta.get("frame_count"), 0),
        "full_resolution_count": _stream_int(meta.get("full_resolution_count"), 0),
        "degraded": _stream_str_list(meta.get("degraded")),
        "missing": _stream_str_list(meta.get("missing")),
    }


def _stream_segment_index(
    kind_dir: str,
    owner_id: str,
    segment_id: str,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """时间轴只带标量；frames / asr / config 等由 ``stream.segment`` 按需读。"""
    base = f"stream://{kind_dir}/{owner_id}/segments/{segment_id}"
    timeline = _stream_dict(metadata.get("timeline"))
    frames = [item for item in metadata.get("frames") or () if isinstance(item, Mapping)]
    return {
        "segment_id": segment_id,
        "vfs": base,
        "metadata_uri": f"{base}/metadata.json",
        "start_ms": _stream_int(timeline.get("start_ms"), 0),
        "end_ms": _stream_int(timeline.get("end_ms"), 0),
        "duration_ms": max(
            0,
            _stream_int(timeline.get("end_ms"), 0)
            - _stream_int(timeline.get("start_ms"), 0),
        ),
        "frame_count": len(frames),
        "full_resolution_count": sum(
            1 for frame in frames if frame.get("full_resolution")
        ),
        "degraded": _stream_str_list(metadata.get("degraded")),
        "missing": _stream_str_list(metadata.get("missing")),
    }


def _stream_segment_payload(
    kind_dir: str,
    owner_id: str,
    segment_id: str,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    base = f"stream://{kind_dir}/{owner_id}/segments/{segment_id}"
    timeline = _stream_dict(metadata.get("timeline"))
    payload = dict(metadata)
    payload["segment_id"] = segment_id
    payload["vfs"] = base
    payload["metadata_uri"] = f"{base}/metadata.json"
    payload["timeline"] = timeline
    payload["start_ms"] = _stream_int(timeline.get("start_ms"), 0)
    payload["end_ms"] = _stream_int(timeline.get("end_ms"), 0)
    payload["duration_ms"] = max(0, payload["end_ms"] - payload["start_ms"])
    payload["config"] = _stream_dict(metadata.get("config"))
    payload["processing"] = _stream_dict(metadata.get("processing"))
    payload["acoustics"] = _stream_dict(metadata.get("acoustics"))
    payload["asr"] = _stream_dict_list(metadata.get("asr"))
    payload["asr_text"] = _stream_asr_text(payload["asr"])

    contact = metadata.get("contact_sheet")
    if isinstance(contact, Mapping) and contact.get("file"):
        payload["contact_sheet_uri"] = f"{base}/{contact['file']}"
    else:
        payload["contact_sheet_uri"] = None

    summary = metadata.get("summary")
    payload["summary_uri"] = f"{base}/{summary}" if summary else None

    frames: list[dict[str, Any]] = []
    for raw in metadata.get("frames") or ():
        if not isinstance(raw, Mapping):
            continue
        frame = dict(raw)
        file = frame.get("file")
        if file:
            frame["uri"] = f"{base}/{file}"
        full = frame.get("full_resolution")
        frame["full_resolution_uri"] = f"{base}/{full}" if full else None
        frames.append(frame)
    payload["frames"] = frames
    return payload


def _stream_asr_text(slots: list[dict[str, Any]]) -> str:
    pieces: list[str] = []
    for slot in slots:
        start = _stream_int(slot.get("start_ms"), 0)
        end = _stream_int(slot.get("end_ms"), 0)
        status = str(slot.get("status") or "")
        text = str(slot.get("text") or "").strip()
        if text:
            pieces.append(f"[{start}-{end}ms] {text}")
        elif status == "failed":
            pieces.append(f"[{start}-{end}ms ASR失败] {slot.get('error') or ''}".strip())
        elif status == "partial":
            pieces.append(f"[{start}-{end}ms ASR待补]")
    return " / ".join(pieces)


__all__ = ["MonitorRealm", "MonitorRealmConfig", "ACTION_SET"]
