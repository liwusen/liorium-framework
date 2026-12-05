"""quick action 注册表：``/api/quick/<action>``、斜杠命令与补全共用。

动作全部由页面执行（麦克风 / 播放 / 舞台命令）；服务端只做两件事：
把参数校验成 payload，再广播成 ``avatar.command`` 等页面 ack。因此这里不依赖
任何模型能力，动作名与参数表就是对外契约。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["ActionSpec", "QUICK_ACTIONS", "ptt_action", "validate_payload"]

#: 参数类型：``str`` / ``number`` / ``bool`` / ``dict`` / ``text``
ParamType = str


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """一条 quick action 的参数契约。"""

    name: str
    params: tuple[tuple[str, ParamType], ...] = ()
    required: tuple[str, ...] = ()
    #: 只在该 persona 打开 ``ptt_mode`` 时可用。
    requires_ptt: bool = False


_ACTIONS: tuple[ActionSpec, ...] = (
    ActionSpec("asr.toggle", (("mode", "mode"),)),
    ActionSpec("asr.on"),
    ActionSpec("asr.off"),
    ActionSpec("stop"),
    ActionSpec("motion.random"),
    ActionSpec("ptt.down", requires_ptt=True),
    ActionSpec("ptt.up", requires_ptt=True),
    ActionSpec("model.set", (("name", "str"),), required=("name",)),
    ActionSpec(
        "emotion.set",
        (("name", "str"), ("intensity", "number")),
        required=("name",),
    ),
    ActionSpec(
        "expression.set",
        (("name", "str"), ("hold_seconds", "number")),
        required=("name",),
    ),
    ActionSpec(
        "motion.play",
        (("name", "str"), ("hold_seconds", "number")),
        required=("name",),
    ),
    ActionSpec(
        "facs.set",
        (("facs", "dict"), ("hold_seconds", "number")),
        required=("facs",),
    ),
    ActionSpec("say", (("text", "text"),), required=("text",)),
    ActionSpec("md", (("content", "text"),), required=("content",)),
)

QUICK_ACTIONS: dict[str, ActionSpec] = {spec.name: spec for spec in _ACTIONS}
"""action 名 → 参数契约（``/api/commands`` 与前端共用）。"""


def _check_mode(value: Any) -> str:
    mode = str(value or "toggle").strip().lower()
    if mode not in ("on", "off", "toggle"):
        raise ValueError("asr 参数只接受 on / off / toggle")
    return mode


def validate_payload(action: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    """按契约校验并归一化 payload；未知键忽略（页面只关心契约里的键）。"""
    spec = QUICK_ACTIONS.get(action)
    if spec is None:
        raise KeyError(action)
    source = dict(payload or {})
    clean: dict[str, Any] = {}
    for key, kind in spec.params:
        if key not in source or source[key] is None:
            continue
        value = source[key]
        if kind == "mode":
            clean[key] = _check_mode(value)
        elif kind in ("str", "text"):
            text = str(value)
            if kind == "text" and not text.strip():
                raise ValueError(f"{key} 不能为空")
            clean[key] = text
        elif kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} 必须是数字")
            clean[key] = float(value)
        elif kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{key} 必须是布尔值")
            clean[key] = value
        elif kind == "dict":
            if not isinstance(value, dict):
                raise ValueError(f"{key} 必须是 JSON 对象")
            clean[key] = dict(value)
        else:  # pragma: no cover - 注册表写错才会到这里
            raise ValueError(f"未知参数类型: {kind}")
    for key in spec.required:
        if key not in clean:
            raise ValueError(f"缺少参数: {key}")
    return clean


def ptt_action(action: str) -> bool:
    """``ptt.down`` / ``ptt.up``。"""
    spec = QUICK_ACTIONS.get(action)
    return bool(spec and spec.requires_ptt)
