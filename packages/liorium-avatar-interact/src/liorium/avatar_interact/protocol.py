"""协议 v1 的纯函数：帧构造与校验（计划 §6.4）。

服务端在线状态（连接队列、广播、句柄调用）在 :mod:`liorium.avatar_interact.app`；
这里只放**无副作用**的东西，方便单测与浏览器端对齐。帧一律是 JSON 对象，字段 snake_case。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

__all__ = [
    "CLIENT_WEB",
    "PROTOCOL_VERSION",
    "ProtocolError",
    "command_result",
    "decode",
    "encode",
    "hello_error",
    "message_id",
    "message_text",
    "notice",
    "oversized",
    "realm_frame",
    "state_frame",
    "turn_frame",
]

PROTOCOL_VERSION = 1
"""``hello.version`` 只接受这个值；不兼容时关闭连接（1002）。"""

CLIENT_WEB = "web"
"""默认浏览器客户端的名字。"""


class ProtocolError(ValueError):
    """帧不是合法 JSON 对象。"""


def encode(frame: Mapping[str, Any]) -> str:
    """把帧编码成紧凑 JSON（浏览器端按 UTF-8 解析）。"""
    return json.dumps(dict(frame), ensure_ascii=False, separators=(",", ":"))


def decode(raw: str) -> dict[str, Any]:
    """文本帧 → dict；非对象或坏 JSON 抛 :class:`ProtocolError`。"""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ProtocolError("帧必须是 JSON 对象")
    return data


def oversized(raw: str, limit: int) -> bool:
    """文本帧的字节数是否超过上限（按 UTF-8 计，和浏览器一致）。"""
    return limit > 0 and len(raw.encode("utf-8")) > limit


def hello_error(frame: Mapping[str, Any]) -> str | None:
    """校验首帧；返回 None 表示通过，否则返回可以直接写进日志的原因。"""
    kind = frame.get("type")
    if kind != "hello":
        return f"首帧必须是 hello，收到 {kind!r}"
    version = frame.get("version")
    if version != PROTOCOL_VERSION:
        return f"不支持的协议版本: {version!r}（本端支持 {PROTOCOL_VERSION}）"
    client = frame.get("client")
    if not isinstance(client, str) or not client.strip():
        return "hello.client 必须是非空字符串"
    return None


def notice(text: str) -> dict[str, Any]:
    """服务端提示帧（不关连接）。"""
    return {"type": "notice", "text": str(text)}


def command_result(ack_id: str, ok: bool, detail: str = "") -> dict[str, Any]:
    """WS ``command`` 的执行结果（``id`` 与请求帧一致）。"""
    return {"type": "command_result", "id": str(ack_id), "ok": bool(ok), "detail": str(detail)}


def turn_frame(event: Mapping[str, Any]) -> dict[str, Any]:
    """一条 Liorium 事件帧原样放进 ``turn.event``。"""
    return {"type": "turn", "event": dict(event)}


def state_frame(
    *,
    status: Any,
    models: list[str],
    avatar: Mapping[str, Any],
) -> dict[str, Any]:
    """连接建立时下发的快照：Agent 状态 + 模型列表 + 语音/渲染开关。"""
    return {
        "type": "state",
        "agent": status,
        "models": list(models),
        "avatar": dict(avatar),
    }


def realm_frame(name: str, data: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``avatar`` realm 的 emit → 客户端帧。

    ``avatar.command`` / ``avatar.request_capabilities`` / ``avatar.state`` 有各自的形状；
    其它名字一律降级成 ``notice``，保证前端永远收到可识别的帧。
    """
    payload = dict(data or {})
    if name == "avatar.command":
        params = payload.get("payload")
        if not isinstance(params, Mapping):
            params = {}
        return {
            "type": "avatar.command",
            "command": payload.get("command"),
            "payload": dict(params),
        }
    if name == "avatar.request_capabilities":
        return {"type": "avatar.request_capabilities"}
    if name == "avatar.state":
        frame: dict[str, Any] = dict(payload)
        frame["type"] = "avatar.state"
        return frame
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        text = f"avatar 消息: {name}" if name else "avatar 消息"
    return notice(text)


def message_text(frame: Mapping[str, Any]) -> str:
    """``user_message.text``；非法类型当空串（调用方据此发 notice、不投递）。"""
    text = frame.get("text")
    return text if isinstance(text, str) else ""


def message_id(frame: Mapping[str, Any], fallback: str) -> str:
    """``user_message.id``；客户端没给时用调用方生成的兜底 id。"""
    raw = frame.get("id")
    value = raw.strip() if isinstance(raw, str) else ""
    return value or fallback
