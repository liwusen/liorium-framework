"""Araya 每轮维护的临时 ``LioriumAgent`` 封装与内部工具 realm。"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from liorium.core.log import get_logger
from liorium.vfs import VfsMount

from .loop import (
    MAX_STEPS,
    MAX_TIMEOUT_SECONDS,
    ArayaLoopError,
    ArayaTimeoutError,
    _map_agent_error,
)
from .prompt import MAINTENANCE_SYSTEM_PROMPT
from .tools import ArayaToolContext, build_araya_tools

log = get_logger("liorium.memory.araya.agent")


class ArayaToolRealm:
    """单轮维护内部 realm：提供 Araya 工具与只读 ``/memories`` 投影。

    不注册到父 ``RealmManager``；每次运行随临时 ``LioriumAgent`` 创建。
    """

    id = "araya"
    requires: tuple[str, ...] = ()
    state_scope = "agent"
    instance_scope = "agent"

    def __init__(self, tool_ctx: ArayaToolContext) -> None:
        self.tool_ctx = tool_ctx
        self.ctx: Any = None
        self._tools: list[Any] | None = None

    def tools(self) -> list[Any]:
        if self._tools is None:
            self._tools = build_araya_tools(self.tool_ctx)
        return self._tools

    def prompt_fragment(self) -> str:
        return ""

    def middleware(self) -> list[Any]:
        return []

    def mounts(self) -> dict[str, VfsMount]:
        """只读投影父 ``MemoryRealm`` 的 ``/memories``，供 ``mm_bridge`` 解析引用。"""
        parent = self.tool_ctx.realm.mounts().get("/memories")
        if parent is None:
            raise RuntimeError("父 MemoryRealm 没有 /memories 挂载")
        if parent.vfs is None:
            raise RuntimeError("父 MemoryRealm 的 /memories 挂载缺少 VFS")
        return {
            "/memories": VfsMount(
                prefix="/memories",
                vfs=parent.vfs,
                readonly=True,
                description="记忆库只读投影（多模态引用解析）",
            )
        }

    async def start(self, ctx: Any) -> None:
        self.ctx = ctx

    async def stop(self, ctx: Any) -> None:
        self.ctx = None


class _StaticToolRealm(ArayaToolRealm):
    """兼容 ``run_tool_loop`` 的固定工具 realm（无挂载）。"""

    def __init__(self, tools: list[Any]) -> None:
        super().__init__(tool_ctx=None)  # type: ignore[arg-type]
        self._tools = list(tools)

    def mounts(self) -> dict[str, VfsMount]:
        return {}


def _safe_fragment(value: Any) -> str:
    text = "".join(
        ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(value or "")
    )
    return text[:64] or "run"


def _resolve_model_factory(parent_ctx: Any) -> Callable[[str], Any]:
    factory = getattr(parent_ctx, "chat_model_factory", None)
    if callable(factory):

        def _factory(_label: str) -> Any:
            model = factory()
            if model is None:
                raise ArayaLoopError("没有可用的主模型（ctx.chat_model）")
            return model

        return _factory

    model = getattr(parent_ctx, "chat_model", None)
    if model is None:
        raise ArayaLoopError("没有可用的主模型（ctx.chat_model）")
    return lambda _label: model


def _agent_options(parent_ctx: Any | None) -> tuple[Any, str, str | None]:
    """返回 ``(images, model_label, api_format)``；父上下文缺省时用安全默认。"""
    spec = getattr(parent_ctx, "agent_spec", None) if parent_ctx is not None else None
    images = getattr(spec, "images", None) if spec is not None else None
    model_label = str(getattr(spec, "model", None) or "araya") if spec is not None else "araya"
    api_format = getattr(parent_ctx, "api_format", None) if parent_ctx is not None else None
    return images, model_label, api_format


async def _collect_events(
    iterator: AsyncIterator[Any],
    *,
    entry_id: str,
    max_steps: int,
) -> str:
    final_parts: list[str] = []
    while True:
        try:
            event = await iterator.__anext__()
        except StopAsyncIteration as exc:
            raise ArayaLoopError("维护回合事件流提前结束") from exc
        etype = str(getattr(event, "type", "") or "")
        if etype == "delta":
            content = event.get("content") if hasattr(event, "get") else None
            if content:
                final_parts.append(str(content))
        elif etype == "tool_start":
            final_parts.clear()
        elif etype == "done":
            return "".join(final_parts)
        elif etype == "error":
            raise _map_agent_error(str(event.get("error") or ""), max_steps=max_steps)
        elif etype == "interrupted":
            reason = str(event.get("reason") or "interrupted")
            raise ArayaLoopError(f"维护回合被中断: {reason}")
        elif etype == "input":
            state = str(event.get("state") or "")
            if str(event.get("id") or "") == entry_id and state in {"dropped", "expired"}:
                raise ArayaLoopError(f"维护指令未被执行（input {state}）")


async def _close_agent_quietly(agent: Any) -> None:
    """shield 关闭子 Agent；即使当前任务已取消也等 close() 真正完成。"""
    close_task = asyncio.ensure_future(agent.close())
    cancelled = False
    logged = False
    try:
        while not close_task.done():
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception as exc:  # noqa: BLE001 - 关闭失败只记录，不掩盖本轮结果
                logged = True
                log.warning("关闭 Araya 子 Agent 失败: %s: %s", type(exc).__name__, exc)
                break
        if close_task.done() and not close_task.cancelled():
            exc = close_task.exception()
            if exc is not None and not logged:
                log.warning("关闭 Araya 子 Agent 失败: %s: %s", type(exc).__name__, exc)
    finally:
        if not close_task.done():
            close_task.cancel()
            with contextlib.suppress(BaseException):
                await close_task
    if cancelled:
        raise asyncio.CancelledError


async def _cleanup_dir(path: Path) -> None:
    if not path.exists():
        return
    for attempt in range(5):
        with contextlib.suppress(Exception):
            await asyncio.to_thread(shutil.rmtree, path, True)
        if not path.exists():
            return
        gc.collect()
        await asyncio.sleep(0.05 * (attempt + 1))
    if path.exists():
        log.warning("清理 Araya 临时目录失败: %s", path)


async def _run_agent_turn(
    *,
    run_id: str,
    run_dir: Path,
    artifact_store: Any,
    realm: ArayaToolRealm,
    model_factory: Callable[[str], Any],
    system_prompt: str,
    instruction: str,
    max_steps: int,
    timeout: float,
    images: Any = None,
    model_label: str = "araya",
    api_format: str | None = None,
) -> str:
    # 延迟导入：liorium-memory 不在模块顶层依赖 liorium.agent / OutputStore。
    from liorium.agent import (
        AgentSpec,
        Bucket,
        ImageOptions,
        Limits,
        LioriumAgent,
        RealmSpec,
    )

    agent_id = f"araya-{_safe_fragment(run_id)}"
    spec = AgentSpec(
        id=agent_id,
        inbox_dir=run_dir,
        model=str(model_label or "araya"),
        prompt_sources=(),
        realms=(RealmSpec(id="araya"),),
        limits=Limits(max_turns=int(max_steps), context_window=0),
        images=images if images is not None else ImageOptions(),
        boot=None,
    )
    agent = LioriumAgent(
        spec=spec,
        model_factory=model_factory,
        realm_factories={"araya": lambda _spec, _realm=realm: _realm},
        artifacts=artifact_store,
        api_format=api_format,
        system_prompt_override=str(system_prompt or ""),
    )
    entry_id = f"araya:{run_id}"
    subscription: Any = None
    try:
        async with asyncio.timeout(float(timeout)):
            await agent.start()
            realm_record = agent.realms.record("araya")
            if getattr(realm_record, "state", None) != "running":
                raise ArayaLoopError(
                    "内部 Araya 工具 realm 启动失败: "
                    f"{getattr(realm_record, 'error', '') or 'unknown'}"
                )
            subscription = agent.stream(ids=[entry_id])
            iterator = subscription.__aiter__()
            agent.push(
                str(instruction or ""),
                id=entry_id,
                bucket=Bucket.MAJOR,
                origin="araya",
            )
            return await _collect_events(
                iterator, entry_id=entry_id, max_steps=int(max_steps)
            )
    except ArayaTimeoutError:
        raise
    except TimeoutError as exc:
        raise ArayaTimeoutError(f"维护循环超时（{float(timeout):.1f} 秒）") from exc
    finally:
        if subscription is not None:
            with contextlib.suppress(BaseException):
                await subscription.aclose()
        await _close_agent_quietly(agent)
        await _cleanup_dir(run_dir)


async def run_araya_agent(
    parent_ctx: Any,
    tool_ctx: ArayaToolContext,
    *,
    system_prompt: str = MAINTENANCE_SYSTEM_PROMPT,
    instruction: str,
    max_steps: int = MAX_STEPS,
    timeout: float = MAX_TIMEOUT_SECONDS,
) -> str:
    """用临时 ``LioriumAgent`` 跑一轮 Araya 维护，返回最终文本。"""
    if int(max_steps) <= 0:
        raise ValueError("max_steps 必须大于 0")
    if float(timeout) <= 0:
        raise ValueError("timeout 必须大于 0")
    model_factory = _resolve_model_factory(parent_ctx)
    images, model_label, api_format = _agent_options(parent_ctx)

    from liorium.agent.runtime.output_store import OutputStore

    run_id = str(tool_ctx.run_id or f"run-{time.time_ns()}")
    run_dir = Path(
        tempfile.mkdtemp(prefix=f"liorium-araya-{_safe_fragment(run_id)}-")
    )
    try:
        artifact_store = getattr(parent_ctx, "artifacts", None)
        if artifact_store is None:
            artifact_store = OutputStore(root=run_dir / "artifacts")
        tool_ctx.artifacts = artifact_store
        realm = ArayaToolRealm(tool_ctx)
        return await _run_agent_turn(
            run_id=run_id,
            run_dir=run_dir,
            artifact_store=artifact_store,
            realm=realm,
            model_factory=model_factory,
            system_prompt=system_prompt,
            instruction=instruction,
            max_steps=int(max_steps),
            timeout=float(timeout),
            images=images,
            model_label=model_label,
            api_format=api_format,
        )
    except BaseException:
        await _cleanup_dir(run_dir)
        raise


async def run_tools_with_agent(
    chat_model: Any,
    tools: list[Any],
    *,
    system_prompt: str,
    instruction: str,
    max_steps: int = MAX_STEPS,
    timeout: float = MAX_TIMEOUT_SECONDS,
) -> str:
    """兼容 ``run_tool_loop``：把固定工具列表交给临时 ``LioriumAgent``。"""
    if chat_model is None:
        raise ArayaLoopError("没有可用的主模型（ctx.chat_model）")
    if int(max_steps) <= 0:
        raise ValueError("max_steps 必须大于 0")
    if float(timeout) <= 0:
        raise ValueError("timeout 必须大于 0")

    from liorium.agent.runtime.output_store import OutputStore

    run_id = f"loop-{time.time_ns()}"
    run_dir = Path(
        tempfile.mkdtemp(prefix=f"liorium-araya-{_safe_fragment(run_id)}-")
    )
    try:
        artifact_store = OutputStore(root=run_dir / "artifacts")
        realm = _StaticToolRealm(list(tools))
        return await _run_agent_turn(
            run_id=run_id,
            run_dir=run_dir,
            artifact_store=artifact_store,
            realm=realm,
            model_factory=lambda _label: chat_model,
            system_prompt=system_prompt,
            instruction=instruction,
            max_steps=int(max_steps),
            timeout=float(timeout),
        )
    except BaseException:
        await _cleanup_dir(run_dir)
        raise


__all__ = [
    "ArayaToolRealm",
    "run_araya_agent",
    "run_tools_with_agent",
]
