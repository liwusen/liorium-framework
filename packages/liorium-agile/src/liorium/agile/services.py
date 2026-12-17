"""宿主侧的 Agile 服务：VFS / push / 日志 / Processor（worker 经 RPC 调用）。

所有方法都在 Agent 的事件循环里执行（控制通道读循环把 ``rpc`` 帧投递过来）。
这些方法只认**可序列化**参数：模块不能把宿主 Python callable 递进来（明确不兼容项）。
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from liorium.core.log import get_logger
from liorium.vfs import VfsNode

from .models import NodeView, decode_content, encode_content

if TYPE_CHECKING:  # pragma: no cover - 只为类型
    from .runtime import AgileRuntime

LEVEL_MAP = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}
_BUFFER_SIZE = 1000


class AgileLogStore:
    """有界内存环形缓冲（首版不要求持久日志数据库）。"""

    def __init__(self, maxlen: int = _BUFFER_SIZE) -> None:
        self._lines: deque[dict[str, Any]] = deque(maxlen=int(maxlen))

    def add(self, level: str, message: str) -> None:
        self._lines.append(
            {
                "timestamp": time.time(),
                "level": str(level).upper(),
                "message": str(message),
            }
        )

    def lines(self, level: str | None = None) -> list[dict[str, Any]]:
        if not level:
            return list(self._lines)
        threshold = LEVEL_MAP.get(str(level).upper(), 0)
        return [
            item for item in self._lines if LEVEL_MAP.get(item["level"], 0) >= threshold
        ]

    def format(self, level: str | None = None) -> str:
        rows = self.lines(level)
        if not rows:
            return "(暂无日志)"
        return "\n".join(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(item['timestamp']))}] "
            f"[{item['level']}] {item['message']}"
            for item in rows
        )


def normalize_path(path: Any) -> str:
    """URI 兼容：``faustbot://weather/state`` → ``/weather/state``；``agile://x`` → ``/agile/x``。"""
    text = str(path or "").strip()
    if text.startswith("faustbot://"):
        text = "/" + text[len("faustbot://") :]
    elif text.startswith("agile://"):
        text = "/agile/" + text[len("agile://") :].lstrip("/")
    if not text.startswith("/"):
        text = "/" + text
    return text


def node_view(node: VfsNode, path: str, *, cache_strategy: str = "") -> NodeView:
    return NodeView(
        path=path,
        name=node.name,
        description=node.description,
        meta=dict(node.meta),
        readonly=bool(node.readonly),
        writable=bool(node.writable),
        is_directory=bool(node.is_directory),
        cache_strategy=cache_strategy,
    )


