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
        }

    # -- 生命周期 -------------------------------------------------------

    async def on_start(self) -> None:
        self._jobs.clear()

    async def on_stop(self) -> None:
        for job in self._jobs.values():
            if job["state"] == "running":
                job["state"] = "cancelled"
                job["finished_at"] = now_ms()
        self._jobs.clear()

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


__all__ = ["MonitorRealm", "MonitorRealmConfig", "ACTION_SET"]
