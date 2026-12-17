"""RunnerPool：每个 language 至多一个常驻 Runner；一次性执行不受缓存影响。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping

from .one_shot import OneShotRunner
from .shell_plan import shell_plan
from .shell_session import ShellSessionRunner
from .models import (
    ExecRequest,
    ExecResult,
    Language,
    Runner,
    RunnerFactory,
    RunnerSpec,
)
from .process import ensure_utf8_env

BridgeEnvFactory = Callable[[], Awaitable[Mapping[str, str]]]


class DefaultRunnerFactory:
    """按 language / persistent 选择具体 Runner。"""

    def create(self, spec: RunnerSpec) -> Runner:
        if spec.language == "python":
            from .python_session import PythonSessionRunner

            return PythonSessionRunner(spec)
        if spec.persistent:
            return ShellSessionRunner(spec)
        return OneShotRunner(spec)


class RunnerPool:
    """会话缓存 + 一次性逃生口。

    ``run()`` 是前台糖；后台/流式以后直接用 ``Runner.submit()``。池只负责
    「同一 language 复用哪个 Runner」和「何时重建」，不解释命令。
    """

    def __init__(
        self,
        *,
        factory: RunnerFactory | None = None,
        workspace_root: Path,
        base_env: Mapping[str, str] | None = None,
        bridge_env: BridgeEnvFactory,
    ) -> None:
        self._factory = factory or DefaultRunnerFactory()
        self._workspace_root = Path(workspace_root)
        self._base_env = dict(base_env or {})
        self._bridge_env = bridge_env
        self._runners: dict[str, Runner] = {}
        self._kinds: dict[str, str] = {}
        self._pending_reset: set[str] = set()
        self._lock = asyncio.Lock()
        self._closed = False

    async def run(
        self,
        *,
        language: Language,
        shell: str,
        code: str,
        cwd: Path | None,
        timeout: float | None,
        persistent: bool,
        reset: bool = False,
    ) -> ExecResult:
        if self._closed:
            raise RuntimeError("RunnerPool 已关闭")
        env = ensure_utf8_env(self._base_env)
        env.update(await self._bridge_env())
        env = ensure_utf8_env(env)

        if not persistent:
            spec = RunnerSpec(
                language=language,
                shell=shell,
                cwd=cwd,
                workspace_root=self._workspace_root,
                env=env,
                persistent=False,
            )
            runner = self._factory.create(spec)
            try:
                result = await runner.submit(
                    ExecRequest(code=code, cwd=cwd, timeout=timeout)
                ).wait()
                return replace(result, label=runner.label)
            finally:
                await runner.aclose()

        runner = await self._acquire(language, shell, cwd, env, reset=reset)
        result = await runner.submit(
            ExecRequest(code=code, cwd=cwd, timeout=timeout)
        ).wait()
        result = replace(result, label=runner.label)
        if result.session_state == "lost":
            async with self._lock:
                if self._runners.get(language) is runner:
                    self._runners.pop(language, None)
                    self._kinds.pop(language, None)
        return result

    async def reset(self, language: Language) -> None:
        async with self._lock:
            runner = self._runners.pop(language, None)
            self._kinds.pop(language, None)
            self._pending_reset.add(language)
        if runner is not None:
            await runner.aclose()

    async def aclose(self) -> None:
        self._closed = True
        async with self._lock:
            runners = list(self._runners.values())
            self._runners.clear()
            self._kinds.clear()
        for runner in runners:
            await runner.aclose()

    def alive(self, language: Language) -> bool:
        runner = self._runners.get(language)
        return bool(runner and runner.alive)

    async def _acquire(
        self,
        language: Language,
        shell: str,
        cwd: Path | None,
        env: Mapping[str, str],
        *,
        reset: bool,
    ) -> Runner:
        async with self._lock:
            desired_kind = (
                shell_plan("", shell, persistent=True).session_kind
                if language == "shell"
                else ""
            )
            existing = self._runners.get(language)
            if existing is not None:
                kind_changed = (
                    language == "shell"
                    and shell != "auto"
                    and self._kinds.get(language) != desired_kind
                )
                if not reset and not kind_changed:
                    return existing
                self._runners.pop(language, None)
                self._kinds.pop(language, None)
                await existing.aclose()

            if reset or language in self._pending_reset:
                initial = "reset"
                self._pending_reset.discard(language)
            elif existing is not None:
                initial = "restarted"
            else:
                initial = "new"

            spec = RunnerSpec(
                language=language,
                shell=shell,
                cwd=cwd or self._workspace_root,
                workspace_root=self._workspace_root,
                env=env,
                persistent=True,
                initial_state=initial,
            )
            runner = self._factory.create(spec)
            self._runners[language] = runner
            self._kinds[language] = desired_kind
            return runner


__all__ = ["DefaultRunnerFactory", "RunnerPool"]
