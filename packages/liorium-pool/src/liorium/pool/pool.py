"""``AgentPool``：森林装配（一会话一 Agent + N 前端）与生命周期。

设计依据：``docs/design/pool.md``。三条硬规则：

- 池是森林：会话之间没有父子关系，子代理树只在会话内部；
- 池是唯一持有者：Agent 不知道前端存在，前端拿不到 Agent；
- 没有自动淘汰：``max_sessions`` 只做硬保护，空闲不关会话。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from liorium.agent import LioriumAgent
from liorium.frontend import (
    ConversationHandle,
    FrontendBinding,
    FrontendSpec,
    FrontendStatus,
    register_frontend,
    unregister_frontend,
    unregister_index_links,
)
from liorium.profile import AgentProfile, ProfileBuild, ProfileError, build_profile
from liorium.provider import ProviderRegistry
from pydantic import ValidationError

from .errors import PoolConfigError, PoolError
from .schema import PoolFile, PoolIndex, PoolLimits, PoolRoute, merge_vars
from .status import ConversationStatus, PoolStatus, ReloadReport, StartReport

__all__ = ["AgentPool"]

_LOG = logging.getLogger("liorium.pool")


@dataclass
class _Frontend:
    binding: FrontendBinding
    instance: Any = None
    state: str = "new"
    error: str | None = None


@dataclass
class _Session:
    route: PoolRoute
    profile: AgentProfile
    build: ProfileBuild
    agent: LioriumAgent
    frontends: list[_Frontend] = field(default_factory=list)
    error: str | None = None


def _factory_source(factory: Any) -> str:
    module = str(getattr(factory, "__module__", "") or "")
    qualname = str(
        getattr(factory, "__qualname__", "") or getattr(factory, "__name__", "") or ""
    )
    return f"{module}.{qualname}".strip(".")


class AgentPool:
    """一片森林：``routes``（会话 → profile）来自 ``pool.json``。"""

    def __init__(
        self,
        *,
        path: Path | None,
        routes: Mapping[str, PoolRoute],
        limits: PoolLimits,
        index: PoolIndex | None = None,
        env: Mapping[str, str] | None = None,
        base_dir: Path | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self._routes: dict[str, PoolRoute] = dict(routes)
        self._limits = limits
        self._index = index or PoolIndex()
        self._env = env
        self._base = Path(base_dir) if base_dir is not None else Path.cwd()
        self._profiles: dict[str, AgentProfile] = {}
        self._sessions: dict[str, _Session] = {}
        self._registries: dict[Path, ProviderRegistry] = {}
        self._lock = asyncio.Lock()

    # -- 构造与校验 -----------------------------------------------------

    @classmethod
    def load(
        cls,
        path: str | Path,
        *,
        env: Mapping[str, str] | None = None,
    ) -> "AgentPool":
        """读 ``pool.json`` 并完成全部加载期校验（不启动、不连网、不调工厂）。"""
        target = Path(path).expanduser()
        data = _read_pool_file(target)
        routes = {route.conversation: route for route in data.routes}
        if len(routes) != len(data.routes):
            duplicates = _duplicates([route.conversation for route in data.routes])
            raise PoolConfigError(f"{target}: conversation 重复: {', '.join(sorted(duplicates))}")
        pool = cls(
            path=target,
            routes=routes,
            limits=data.limits,
            index=data.index,
            env=env,
            base_dir=target.parent.resolve(),
        )
        pool._profiles = pool._prepare(tuple(routes.values()))
        return pool

    def _prepare(self, routes: tuple[PoolRoute, ...]) -> dict[str, AgentProfile]:
        if len(routes) > self._limits.max_sessions:
            raise PoolConfigError(
                f"路由数 {len(routes)} 超过 limits.max_sessions={self._limits.max_sessions}"
            )
        profiles: dict[str, AgentProfile] = {}
        inboxes: dict[Path, str] = {}
        seen: set[str] = set()
        for route in routes:
            if not route.conversation:
                raise PoolConfigError("route.conversation 不能为空")
            if route.conversation in seen:
                raise PoolConfigError(f"conversation 重复: {route.conversation!r}")
            seen.add(route.conversation)
            profile = self._load_profile(route)
            inbox = _inbox_dir(profile)
            if inbox in inboxes:
                raise PoolConfigError(
                    f"inbox_dir 冲突: 会话 {route.conversation!r} 与 {inboxes[inbox]!r} "
                    f"都解析到 {inbox}（同一份 profile 服务多会话时请用 ${{inbox}} 区分）"
                )
            inboxes[inbox] = route.conversation
            profiles[route.conversation] = profile
        _check_http_prefixes(profiles)
        return profiles

    def _load_profile(self, route: PoolRoute) -> AgentProfile:
        try:
            variables = merge_vars(route)
        except ValueError as exc:
            raise PoolConfigError(f"会话 {route.conversation!r}: {exc}") from exc
        path = Path(route.profile).expanduser()
        if not path.is_absolute():
            path = self._base / path
        try:
            return AgentProfile.load(path, env=self._env, vars=variables)
        except ProfileError as exc:
            raise PoolConfigError(
                f"会话 {route.conversation!r}: profile 加载失败（{path}）: {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 导入错误等统一成配置错误
            raise PoolConfigError(
                f"会话 {route.conversation!r}: profile 加载失败（{path}）:"
                f" {type(exc).__name__}: {exc}"
            ) from exc

    # -- 视图 -----------------------------------------------------------

    @property
    def limits(self) -> PoolLimits:
        return self._limits

    @property
    def index(self) -> PoolIndex:
        return self._index

    @property
    def index_password(self) -> str:
        """Gateway 主索引密码；空字符串表示关闭索引。"""
        return self._index.password

    def routes(self) -> tuple[PoolRoute, ...]:
        return tuple(self._routes.values())

    def conversations(self) -> tuple[str, ...]:
        """配置里声明的会话（未启动也算）。"""
        return tuple(self._routes)

    def status(self) -> PoolStatus:
        entries: list[ConversationStatus] = []
        for key, session in self._sessions.items():
            agent_status = session.agent.status()
            frontends: list[FrontendStatus] = []
            for record in session.frontends:
                state = record.state
                error = record.error
                if record.instance is not None and state != "failed":
                    state = str(getattr(record.instance, "state", state) or state)
                    error = getattr(record.instance, "error", None) or error
                frontends.append(FrontendStatus(id=record.binding.id, state=state, error=error))
            entries.append(
                ConversationStatus(
                    conversation=key,
                    agent_id=agent_status.agent_id,
                    running=agent_status.running,
                    frontends=tuple(frontends),
                    realms=tuple(agent_status.realms),
                    error=session.error,
                )
            )
        return PoolStatus(tuple(entries))

    # -- 启动 / 停止 ----------------------------------------------------

    async def start(self) -> StartReport:
        """逐 route 启动（失败隔离）；返回哪些起来了、哪些为什么没起来。"""
        if self._sessions:
            raise PoolError("池已经启动；要重启用 stop() 后再 start()")
        started: list[str] = []
        failed: list[tuple[str, str]] = []
        for key, route in self._routes.items():
            try:
                await self._open(route, self._profiles[key])
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖累其它 route
                failed.append((key, f"{type(exc).__name__}: {exc}"))
                _LOG.error("会话 %s 启动失败: %s", key, exc, exc_info=exc)
            else:
                started.append(key)
        return StartReport(tuple(started), tuple(failed))

    async def stop(self) -> None:
        """反序关闭全部会话（前台先停，再关 Agent）。"""
        for key in reversed(list(self._sessions)):
            await self._close(key)

    async def add(self, route: PoolRoute) -> None:
        """运行期新增一条会话（与单条启动同一条代码路径）。"""
        async with self._lock:
            if route.conversation in self._routes:
                raise PoolError(f"会话已存在: {route.conversation!r}")
            if len(self._routes) >= self._limits.max_sessions:
                raise PoolError(
                    f"超过 limits.max_sessions={self._limits.max_sessions}，拒绝新增会话"
                )
            profile = self._load_profile(route)
            taken = {_inbox_dir(item): key for key, item in self._profiles.items()}
            inbox = _inbox_dir(profile)
            if inbox in taken:
                raise PoolConfigError(
                    f"inbox_dir 冲突: {route.conversation!r} 与 {taken[inbox]!r} 都是 {inbox}"
                )
            await self._open(route, profile)
            self._routes[route.conversation] = route
            self._profiles[route.conversation] = profile

    async def remove(self, conversation: str) -> None:
        """停掉并移除一条会话（前端先停，再关 Agent）。"""
        async with self._lock:
            if conversation not in self._routes:
                raise PoolError(f"没有这个会话: {conversation!r}")
            await self._close(conversation)
            self._routes.pop(conversation, None)
            self._profiles.pop(conversation, None)

    async def reload(self) -> ReloadReport:
        """重读 ``pool.json``：新增/删除/变更差量应用；单条失败不影响其它。"""
        async with self._lock:
            if self.path is None:
                raise PoolError("这个池不是从文件加载的，不能 reload()")
            data = _read_pool_file(self.path)
            new_routes = {route.conversation: route for route in data.routes}
            if len(new_routes) != len(data.routes):
                duplicates = _duplicates([route.conversation for route in data.routes])
                raise PoolConfigError(f"conversation 重复: {', '.join(sorted(duplicates))}")
            if len(new_routes) > data.limits.max_sessions:
                raise PoolConfigError(
                    f"路由数 {len(new_routes)} 超过 limits.max_sessions={data.limits.max_sessions}"
                )
            self._limits = data.limits
            self._index = data.index

            applied: list[str] = []
            failed: list[tuple[str, str]] = []

            for key in [item for item in self._routes if item not in new_routes]:
                await self._close(key)
                self._routes.pop(key, None)
                self._profiles.pop(key, None)

            for key, route in new_routes.items():
                try:
                    profile = self._load_profile(route)
                    session = self._sessions.get(key)
                    if session is None:
                        await self._open(route, profile)
                    else:
                        await self._reload_session(session, route, profile)
                except Exception as exc:  # noqa: BLE001 - 差量：单条失败不影响其它
                    failed.append((key, f"{type(exc).__name__}: {exc}"))
                    _LOG.error("会话 %s reload 失败: %s", key, exc, exc_info=exc)
                    continue
                self._routes[key] = route
                self._profiles[key] = profile
                applied.append(key)

            # 保持文件里的顺序；失败的老会话留在末尾（还能用旧配置继续跑）。
            ordered = {key: self._routes[key] for key in new_routes if key in self._routes}
            for key, route in self._routes.items():
                ordered.setdefault(key, route)
            self._routes = ordered
            return ReloadReport(tuple(applied), tuple(failed))

    # -- 内部：打开 / 关闭 ----------------------------------------------

    async def _open(self, route: PoolRoute, profile: AgentProfile) -> _Session:
        key = route.conversation
        build = build_profile(profile, registry=self._registry_for(profile))
        agent = build.create_agent()
        try:
            await asyncio.wait_for(agent.start(), timeout=self._limits.start_timeout)
        except BaseException:
            await _safe_close_build(build)
            raise
        session = _Session(route=route, profile=profile, build=build, agent=agent)
        try:
            for binding in build.frontends:
                session.frontends.append(await self._start_frontend(session, binding))
        except BaseException:
            # 启动被取消（Ctrl+C / 宿主退出）也必须把已起的半截收干净。
            for record in reversed(session.frontends):
                await self._stop_frontend(record, route.conversation)
            try:
                await agent.close()
            except Exception:  # noqa: BLE001 - 清理路径不掩盖原异常
                pass
            await _safe_close_build(build)
            raise
        self._sessions[key] = session
        return session

    async def _start_frontend(self, session: _Session, binding: FrontendBinding) -> _Frontend:
        key = session.route.conversation
        unregister_index_links(key, binding.id)
        try:
            instance = binding.factory(
                FrontendSpec(id=binding.id, conversation=key, config=binding.config)
            )
        except Exception as exc:  # noqa: BLE001 - 工厂失败只影响这个前端
            error = f"{type(exc).__name__}: {exc}"
            _LOG.error("前端 %s/%s 创建失败: %s", key, binding.id, error, exc_info=exc)
            register_frontend(
                conversation=key,
                frontend_id=binding.id,
                config=binding.config,
                state="failed",
                error=error,
                source=_factory_source(binding.factory),
            )
            return _Frontend(binding=binding, state="failed", error=error)

        duplicate = next(
            (record for record in session.frontends if record.instance is instance), None
        )
        if duplicate is not None:
            error = f"工厂返回了与 {duplicate.binding.id!r} 相同的实例（必须每个前端返回新实例）"
            _LOG.error("前端 %s/%s: %s", key, binding.id, error)
            register_frontend(
                conversation=key,
                frontend_id=binding.id,
                instance=instance,
                config=binding.config,
                state="failed",
                error=error,
                source=_factory_source(binding.factory),
            )
            return _Frontend(binding=binding, instance=instance, state="failed", error=error)

        for attr in ("start", "stop"):
            if not callable(getattr(instance, attr, None)):
                error = f"工厂返回的对象没有 {attr}()"
                _LOG.error("前端 %s/%s: %s", key, binding.id, error)
                register_frontend(
                    conversation=key,
                    frontend_id=binding.id,
                    instance=instance,
                    config=binding.config,
                    state="failed",
                    error=error,
                    source=_factory_source(binding.factory),
                )
                return _Frontend(binding=binding, instance=instance, state="failed", error=error)

        handle = ConversationHandle(session.agent, key, frontend_id=binding.id)
        try:
            await asyncio.wait_for(
                instance.start(handle), timeout=self._limits.start_timeout
            )
        except Exception as exc:  # noqa: BLE001 - 前端失败不拖累会话
            error = f"{type(exc).__name__}: {exc}"
            _LOG.error("前端 %s/%s 启动失败: %s", key, binding.id, error, exc_info=exc)
            unregister_index_links(key, binding.id)
            register_frontend(
                conversation=key,
                frontend_id=binding.id,
                instance=instance,
                config=binding.config,
                state="failed",
                error=error,
                source=_factory_source(binding.factory),
            )
            return _Frontend(binding=binding, instance=instance, state="failed", error=error)
        state = str(getattr(instance, "state", "running") or "running")
        error = getattr(instance, "error", None)
        register_frontend(
            conversation=key,
            frontend_id=binding.id,
            instance=instance,
            config=binding.config,
            state=state,
            error=error,
            source=_factory_source(binding.factory),
        )
        return _Frontend(binding=binding, instance=instance, state=state)

    async def _stop_frontend(self, record: _Frontend, conversation: str) -> None:
        if record.instance is None:
            unregister_index_links(conversation, record.binding.id)
            unregister_frontend(conversation, record.binding.id)
            return
        try:
            await record.instance.stop()
        except Exception as exc:  # noqa: BLE001 - 停机失败只记日志
            _LOG.error("前端 %s 停止失败: %s", record.binding.id, exc, exc_info=exc)
        finally:
            unregister_index_links(conversation, record.binding.id)
            unregister_frontend(conversation, record.binding.id)

    async def _close(self, conversation: str) -> None:
        session = self._sessions.pop(conversation, None)
        if session is None:
            return
        for record in reversed(session.frontends):
            await self._stop_frontend(record, conversation)
        try:
            await session.agent.close()
        except Exception as exc:  # noqa: BLE001
            _LOG.error("会话 %s 的 Agent 关闭失败: %s", conversation, exc, exc_info=exc)
        await _safe_close_build(session.build)

    # -- 内部：reload 对账 ----------------------------------------------

    async def _reload_session(
        self,
        session: _Session,
        route: PoolRoute,
        profile: AgentProfile,
    ) -> None:
        new_build = build_profile(profile, registry=self._registry_for(profile))
        agent = session.agent
        old_chat, old_compact = agent.model_factory, agent.compact_model_factory
        agent.model_factory = new_build.pool.chat
        agent.compact_model_factory = new_build.pool.compact
        try:
            result = await agent.apply(new_build.spec, force=True)
        except BaseException:
            agent.model_factory, agent.compact_model_factory = old_chat, old_compact
            await _safe_close_build(new_build)
            raise
        if result.failed:
            agent.model_factory, agent.compact_model_factory = old_chat, old_compact
            await _safe_close_build(new_build)
            raise PoolError(f"apply 失败: {result.failed}")

        await self._reconcile_frontends(session, new_build)
        old_build = session.build
        session.build = new_build
        session.profile = profile
        session.route = route
        await _safe_close_build(old_build)

    async def _reconcile_frontends(self, session: _Session, new_build: ProfileBuild) -> None:
        """条目增/删/改才重启；配置没变的前端不重启（它只握句柄）。"""
        old = {record.binding.id: record for record in session.frontends}
        new = {binding.id: binding for binding in new_build.frontends}
        kept: dict[str, _Frontend] = {}
        for key, record in old.items():
            binding = new.get(key)
            if binding is not None and dict(binding.config) == dict(record.binding.config):
                record.binding = binding
                kept[key] = record
            else:
                await self._stop_frontend(record, session.route.conversation)
        for key, binding in new.items():
            if key in kept:
                continue
            kept[key] = await self._start_frontend(session, binding)
        session.frontends = [kept[binding.id] for binding in new_build.frontends]

    # -- 内部：provider 注册表 ------------------------------------------

    def _registry_for(self, profile: AgentProfile) -> ProviderRegistry | None:
        raw = profile.provider_file
        if not raw:
            return None
        path = Path(str(raw)).expanduser()
        if not path.is_absolute():
            path = profile.base_dir / path
        path = path.resolve()
        registry = self._registries.get(path)
        if registry is None:
            registry = ProviderRegistry.load(path)
            self._registries[path] = registry
        return registry


_PREFIX_CHARS = re.compile(r"^/[A-Za-z0-9._@/-]*$")


def _check_http_prefixes(profiles: Mapping[str, AgentProfile]) -> None:
    """跨会话校验前端 ``http_prefix``：唯一 + 字符集安全。

    前缀在 ``pool.json`` 里允许引用 ``${conversation}`` / ``${inbox}``；同一 Gateway
    上两个前端解析到同一前缀会让第二个挂载失败，所以加载期就拦下来。
    """
    seen: dict[str, str] = {}
    for conversation, profile in profiles.items():
        for binding in profile.frontend_bindings.values():
            raw = str(binding.config.get("http_prefix", "") or "").strip()
            if not raw:
                continue
            prefix = (
                raw.replace("${conversation}", conversation)
                .replace("${inbox}", conversation)
                .rstrip("/")
                or "/"
            )
            if not _PREFIX_CHARS.match(prefix) or "//" in prefix or ".." in prefix.split("/"):
                raise PoolConfigError(
                    f"会话 {conversation!r} 的 frontend {binding.id!r} "
                    f"http_prefix 非法: {prefix!r}"
                )
            owner = seen.get(prefix)
            if owner is not None:
                raise PoolConfigError(
                    f"http_prefix 冲突: 会话 {owner!r} 与 {conversation!r} 都解析到 {prefix!r}"
                )
            seen[prefix] = conversation


def _read_pool_file(path: Path) -> PoolFile:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PoolConfigError(f"pool 文件不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise PoolConfigError(f"pool 文件不是合法 JSON: {path}（{exc}）") from exc
    except OSError as exc:
        raise PoolConfigError(f"pool 文件读不出来: {path}（{exc}）") from exc
    try:
        return PoolFile.model_validate(raw)
    except ValidationError as exc:
        raise PoolConfigError(_format_validation(exc, str(path))) from exc


def _format_validation(exc: ValidationError, prefix: str) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(item) for item in error.get("loc", ()))
        subject = f"{prefix}.{location}" if location else prefix
        message = "必填" if error.get("type") == "missing" else str(error.get("msg", "不合法"))
        parts.append(f"{subject}: {message}")
    return "; ".join(parts)


def _duplicates(values: list[str]) -> set[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return duplicates


def _inbox_dir(profile: AgentProfile) -> Path:
    base = profile.base_dir
    workspace = _absolute(base, profile.workspace) if profile.workspace else Path.cwd()
    if profile.inbox:
        return _absolute(workspace, profile.inbox)
    return (workspace / ".liorium" / "agent").resolve()


def _absolute(base: Path, raw: str) -> Path:
    path = Path(str(raw)).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


async def _safe_close_build(build: ProfileBuild) -> None:
    try:
        await build.close()
    except Exception as exc:  # noqa: BLE001
        _LOG.error("模型池关闭失败: %s", exc, exc_info=exc)
