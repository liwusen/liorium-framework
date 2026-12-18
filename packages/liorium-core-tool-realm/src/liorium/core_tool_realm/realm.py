"""``CoreToolRealm`` —— 核心工具（read / write / edit / search / find / execute / remove / job）的 realm。

分工（两个包都保留）：

- ``liorium-core-tool``：工具实现、``ToolRuntime``（路径解析 / VFS 读写 / 进程端口）；
- 本包：把同一批工具装成**能力包**。工具不再由 Agent 隐式添加，用户写
  ``RealmSpec(id="core")`` 才装、``/realm disable core`` 就撤。

实例作用域 ``instance_scope="agent"``：本 realm 只有只读文档挂载、没有外部连接、没有
持久状态，每个 Agent（含子代理）各建一份是安全的；子代理因此可以用 ``toolsets`` 拿到
不同的子集。

工具子集的来源（先到先得）：

1. ``RealmSpec.config["tools"]``（显式配置，可序列化，进指纹）；
2. ``RealmContext.agent_spec.toolsets["default"]``（``AgentSpec`` 未改动时的既有语义）；
3. 都没有 ⇒ 六个全给。

未知工具名由 ``build_core_tools`` 抛 ``ValueError``（不静默跳过）：realm 会标 ``failed``，
原因留在 ``status().realms[*].error`` 里，CLI 的 ``/realm`` 能看到。
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any, Sequence

from liorium.core.errors import RealmError
from liorium.core.media import MediaKind, supported_media_kinds
from liorium.core_tool.runner.modules import ExecuteModuleRegistry
from liorium.core_tool.tools import CORE_TOOL_NAMES, build_core_tools
from liorium.core.types import Text
from liorium.realm_base import BaseRealm
from liorium.vfs import VirtualFileSystem, VfsMount, VfsNode

CORE_REALM_ID = "core"
"""realm id（固定：``RealmManager`` 要求工厂返回的实例 id 与 spec 一致）。"""

DOCS_PREFIX = "/docs/core"
"""工具文档挂载点（``agent://docs/core``）。"""

DEFAULT_MAX_OUTPUT_CHARS = 120
"""``ToolRuntime.max_output_chars`` 的默认值（与 ``Limits.max_tool_output_chars`` 一致）。"""

_MEDIA_LABELS: dict[MediaKind, str] = {
    "image": "图片",
    "video": "视频",
    "audio": "音频",
}