class AgileServices:
    """worker RPC 的服务实现（一个 realm 一份）。"""

    def __init__(self, runtime: AgileRuntime) -> None:
        self.runtime = runtime
        self.log = get_logger("liorium.agile.services")

    # ------------------------------------------------------------------
    # 分发
    # ------------------------------------------------------------------

    async def dispatch(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> Any:
        handler = getattr(self, f"_rpc_{method.replace('.', '_')}", None)
        if handler is None:
            raise RuntimeError(f"未知 Agile RPC 方法: {method!r}")
        return await handler(dict(params or {}))

    # ------------------------------------------------------------------
    # VFS
    # ------------------------------------------------------------------

    async def _rpc_vfs_write(self, params: dict[str, Any]) -> None:
        await self.runtime.write_text_node(
            normalize_path(params.get("path")),
            decode_content(params.get("content")),
            description=str(params.get("description") or ""),
        )

    async def _rpc_vfs_read_text(self, params: dict[str, Any]) -> str | None:
        return await self.runtime.read_text_node(
            normalize_path(params.get("path")),
            default=params.get("default"),
        )

    async def _rpc_vfs_write_symbolic(self, params: dict[str, Any]) -> None:
        await self.runtime.mount_dynamic(
            normalize_path(params.get("path")),
            module=str(params.get("_module") or self.runtime.name),
            hook=str(params["hook"]),
            kind="content",
            writable=bool(params.get("writable")),
            search=bool(params.get("search", True)),
            description=str(params.get("description") or ""),
        )

    async def _rpc_vfs_set_write_handler(self, params: dict[str, Any]) -> None:
        await self.runtime.mount_dynamic(
            normalize_path(params.get("path")),
            module=str(params.get("_module") or self.runtime.name),
            hook=str(params["hook"]),
            kind="write",
            writable=True,
            search=False,
            description="",
        )

    async def _rpc_vfs_set_edit_handler(self, params: dict[str, Any]) -> None:
        await self.runtime.mount_dynamic(
            normalize_path(params.get("path")),
            module=str(params.get("_module") or self.runtime.name),
            hook=str(params["hook"]),
            kind="edit",
            writable=True,
            search=False,
            description="",
        )

    async def _rpc_vfs_delete(self, params: dict[str, Any]) -> None:
        await self.runtime.delete_node(
            normalize_path(params.get("path")),
            module=str(params.get("_module") or self.runtime.name),
        )

    # ------------------------------------------------------------------
    # push / 日志
    # ------------------------------------------------------------------

    async def _rpc_push(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self.runtime.module_push(params)

    async def _rpc_log(self, params: dict[str, Any]) -> None:
        level = str(params.get("level") or "INFO").upper()
        if level not in LEVEL_MAP:
            raise ValueError(f"非法日志级别: {level!r}")
        self.runtime.log_line(
            str(params.get("_module") or self.runtime.name),
            level,
            str(params.get("message") or ""),
        )

    # ------------------------------------------------------------------
    # Processor
    # ------------------------------------------------------------------

    async def _rpc_processor(self, params: dict[str, Any]) -> Any:
        from liorium.processor import get_processor_manager

        manager = get_processor_manager()
        bound = getattr(manager, "bound_loop", None)
        # 宿主可能已绑定到别的 loop（多租户）：只补首次绑定，绝不抢绑。
        if bound is None or bound() is None:
            manager.bind_loop()
        name = str(params.get("name") or "").strip()
        if not name:
            raise ValueError("processor 需要非空 name")
        instance_id = str(params.get("instance_id") or "").strip() or None
        require_kwargs: dict[str, Any] = {"config": dict(params.get("config") or {}) or None}
        if instance_id is not None:
            require_kwargs["instance_id"] = instance_id
        lease = manager.require(
            name,
            requirer=f"agile:{self.runtime.name}",
            **require_kwargs,
        )
        try:
            await lease.acquire()
            await lease.wait_until_ready(params.get("wait_timeout"))
            return await lease.invoke(params.get("data"), timeout=params.get("timeout"))
        finally:
            if lease._acquired and not lease._released:  # noqa: SLF001 - 协议对象无公开查询
                lease.release()

    async def _rpc_processor_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """查询 Processor 状态；多实例时必须显式/可判定，不再返回"碰巧第一个"。

        - 传 ``instance_id``：只返回该实例（不存在 → ``state=unknown``）；
        - 未传且只有一个实例：返回它（旧行为）；
        - 未传但有多个实例：有 shared 时返回 shared（旧默认实例语义），
          否则返回聚合 ``state=multiple`` + ``instances`` 列表。
        """
        from liorium.processor import get_processor_manager

        name = str(params.get("name") or "").strip()
        instance_id = str(params.get("instance_id") or "").strip() or None
        rows = [
            dict(item)
            for item in get_processor_manager().status()
            if str(item.get("name") or "") == name
        ]
        if not rows:
            unknown: dict[str, Any] = {"name": name, "state": "unknown"}
            if instance_id is not None:
                unknown["instance_id"] = instance_id
            return unknown
        if instance_id is not None:
            for row in rows:
                if str(row.get("instance_id") or "shared") == instance_id:
                    return row
            return {"name": name, "instance_id": instance_id, "state": "unknown"}
        if len(rows) == 1:
            return rows[0]
        for row in rows:
            if str(row.get("instance_id") or "shared") == "shared":
                return row
        return {"name": name, "state": "multiple", "instances": rows}

__all__ = [
    "AgileLogStore",
    "AgileServices",
    "LEVEL_MAP",
    "decode_content",
    "encode_content",
    "node_view",
    "normalize_path",
]
