"""``AgileRealm``：Agent 可编程模块能力包 + ``agile`` / ``equeue`` execute 代理。

把一个 Agent 的 Agile 子功能收在一处：

- 模块目录 / storage / limits / muted / digests（``<inbox_dir>/agile/``）；
- 每模块一个常驻 worker 的监督（``runtime.py``）；
- VFS 投影（``/agile/status``、``/agile/{name}/status|log|...``、模块自己的节点）；
- 入站闸门（``push.py``）与 muted 摘要；
- execute 里的 ``agile``（管理）与 ``equeue``（队列查询 / 撤回）两个代理；
- ``agileOperate`` 工具（与 execute 代理共用同一管理实现，不复制业务逻辑）。
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
import time
from importlib import resources
from typing import Any

from liorium.core.log import get_logger
from liorium.core.types import Text
from liorium.realm_base import BaseRealm, realm_tool
from liorium.vfs import VirtualFileSystem, VfsMount, VfsNode

from .models import BUCKETS
from .push import AgilePushGateway
from .runtime import AgileError, AgileRuntime

log = get_logger("liorium.agile.realm")

AGILE_REALM_ID = "agile"
DOCS_PREFIX = "/docs/agile"
DOC_URI = "agent://docs/agile/AGILE.md"
_CAPABILITY = "core.execute"
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
_DIGEST_INTERVAL = 30.0


def _safe(text: str) -> str:
    return _SAFE_NAME.sub("_", str(text or "").strip()) or "entry"


class AgileAdmin:
    """``agile`` execute 代理与 ``agileOperate`` 工具共用的管理实现。"""

    def __init__(self, realm: "AgileRealm") -> None:
        self._realm = realm

    def _runtime(self) -> AgileRuntime:
        runtime = self._realm.runtime
        if runtime is None:
            raise AgileError("AgileRealm 未启动")
        return runtime

    async def install(self, name: str, source: str) -> dict[str, Any]:
        """校验并原子写入模块源码，然后直接生效（reload 若已加载）。"""
        return await self._runtime().install(name, source)

    async def list(self) -> list[dict[str, Any]]:
        return self._runtime().list_status()

    async def status(self, name: str) -> str:
        return self._runtime().format_status(str(name))

    async def overview(self) -> str:
        return self._runtime().format_overview()

    async def load(self, name: str) -> dict[str, Any]:
        return await self._runtime().load(str(name))

    async def reload(self, name: str) -> dict[str, Any]:
        return await self._runtime().reload(str(name))

    async def unload(self, name: str) -> dict[str, Any]:
        return await self._runtime().unload(str(name))

    async def enable(self, name: str) -> dict[str, Any]:
        return await self._runtime().enable(str(name))

    async def disable(self, name: str) -> dict[str, Any]:
        return await self._runtime().disable(str(name))

    async def limit(self, name: str, value: int | str) -> dict[str, Any]:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "message": f"limit 需要整数（每分钟上限），得到 {value!r}",
            }
        return await self._runtime().set_limit(str(name), number)

    async def logs(self, name: str, level: str | None = None) -> str:
        return self._runtime().logs_text(str(name), level)


class AgileRealm(BaseRealm):
    """一个 Agent 的 Agile 模块能力包。"""

    id = AGILE_REALM_ID
    # execute 的可编程模块代理由 core realm 提供；core 不 import 本包。
    requires = ["core"]
    instance_scope = "agent"
    state_scope = "agent"
    context_every = 0

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        self.runtime: AgileRuntime | None = None
        self.admin = AgileAdmin(self)
        self._gateway: AgilePushGateway | None = None
        self._digest_task: asyncio.Task[Any] | None = None
        self._digest_counter = itertools.count(1)
        self._muted: dict[str, list[Any]] = {}
        self._mute_listener: Any = None
        self._event_task: asyncio.Task[Any] | None = None
        self._registry: Any = None
        self._docs_vfs: VirtualFileSystem | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        ctx = self.ctx
        if ctx is None:  # pragma: no cover - BaseRealm.start 保证
            raise AgileError("AgileRealm 还没有 ctx")
        inbox = ctx.inbox_dir or ctx.workspace_root
        if inbox is None:
            raise AgileError("AgileRealm 需要 inbox_dir / workspace_root 来定位模块目录")
        base_dir = self._base_dir(inbox)
        self.runtime = AgileRuntime(
            name=self.id,
            base_dir=base_dir,
            max_inflight=self._int_option("max_inflight", 8, minimum=1),
            max_restarts=self._int_option("max_restarts", 3, minimum=0),
            start_timeout=self._float_option("start_timeout", 20.0, minimum=1.0),
            max_escalate_bucket=self._escalate_ceiling(),
        )
        self.runtime.bind(ctx)
        await self.runtime.start()
        try:
            self._install_push_ports()
            self._register_execute_modules()
            self._install_event_source()
        except Exception:
            self._remove_event_source()
            self._remove_push_ports()
            await self.runtime.close()
            self.runtime = None
            raise
        interval = self._float_option("digest_interval", _DIGEST_INTERVAL, minimum=1.0)
        self._digest_task = ctx.spawn(
            self._digest_loop(interval), name=f"agile-digest:{self.id}"
        )
        log.info(
            "AgileRealm 启动: 模块目录=%s worker=%d",
            base_dir,
            len(self.runtime.workers),
        )

    async def on_stop(self) -> None:
        task, self._digest_task = self._digest_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        with contextlib.suppress(Exception):
            # Agent close() 先置 _closed 再停 realm：这里只落盘，不再投递。
            await self.flush_digests(deliver=False)
        task, self._event_task = self._event_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        self._unregister_execute_modules()
        self._remove_push_ports()
        runtime, self.runtime = self.runtime, None
        if runtime is not None:
            await runtime.close()

    # ------------------------------------------------------------------
    # 四件套
    # ------------------------------------------------------------------

    def mounts(self) -> dict[str, VfsMount]:
        """把随包发布的完整作者文档挂到 ``agent://docs/agile``。"""
        if self._docs_vfs is None:
            try:
                text = (
                    resources.files("liorium.agile")
                    .joinpath("docs", "AGILE.md")
                    .read_text(encoding="utf-8")
                )
            except (FileNotFoundError, ModuleNotFoundError) as exc:
                raise AgileError(f"Agile 文档缺失: docs/AGILE.md: {exc}") from exc
            vfs = VirtualFileSystem(root_name="agile-docs", owner_id="agile:docs")
            vfs.root.children["AGILE.md"] = VfsNode(
                name="AGILE.md",
                content=Text(text),
                description="Agile 模块完整作者文档",
            )
            self._docs_vfs = vfs
        return {
            DOCS_PREFIX: VfsMount(
                prefix=DOCS_PREFIX,
                vfs=self._docs_vfs,
                readonly=True,
                description="Agile 模块完整作者文档（AGILE.md）",
            )
        }

    def prompt_fragment(self) -> str:
        return (
            "Agile 模块（每个已加载模块一个常驻子进程；可编程扩展 VFS / 定时 / 事件）：\n"
            f"- 完整作者 API：`{DOC_URI}`（VFS 只读）。\n"
            f"- 管理：`agileOperate(action=...)`，action = list / load / reload / unload / "
            "enable / disable / status / limit。\n"
            "- execute 里可编程管理：`await agile.install(name, source)` / `await agile.list()` / "
            "`await agile.status(name)` / `await agile.reload(name)` 等。\n"
            "- 队列：`await equeue.list()` 看所有 pending（含 Inbox / AUTO / Agile）；"
            "`await equeue.mute(id, reason=..., group=...)` 撤回尚未物化的条目。\n"
            "- 状态镜像：`agile://status`、`agile://{name}/status`、"
            "`agile://{name}/log/all`、`agile://{name}/log/errors`、"
            "`agile://muted/...`、`agile://digests/...`。"
        )

    @realm_tool
    async def agileOperate(
        self, action: str, name: str = "", value: str = ""
    ) -> str:
        """管理 Agile 模块（Agent 可编程的轻量扩展模块）。

        Agile 模块是放在 ``<inbox>/agile/modules/{name}.py`` 的单文件，能力限于 VFS
        内容/写/编辑节点、定时任务、事件、日志、模块级 KV storage 与 Processor。
        每模块运行在独立常驻子进程；状态见 ``agile://status`` 与
        ``agile://{name}/status``；完整作者 API 见 ``agent://docs/agile/AGILE.md``。

        Args:
            action (str): list / load / reload / unload / enable / disable / status / limit
            name (str): 模块名（list 可留空）
            value (str): 仅 limit 使用，每分钟触发上限（0 或负数 = 不限制）
        """
        act = str(action or "").strip().lower()
        module = str(name or "").strip()
        if act == "list":
            return await self.admin.overview()
        if not module:
            return "错误: 该操作需要指定模块名 (name)"
        if act == "status":
            return await self.admin.status(module)
        if act == "limit":
            result = await self.admin.limit(module, value)
            return str(result.get("message"))
        handler = {
            "load": self.admin.load,
            "reload": self.admin.reload,
            "unload": self.admin.unload,
            "enable": self.admin.enable,
            "disable": self.admin.disable,
        }.get(act)
        if handler is None:
            return (
                f"未知操作: {act}"
                "（支持 list/load/reload/unload/enable/disable/status/limit）"
            )
        result = await handler(module)
        return str(result.get("message"))

    # ------------------------------------------------------------------
    # execute 代理
    # ------------------------------------------------------------------

    def _register_execute_modules(self) -> None:
        ctx = self.ctx
        assert ctx is not None
        registry = ctx.capability(_CAPABILITY)
        try:
            registry.register("agile", "agile", self._agile_methods())
            registry.register("agile", "equeue", self._equeue_methods())
        except Exception:
            registry.unregister("agile")
            raise
        self._registry = registry

    def _unregister_execute_modules(self) -> None:
        registry, self._registry = self._registry, None
        if registry is not None:
            with contextlib.suppress(Exception):
                registry.unregister("agile")

    def _agile_methods(self) -> dict[str, Any]:
        return {
            "install": self.admin.install,
            "list": self.admin.list,
            "status": self.admin.status,
            "load": self.admin.load,
            "reload": self.admin.reload,
            "unload": self.admin.unload,
            "enable": self.admin.enable,
            "disable": self.admin.disable,
            "limit": self.admin.limit,
            "logs": self.admin.logs,
        }

    def _equeue_methods(self) -> dict[str, Any]:
        return {"list": self.equeue_list, "mute": self.equeue_mute}

    async def equeue_list(self) -> list[dict[str, Any]]:
        """所有 pending 位置（Agile 等待 / 处理中、Inbox、AUTO Context）。"""
        queues = self._host_queues()
        return queues.list()

    async def equeue_mute(
        self, id: str, reason: str = "", group: str = "manual"
    ) -> dict[str, Any]:
        """按 ID 原子撤回 pending；已物化 / 已进 ``start.inputs`` 明确拒绝。"""
        queues = self._host_queues()
        return await queues.mute(str(id), reason=str(reason or ""), group=str(group or "manual"))

    # ------------------------------------------------------------------
    # push / muted
    # ------------------------------------------------------------------

    def _install_push_ports(self) -> None:
        host = getattr(self.ctx, "host", None)
        if host is None or not hasattr(host, "set_push_gateway"):
            log.info("宿主没有 push gateway 端口：Agile 模块照常运行，onPush 不生效")
            return
        self._gateway = AgilePushGateway(self.runtime, self)  # type: ignore[arg-type]
        host.set_push_gateway(self._gateway)
        if hasattr(host, "add_queue_source"):
            host.add_queue_source(self._gateway)
        if hasattr(host, "on_mute"):
            self._mute_listener = host.on_mute(self.record_muted)

    def _remove_push_ports(self) -> None:
        host = getattr(self.ctx, "host", None)
        gateway, self._gateway = self._gateway, None
        if host is None or gateway is None:
            return
        if hasattr(host, "clear_push_gateway"):
            host.clear_push_gateway(gateway)
        if hasattr(host, "remove_queue_source"):
            host.remove_queue_source(gateway.name)
        if self._mute_listener is not None:
            with contextlib.suppress(Exception):
                self._mute_listener()
            self._mute_listener = None

    # ------------------------------------------------------------------
    # 出站事件监听（onEvent）
    # ------------------------------------------------------------------

    def _install_event_source(self) -> None:
        """订阅宿主只读事件流；没有该端口时 onEvent 不生效（其余照常）。"""
        ctx = self.ctx
        host = getattr(ctx, "host", None) if ctx is not None else None
        subscribe = getattr(host, "subscribe_events", None)
        if subscribe is None:
            log.info("宿主没有事件订阅端口：Agile onEvent 不生效")
            return
        assert ctx is not None
        self._event_task = ctx.spawn(
            self._event_loop(subscribe), name=f"agile-events:{self.id}"
        )

    def _remove_event_source(self) -> None:
        task, self._event_task = self._event_task, None
        if task is not None:
            task.cancel()

    async def _event_loop(self, subscribe: Any) -> None:
        """把事件流转给 runtime 的 per-module 有界队列；这里不等待任何模块。

        快照/丢弃都在 ``runtime.dispatch_event`` 内完成；监听断掉只记日志，
        不影响 Agent 的事件流。
        """
        try:
            async for event in subscribe():
                runtime = self.runtime
                if runtime is None:
                    return
                try:
                    runtime.dispatch_event(event)
                except Exception as exc:  # noqa: BLE001 - 单帧失败不掐断监听
                    log.error(
                        "Agile 事件分发失败（已跳过该帧）: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 只读监听失败不能影响 Agent
            log.error("Agile 事件监听中断: %s: %s", type(exc).__name__, exc)

    async def record_muted(self, record: Any) -> bool:
        """muted 原文写 VFS + 磁盘；成功返回 ``True``（失败时 gateway 回退 Continue）。"""
        ctx = self.ctx
        runtime = self.runtime
        if ctx is None or runtime is None:
            return False
        module = str(record.extra.get("module") or record.source or "queue")
        relative = f"{_safe(module)}/{_safe(record.id)}.json"
        payload = record.as_dict()
        payload["module"] = module
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        try:
            await ctx.vfs.write_async(f"/agile/muted/{relative}", Text(text))
            target = runtime.muted_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 - 写失败由调用方回退 Continue
            log.error("muted 记录写入失败: %s: %s", record.id, exc)
            return False
        self._muted.setdefault(record.group or "muted", []).append(record)
        return True

    async def flush_digests(self, *, deliver: bool = True) -> int:
        """把累积的 muted 记录做确定性分组摘要，并从**内部路径**投递 ENVIRONMENT。

        ``deliver=False``（Agent 正在关闭）只写 VFS / 磁盘，不 push。
        """
        if not self._muted:
            return 0
        pending, self._muted = self._muted, {}
        host = getattr(self.ctx, "host", None) if self.ctx is not None else None
        runtime = self.runtime
        delivered = 0
        for group in sorted(pending):
            records = pending[group]
            if not records:
                continue
            text = format_digest(group, records)
            if runtime is not None:
                with contextlib.suppress(Exception):
                    await self.ctx.vfs.write_async(  # type: ignore[union-attr]
                        f"/agile/digests/{_safe(group)}.md", Text(text)
                    )
                    target = runtime.digests_dir / f"{_safe(group)}.md"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text, encoding="utf-8")
            if deliver and host is not None and hasattr(host, "push_internal"):
                try:
                    host.push_internal(
                        text,
                        id=f"agile:digest:{_safe(group)}:{next(self._digest_counter)}",
                        bucket="environment",
                        origin="agile:digest",
                    )
                    delivered += 1
                except Exception as exc:  # noqa: BLE001 - 摘要失败不影响 Agent
                    log.error("muted 摘要投递失败: %s", exc)
        return delivered

    async def _digest_loop(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.flush_digests()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 摘要循环不能死
                log.error("muted 摘要循环异常: %s", exc)

    # ------------------------------------------------------------------
    # 配置 / 工具
    # ------------------------------------------------------------------

    def _host_queues(self) -> Any:
        host = getattr(self.ctx, "host", None)
        queues = getattr(host, "queues", None) if host is not None else None
        if queues is None:
            raise AgileError("宿主没有队列端口（equeue 需要装配进 Agent）")
        return queues

    def _base_dir(self, inbox: Any) -> Any:
        from pathlib import Path

        raw = self.config.get("dir")
        if raw:
            return Path(str(raw)).expanduser()
        return Path(inbox) / "agile"

    def _int_option(self, key: str, default: int, *, minimum: int) -> int:
        raw = self.config.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise AgileError(f"agile 配置 {key!r} 需要整数，收到 {raw!r}")
        if raw < minimum:
            raise AgileError(f"agile 配置 {key!r} 不能小于 {minimum}，收到 {raw!r}")
        return raw

    def _float_option(self, key: str, default: float, *, minimum: float) -> float:
        raw = self.config.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise AgileError(f"agile 配置 {key!r} 需要数字，收到 {raw!r}")
        if float(raw) < minimum:
            raise AgileError(f"agile 配置 {key!r} 不能小于 {minimum}，收到 {raw!r}")
        return float(raw)

    def _escalate_ceiling(self) -> str:
        raw = str(self.config.get("max_escalate_bucket") or "major").strip().lower()
        if raw not in BUCKETS:
            raise AgileError(
                f"agile 配置 max_escalate_bucket 非法: {raw!r}（允许: {' / '.join(BUCKETS)}）"
            )
        return raw


def format_digest(group: str, records: list[Any]) -> str:
    """确定性分组摘要（不调用后台 LLM；只做统计与引用）。"""
    origins: dict[str, int] = {}
    reasons: dict[str, int] = {}
    stamps: list[float] = []
    references: list[str] = []
    for record in records:
        origins[record.origin] = origins.get(record.origin, 0) + 1
        reason = str(record.reason or "").strip() or "(未说明)"
        reasons[reason] = reasons.get(reason, 0) + 1
        if record.at:
            stamps.append(float(record.at))
        module = _safe(str(record.extra.get("module") or record.source or "queue"))
        references.append(f"agent://agile/muted/{module}/{_safe(record.id)}.json")
    lines = [
        f"[agile muted 摘要] group={group}",
        f"count: {len(records)}",
    ]
    if stamps:
        lines.append(
            "时间范围: "
            + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(min(stamps)))
            + " ~ "
            + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(stamps)))
        )
    lines.append(
        "来源: " + ", ".join(f"{key}×{value}" for key, value in sorted(origins.items()))
    )
    lines.append(
        "原因: " + ", ".join(f"{key}×{value}" for key, value in sorted(reasons.items()))
    )
    lines.append("记录:")
    lines.extend(f"- {item}" for item in sorted(references))
    return "\n".join(lines)


__all__ = ["AGILE_REALM_ID", "AgileAdmin", "AgileRealm", "format_digest"]
