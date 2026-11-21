"""job 的静态描述、运行记录与状态。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

JobState = Literal[
    "starting",
    "running",
    "completed",
    "failed",
    "timed_out",
    "cancelling",
    "cancelled",
]

TERMINAL_STATES = frozenset({"completed", "failed", "timed_out", "cancelled"})
"""终态；``cancelling`` 是中间态。"""


@dataclass(frozen=True, slots=True)
class JobSpec:
    command: str
    cwd: Path
    timeout: float | None
    shell: str
    language: str
    reminder: str


@dataclass(slots=True)
class JobRecord:
    id: str
    spec: JobSpec
    state: JobState = "starting"
    pid: int | None = None
    created_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    finished_at: float | None = None
    returncode: int | None = None
    error: str = ""
    artifact_id: str = ""
    stdin_closed: bool = False
    cancel_requested: bool = False
    notified: bool = False
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    stdout_tail: bytearray = field(default_factory=bytearray)
    stderr_tail: bytearray = field(default_factory=bytearray)
    process: Any = None
    task: asyncio.Task[None] | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def duration(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        start = self.started_at if self.started_at is not None else self.created_at
        return max(0.0, end - start)

    def append_output(self, stream: str, chunk: bytes, *, tail_bytes: int) -> None:
        full, tail = (
            (self.stdout, self.stdout_tail)
            if stream == "stdout"
            else (self.stderr, self.stderr_tail)
        )
        full.extend(chunk)
        tail.extend(chunk)
        if len(tail) > tail_bytes:
            del tail[: len(tail) - tail_bytes]

    def output_text(self) -> str:
        return bytes(self.stdout).decode("utf-8", errors="replace")

    def stderr_text(self) -> str:
        return bytes(self.stderr).decode("utf-8", errors="replace")

    def tail_text(self, stream: str) -> str:
        buf = self.stdout_tail if stream == "stdout" else self.stderr_tail
        return bytes(buf).decode("utf-8", errors="replace")


__all__ = ["JobRecord", "JobSpec", "JobState", "TERMINAL_STATES"]
