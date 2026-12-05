"""斜杠命令注册表与补全（``/api/commands`` 与 WS ``command`` 共用）。

命令分三类：

- ``server``：服务端自己执行（``/clear`` / ``/compact`` / ``/session`` / ``/status`` / ``/help``）；
- ``quick``：广播成 ``avatar.command`` 由页面执行（与 ``/api/quick/<action>`` 同一条路径）；
- ``deliver``：把文本作为用户消息投递（``/skill:`` 走这条，Faust 同义）。

名称存在性（模型 / 动作 / 表情 / 情绪）由页面按 capabilities 判定；服务端只做
语法与类型校验，不缓存模型能力。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "COMMANDS",
    "CommandSpec",
    "command_items",
    "filter_commands",
    "parse_command",
    "quick_action_for",
]

CommandHandler = Literal["server", "quick", "deliver"]


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """一条命令：补全展示 + 执行方式。"""

    usage: str
    detail: str
    handler: CommandHandler = "server"
    #: ``handler="quick"`` 时对应的 quick action 名。
    quick: str = ""
    #: ``handler="deliver"`` 时把整条命令原样投递。
    accepts_args: bool = False
    #: 参数名（``handler="quick"`` 时映射到 payload 的键；缺省 ``text``）。
    arg_name: str = "text"
    #: 子动作（``/asr on|off|toggle``）。
    choices: tuple[str, ...] = ()
    #: 额外补全来源：``models`` / ``skills``。
    completion: str = ""


_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("/help", "显示全部命令"),
    CommandSpec("/clear", "清空对话（保留 system prompt）"),
    CommandSpec("/compact", "压缩上下文"),
    CommandSpec("/session", "显示上下文用量"),
    CommandSpec("/status", "显示 Agent 状态与工具"),
    CommandSpec("/stop", "停止播放并打断当前回合", handler="quick", quick="stop"),
    CommandSpec(
        "/asr",
        "语音识别 on / off / toggle",
        handler="quick",
        quick="asr.toggle",
        arg_name="mode",
        choices=("on", "off", "toggle"),
    ),
    CommandSpec(
        "/model",
        "切换 Live2D 模型",
        handler="quick",
        quick="model.set",
        arg_name="name",
        accepts_args=True,
        completion="models",
    ),
    CommandSpec(
        "/motion",
        "播放动作",
        handler="quick",
        quick="motion.play",
        arg_name="name",
        accepts_args=True,
    ),
    CommandSpec(
        "/expression",
        "切换表情",
        handler="quick",
        quick="expression.set",
        arg_name="name",
        accepts_args=True,
    ),
    CommandSpec(
        "/emotion",
        "触发情绪",
        handler="quick",
        quick="emotion.set",
        arg_name="name",
        accepts_args=True,
    ),
    CommandSpec(
        "/facs",
        "设置 FACS 参数（JSON）",
        handler="quick",
        quick="facs.set",
        arg_name="facs",
        accepts_args=True,
    ),
    CommandSpec("/say", "气泡显示并朗读", handler="quick", quick="say", accepts_args=True),
    CommandSpec("/md", "追加 Markdown 条目", handler="quick", quick="md", accepts_args=True),
    CommandSpec(
        "/skill:",
        "执行技能（作为消息投递）",
        handler="deliver",
        accepts_args=True,
        completion="skills",
    ),
)

COMMANDS: dict[str, CommandSpec] = {spec.usage: spec for spec in _COMMANDS}
"""``/api/commands`` 与执行共用的一份表（键是带 ``/`` 的命令名）。"""


def _base_items() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for spec in _COMMANDS:
        items.append(
            {
                "name": spec.usage,
                "usage": spec.usage,
                "detail": spec.detail,
                "insert_text": spec.usage if not spec.accepts_args else f"{spec.usage} ",
                "kind": "command",
            }
        )
    return items


def command_items(
    skills: tuple[str, ...] | list[str] = (),
    models: tuple[str, ...] | list[str] = (),
) -> list[dict[str, Any]]:
    """全量补全项：命令 + 技能 + 模型（技能/模型各带 ``kind`` 便于前端分组）。"""
    items = _base_items()
    for skill in skills:
        slug = str(skill).strip()
        if not slug:
            continue
        items.append(
            {
                "name": f"/skill:{slug}",
                "usage": f"/skill:{slug}",
                "detail": "技能",
                "insert_text": f"/skill:{slug} ",
                "kind": "skill",
            }
        )
    for model in models:
        name = str(model).strip()
        if not name:
            continue
        items.append(
            {
                "name": name,
                "usage": f"/model {name}",
                "detail": "模型",
                "insert_text": f"/model {name}",
                "kind": "model",
            }
        )
    return items


def filter_commands(
    query: str,
    skills: tuple[str, ...] | list[str] = (),
    models: tuple[str, ...] | list[str] = (),
) -> list[dict[str, Any]]:
    """按输入前缀过滤（``/sk`` → ``/skill:`` 与技能项；``/model 2D`` → 模型项）。"""
    raw = str(query or "").strip()
    everything = command_items(skills, models)
    if not raw:
        return [item for item in everything if item["kind"] == "command"]
    if not raw.startswith("/"):
        return []
    parts = raw.split(" ", 1)
    head = parts[0]
    tail = parts[1].strip() if len(parts) > 1 else ""
    if tail:
        # 带参数：只补该命令自己的数据源
        if head == "/model":
            return [
                item
                for item in everything
                if item["kind"] == "model" and item["name"].startswith(tail)
            ]
        if head.startswith("/skill:"):
            wanted = head[len("/skill:") :] + tail
            return [
                item
                for item in everything
                if item["kind"] == "skill"
                and item["name"][len("/skill:") :].startswith(wanted)
            ]
        return []
    items = [
        item
        for item in everything
        if item["usage"].startswith(head) or item["name"].startswith(head)
    ]
    if head.startswith("/skill"):
        items.extend(item for item in everything if item["kind"] == "skill")
    # 去重（/skill: 既来自基表也来自技能项时不重复）
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        key = f"{item['kind']}:{item['name']}"
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def parse_command(raw: str) -> tuple[str, str] | None:
    """``"/model yumi"`` → ``("/model", "yumi")``；不以 ``/`` 开头返回 ``None``。"""
    text = str(raw or "").strip()
    if not text.startswith("/"):
        return None
    head, _, rest = text.partition(" ")
    return head, rest.strip()


def quick_action_for(name: str, argument: str) -> tuple[str, dict[str, Any]] | None:
    """命令 → ``(quick action, payload)``；不是页面命令返回 ``None``。"""
    spec = COMMANDS.get(name)
    if spec is None or spec.handler != "quick":
        return None
    payload: dict[str, Any] = {}
    if spec.arg_name == "mode":
        mode = argument.strip().lower() or "toggle"
        if mode not in ("on", "off", "toggle"):
            raise ValueError("/asr 只接受 on / off / toggle")
        payload["mode"] = mode
        return "asr.toggle", payload
    if name == "/facs":
        import json

        try:
            payload["facs"] = json.loads(argument) if argument else {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"/facs 需要 JSON 对象: {exc}") from exc
        if not isinstance(payload["facs"], dict):
            raise ValueError("/facs 需要 JSON 对象")
        return spec.quick, payload
    if spec.arg_name:
        if not argument:
            raise ValueError(f"{name} 需要一个参数")
        payload[spec.arg_name] = argument
    return spec.quick, payload