class CoreToolRealm(BaseRealm):
    """核心工具的能力包（只读文档挂载、无持久状态、无周期上下文）。"""

    id = CORE_REALM_ID
    instance_scope = "agent"
    state_scope = "agent"
    context_every = 0

    def __init__(self, spec: Any = None, *, artifacts: Any = None) -> None:
        super().__init__(spec)
        # 独立使用（没有 Agent 的 OutputStore）时可由宿主直接给一个 ArtifactStore。
        self._artifacts_override = artifacts
        self._tools: list[Any] = []
        self._names: tuple[str, ...] | None = None
        self._runtime: Any = None
        self._docs_vfs: VirtualFileSystem | None = None
        # execute 的可编程模块代理（Agile 等能力包注册到这里）。实例跨 start/stop
        # 保持同一个，避免依赖方缓存的能力对象在重启后失效；stop 时清空注册。
        self._execute_modules = ExecuteModuleRegistry()

    def capabilities(self) -> dict[str, Any]:
        """提供给 ``requires`` 里声明了 ``core`` 的 realm：``ctx.capability("core.execute")``。"""
        return {"execute": self._execute_modules}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        self._names = self._resolve_names()
        self._tools = await self._build(self._names)

    async def on_stop(self) -> None:
        runtime, self._runtime = self._runtime, None
        self._execute_modules.clear()
        try:
            if runtime is not None:
                await runtime.aclose()
        finally:
            self._tools = []
            self._names = None
            self._docs_vfs = None

    # ------------------------------------------------------------------
    # 四件套
    # ------------------------------------------------------------------

    def tools(self) -> list[Any]:
        """已构造的工具（未 ``start()`` 时为空；``stop()`` 后清空 ⇒ 停用即撤工具）。"""
        return list(self._tools)

    def prompt_fragment(self) -> str:
        """只保留工具之间的选择规则与高频禁止项；完整用法在 docstring / 挂载文档。"""
        names = [getattr(tool, "name", "") for tool in self._tools]
        if not names and self.ctx is None:  # 还没 start：按全部核心工具描述
            names = list(CORE_TOOL_NAMES)
        if not names:
            return ""
        present = set(names)
        parts: list[str] = []
        file_tools = [
            name for name in ("read", "write", "edit", "search", "find") if name in present
        ]
        if file_tools:
            listing = " / ".join(f"`{name}`" for name in file_tools)
            if "execute" in present:
                parts.append(
                    f"单文件读取、写入、编辑与搜索用 {listing}；需要跨多个文件批量处理、"
                    "结构化解析或脚本化调用时，在一个 `execute` Python cell 里完成。"
                )
            else:
                parts.append(f"文件读写与搜索用 {listing}。")
        supported = self._supported_media()
        if "read" in present:
            if supported:
                labels = " / ".join(_MEDIA_LABELS[kind] for kind in supported)
                parts.append(
                    f"当前模型支持原生输入：{labels}；需要查看这些媒体时直接用 `read` 读取"
                    "（工具结果只带引用，请求期自动附加原生媒体块）。"
                )
                if "video" in supported:
                    parts.append(
                        "视频理解系统（`stream://`）用于长视频和实时视频的预处理（分段、"
                        "关键帧/拼图、音频分析等）；`read` 是直接读取原始视频（可能成本更高）。"
                        "长视频或实时流优先用视频理解系统，只有确实需要直接查看原始视频内容时"
                        "再用 `read`。"
                    )
            else:
                parts.append(
                    "当前模型没有可用的原生媒体输入；`read` 读取图片/视频/音频只返回引用或"
                    "元数据，不会附加原生媒体块。"
                )
        if "execute" in present and "job" in present:
            parts.append("`execute` 只做前台执行；需要后台继续跑的命令用 `job`。")
        elif "execute" in present:
            parts.append("`execute` 只做前台执行。")
        elif "job" in present:
            parts.append("需要后台继续跑的命令用 `job`。")
        if "execute" in present:
            media_labels = "、".join(_MEDIA_LABELS[kind] for kind in supported) or "媒体"
            parts.append(
                "多步计算、批量文件操作、JSON/表格解析、重复调用工具时，用一次 "
                "`execute(language=\"python\")` cell 串联完成，不要拆成多轮 execute，"
                "也不要每次重开会话。"
                "同一 Agent 的 Python/Shell 会话跨调用保留变量、导入和 cwd；先复用，"
                "只有会话损坏或需要隔离时才 `reset=True`。"
                "在 Python 里先用 `await tool.list()` / `await harness.info()` 确认能力；"
                "工具用 `await tool.call(name, args)` 或 `await tool.<name>(args)`，"
                "VFS 用 `await vfs.*`（按内容搜 `await vfs.search(pattern, path)`，"
                "列挂载看 `harness.info()[\"mounts\"]`），"
                "工具输出用 `await artifacts.list()` / `await artifacts.get(id)` 或搜 "
                "`await vfs.search(pattern, \"artifacts://\")`；"
                "能力包模块先用 `await modules.names()` 查可用名。"
                "长时间命令用 `job`，不要占住 execute。"
                f"Python 里产出{media_labels}时用 `await toolMMOutput.put(base64, mime=...)`"
                "（音视频必须给 `mime`）或 `await toolMMOutput.putFile(path, mime=...)` "
                "并入本次 execute 结果；不要把原始 base64 打印到 stdout。"
            )
        if "read" in present:
            parts.append(
                "不确定 VFS 有哪些挂载点时先 `read(\"agent://\")`"
                + ("或 `find(\"*\", root=\"agent://\")`" if "find" in present else "")
                + "；不要猜未挂载的 scheme。"
            )
        if "search" in present and "read" in present:
            parts.append(
                "所有工具输出都保存在 `artifacts://`（包括未被截断的）；需要回查旧输出、"
                "被截断内容或跨多次结果找线索时，用 `search(pattern, path=\"artifacts://\")` "
                "定位，再用 `read(\"artifacts://<id>:N-M\")` 读命中行；结果里的 "
                "`artifact://<id>` 与 `artifacts://<id>` 等价。不要只看截断预览，也不要为此"
                "重跑原工具；搜不到时缩小到单个 `artifacts://<id>` 再试，仍找不到再重跑。"
            )
        elif "search" in present:
            parts.append(
                "所有工具输出都保存在 `artifacts://`；需要回查时用 "
                "`search(pattern, path=\"artifacts://\")`。"
            )
        elif "read" in present:
            parts.append(
                "所有工具输出都保存在 `artifacts://`；`read(\"artifacts://\")` 列出最近输出，"
                "`read(\"artifacts://<id>:N-M\")` 读行范围。"
            )
        if "job" in present and ("search" in present or "read" in present):
            parts.append(
                "`jobs://<id>/output.md` / `stderr.md` 只是滚动尾部；完整输出在 `artifacts://`，"
                "回查用上面的 artifact 检索/读取方式。"
            )
        if "read" in present:
            lookup = "`search` 或 `read`" if "search" in present else "`read`"
            parts.append(
                "核心工具、桥与后台任务的详细用法在 `agent://docs/core/`"
                f"（`EXECUTE.md` / `BRIDGE.md` / `JOBS.md`），需要时用 {lookup} 查。"
            )
        return " ".join(parts)

    def _supported_media(self) -> tuple[MediaKind, ...]:
        """当前模型可用模态；与 ``read`` 描述、``mm_bridge`` 共用同一套判定。"""
        ctx = self.ctx
        spec = getattr(ctx, "agent_spec", None) if ctx is not None else None
        return supported_media_kinds(
            getattr(spec, "media", None) if spec is not None else None,
            getattr(ctx, "model_input_modalities", ()) if ctx is not None else (),
            getattr(ctx, "api_format", None) if ctx is not None else None,
        )

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _resolve_names(self) -> tuple[str, ...] | None:
        """``None`` = 六个全给；否则是显式子集（保持给出顺序、去重）。"""
        raw = self.config.get("tools")
        if raw is not None:
            return _parse_names(raw, source="RealmSpec.config['tools']")
        spec = getattr(self.ctx, "agent_spec", None) if self.ctx is not None else None
        toolsets = getattr(spec, "toolsets", None) or {}
        if "default" in toolsets:
            return _parse_names(toolsets["default"], source="AgentSpec.toolsets['default']")
        return None

    async def _build(self, names: tuple[str, ...] | None) -> list[Any]:
        from liorium.core_tool.runtime import ToolRuntime

        ctx = self.ctx
        if ctx is None:  # pragma: no cover - BaseRealm.start() 保证已有 ctx
            raise RealmError("core realm 还没 start()，不能构造工具")
        runtime = ToolRuntime(
            vfs=ctx.vfs,
            workspace_root=self._workspace_root(),
            artifacts=self._artifacts(),
            max_output_chars=self._max_output_chars(),
            harness=getattr(ctx, "harness", None),
            job_notifier=self._notify_job,
            execute_modules=self._execute_modules,
            media_options=getattr(getattr(ctx, "agent_spec", None), "media", None),
            model_input_modalities=tuple(
                getattr(ctx, "model_input_modalities", ()) or ()
            ),
            api_format=getattr(ctx, "api_format", None),
        )
        self._runtime = runtime
        try:
            return build_core_tools(
                runtime, names=list(names) if names is not None else None
            )
        except Exception:
            self._runtime = None
            await runtime.aclose()
            raise

    def _notify_job(self, record: Any) -> None:
        """job 终态：按 reminder push 模型提醒，并发一帧宿主事件。"""
        ctx = self.ctx
        if ctx is None:
            return
        from liorium.core_tool.jobs.manager import summary_text

        text = summary_text(record)
        origin = f"job:{record.id}"
        try:
            if record.spec.reminder == "environment":
                ctx.push(text, bucket="environment", origin=origin)
            else:
                ctx.push(text, bucket="major", auto=True, origin=origin)
        except Exception as exc:  # noqa: BLE001 - 通知失败不能拖垮 job 终态
            self.log.warning("job 通知 push 失败: %s", exc)
        try:
            ctx.emit(
                "job.terminal",
                {
                    "job_id": record.id,
                    "state": record.state,
                    "exit_code": record.returncode,
                    "duration": record.duration,
                    "artifact": f"artifact://{record.artifact_id}" if record.artifact_id else "",
                },
            )
        except Exception as exc:  # noqa: BLE001
            self.log.warning("job.terminal 事件失败: %s", exc)

    def _workspace_root(self) -> Path:
        ctx = self.ctx
        for candidate in (
            getattr(ctx, "workspace_root", None),
            getattr(ctx, "inbox_dir", None),
        ):
            if candidate is not None:
                return Path(candidate)
        return Path.cwd()

    def _artifacts(self) -> Any:
        # 注意不能用 `a or b`：OutputStore 定义了 __len__，空库时是 falsy。
        store = getattr(self.ctx, "artifacts", None)
        if store is None:
            store = self._artifacts_override
        if store is None:
            raise RealmError(
                "core realm 需要 artifacts 端口（装配进 Agent 时由框架提供；"
                "独立使用时用 CoreToolRealm(spec, artifacts=...) 传入一个 ArtifactStore）"
            )
        return store

    def _max_output_chars(self) -> int:
        raw = self.config.get("max_tool_output_chars", DEFAULT_MAX_OUTPUT_CHARS)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise RealmError(
                f"core realm 的 max_tool_output_chars 非法: {raw!r}（需要 >= 0 的整数）"
            )
        return raw

    def mounts(self) -> dict[str, Any]:
        """把工具文档挂到 ``agent://docs/core``；job 启用时再挂 ``jobs://``。"""
        mounts: dict[str, Any] = {}
        if self._docs_vfs is None:
            vfs = VirtualFileSystem(root_name="core-docs", owner_id="core:docs")
            for name in ("EXECUTE.md", "BRIDGE.md", "JOBS.md"):
                try:
                    text = (
                        resources.files("liorium.core_tool")
                        .joinpath("docs", name)
                        .read_text(encoding="utf-8")
                    )
                except (FileNotFoundError, ModuleNotFoundError) as exc:
                    raise RealmError(f"核心工具文档缺失: docs/{name}: {exc}") from exc
                vfs.root.children[name] = VfsNode(name=name, content=Text(text))
            self._docs_vfs = vfs
        mounts[DOCS_PREFIX] = VfsMount(
            prefix=DOCS_PREFIX,
            vfs=self._docs_vfs,
            readonly=True,
            description="核心工具文档（EXECUTE.md / BRIDGE.md / JOBS.md）",
        )
        names = self._names
        if self._runtime is not None and (names is None or "job" in names):
            from liorium.core_tool.jobs.vfs import mount_node

            mounts["/jobs"] = VfsMount(
                prefix="/jobs",
                node=mount_node(self._runtime.jobs_now()),
                readonly=False,
                description="后台任务控制面",
            )
        return mounts

    def __repr__(self) -> str:  # pragma: no cover - 日志可读性
        return f"<CoreToolRealm id={self.id!r} tools={len(self._tools)}>"


def _parse_names(raw: Any, *, source: str) -> tuple[str, ...]:
    """把配置里的工具名归一化成去重元组；类型不对直接报错（不猜）。"""
    if isinstance(raw, str):
        items: Sequence[Any] = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = raw
    else:
        raise RealmError(f"{source} 需要字符串或字符串序列，收到 {type(raw).__name__}")
    names: list[str] = []
    for item in items:
        name = str(item or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


__all__ = ["CORE_REALM_ID", "DEFAULT_MAX_OUTPUT_CHARS", "DOCS_PREFIX", "CoreToolRealm"]
