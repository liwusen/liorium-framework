"""``AgentHarnessPort`` 的 Monitor 只读视图：队列 / prompt / realm 详情。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from liorium.agent.realm.harness_port import AgentHarnessPort
from liorium.agent.runtime.inbox import BatchWindow
from liorium.agent.runtime.prompt import PromptPart, SystemPrompt
from liorium.realm_base import BaseRealm


class _Tool:
    def __init__(self, name: str) -> None:
        self.name = name
        self.description = f"{name} tool"


class _Hub:
    def publish(self, event: Any) -> None:
        pass


class _Agent:
    def __init__(self) -> None:
        self.spec = SimpleNamespace(
            id="agent-1",
            model="fake::model",
            effective_workspace_root=Path("/tmp/ws"),
        )
        self.thread_id = "main"
        self.api_format = "openai"
        self._worker = SimpleNamespace(current_turn_id="turn-1")
        self._hub = _Hub()
        self._raw_tools = {"echo": _Tool("echo")}


class _Inbox:
    batch_window = BatchWindow(quiet_gap=2.0, min_age=1.0, max_age=9.0, max_size=7)
    queue_max = 50
    env_interval = 30.0

    def env_interval_remaining(self) -> float:
        return 4.5


class _Queues:
    def list(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "m1",
                "source": "inbox",
                "state": "pending",
                "origin": "user",
                "bucket": "major",
                "text": "hello",
                "pushed_at": 10.0,
                "deadline": 20.0,
                "extra": {"flags": 0},
            }
        ]


class _PromptRealm(BaseRealm):
    id = "inspect"

    def prompt_fragment(self) -> str:
        return "realm rules"


class _ToolRealmRecord:
    def __init__(self) -> None:
        self.instance = _PromptRealm()
        self.state = "running"
        self.error = None
        self.tools = [_Tool("echo")]
        self.started_at = 12.0
        self.context_due = 2
        self.context_injections = 3


class _RealmStatus:
    id = "inspect"
    state = "running"
    error = None
    shared = False
    mounts = ("/inspect",)
    context_due = 2
    context_injections = 3


class _Realms:
    order = ["inspect"]
    borrowed = ()

    def __init__(self) -> None:
        self._record = _ToolRealmRecord()

    def record(self, realm_id: str) -> Any:
        assert realm_id == "inspect"
        return self._record

    def status(self) -> list[Any]:
        return [_RealmStatus()]


class _InspectAgent(_Agent):
    def __init__(self) -> None:
        super().__init__()
        self.realms = _Realms()
        self._inbox = _Inbox()
        self.queues = _Queues()
        self._prompt = SystemPrompt(
            text="identity\\n\\nrules",
            sections=(("identity", "identity"), ("rules", "rules")),
            parts=(
                PromptPart("prompt:AGENT.md", "AGENT.md", "prompt_file", "identity"),
                PromptPart("builtin:rules", "基本规则", "builtin", "rules"),
            ),
        )

    def status(self) -> Any:
        return SimpleNamespace(
            queue_depth=1,
            pending_context=0,
            pending_by_bucket=(("IMMEDIATE", 0), ("MAJOR", 1), ("BATCHED", 0), ("ENVIRONMENT", 0)),
        )


def test_queues_snapshot() -> None:
    port = AgentHarnessPort(_InspectAgent(), "monitor")
    data = port.queues()
    assert data["queue_depth"] == 1
    assert [bucket["count"] for bucket in data["buckets"]] == [0, 1, 0, 0]
    assert data["items"][0]["age_seconds"] is not None
    assert data["items"][0]["deadline_in_seconds"] is not None
    assert data["batch_window"]["max_size"] == 7


def test_system_prompt_parts() -> None:
    data = AgentHarnessPort(_InspectAgent(), "monitor").system_prompts()
    assert data["fingerprint"]
    assert [part["source"] for part in data["parts"]] == [
        "prompt:AGENT.md",
        "builtin:rules",
    ]
    assert data["text"] == "identity\\n\\nrules"


def test_realm_detail() -> None:
    data = AgentHarnessPort(_InspectAgent(), "monitor").realm_detail("inspect")
    assert data["id"] == "inspect"
    assert data["tools"] == [{"name": "echo", "description": "echo tool"}]
    assert data["mounts"] == ["/inspect"]
    assert "prompt_fragment" in data["hooks"]
    assert data["prompt_fragment"] == "realm rules"
    assert data["context_due"] == 2
