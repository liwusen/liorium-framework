"""``AvatarRealm`` —— Live2D / 图片模型的表演协议（六工具 + 交互分级 + 只读 VFS）。

从 faust 的 ``default_plugins/avatar-performance`` 迁移，去掉插件耦合：

- 表演命令改写为 ``ctx.emit("avatar.command", {...})``，由前端转成 WS ``avatar.command`` 帧；
- 能力上报缺失/过期时 ``ctx.emit("avatar.request_capabilities")``，节流 5 秒；
- 没有 emotion-engine：交互只做「轻度注入 / 重度打断 + push」，情绪漂移由前端 soullink
  引擎自行处理。

三条流：

1. agent 表演指令 —— 工具 → ``avatar.command`` → 前端 ``performance.js`` → soullink
   引擎 manual 层 / 原生 expression+motion。调用即生效，不等文本。
2. 用户交互 —— 前端指针分级 → ``avatar.interaction`` 消息 → ring buffer + 分级回传。
3. 能力上报 —— 模型加载成功后 ``avatar.report_capabilities`` → 实例缓存，作为"当前模型
   真实可用能力"的唯一事实源（后端读磁盘 model3.json 与前端加载态不一致）。
"""

from __future__ import annotations

import collections
import json
import logging
import math
import time
from typing import Any

from liorium.core.errors import RealmError
from liorium.core.types import Text, VfsContent
from liorium.realm_base import BaseRealm, RealmContext, RealmMessage, realm_tool
from liorium.vfs.fs import VirtualFileSystem
from liorium.vfs.node import VfsMount, VfsNode

log = logging.getLogger("liorium.avatar_interact.realm")

# FACS_KEYS 不用于限定 agent 能用哪些键——那一依据是前端上报的 facs_keys（该模型真实可用的
# 参数映射）。它只校验上报载荷的形状：上报集合中不在 FACS_KEYS 内的键被忽略并回显为
# unknown_facs_keys，避免上游引擎新增键时这里硬失败。
FACS_KEYS = (
    "browInnerUp",
    "browOuterUp",
    "browDown",
    "eyeOpen",
    "eyeSmile",
    "eyeSquint",
    "eyeBlinkL",
    "eyeBlinkR",
    "mouthSmile",
    "mouthFrown",
    "mouthOpen",
    "mouthPucker",
    "gazeX",
    "gazeY",
    "headX",
    "headY",
    "headZ",
    "bodyX",
    "bodyY",
    "bodyZ",
    "blush",
    "tear",
    "sweat",
    "breath",
)

#: 交互类型（前端指针手势名）；情绪微调已移除，仅用于校验与分级回传。
INTERACTION_KINDS = ("tap", "stroke", "multi_tap", "long_press", "hover")
INTERACTION_TIERS = ("light", "heavy")

CAPABILITY_STALE_SECONDS = 120.0
"""超过此秒数未收到上报 → 工具报"前端未就绪"。"""
CAPABILITY_REQUEST_MIN_INTERVAL_SECONDS = 5.0
"""缓存不可用时，最快隔多久再请求前端上报一次。"""
INTERACTION_NOTE_TTL_SECONDS = 120.0
"""超过此秒数的交互不再写进下一轮消息备注。"""
INTERACTION_BUFFER_MAX = 50
HOLD_SECONDS_DEFAULT = 3.0
HOLD_SECONDS_MAX = 30.0
MAX_HOLD_MS = int(HOLD_SECONDS_MAX * 1000)

MODEL_TYPES = ("live2d", "images", "vrm", "unknown")
CLEAR_SCOPES = ("all", "facs", "native")

MOUNT_PREFIX = "/avatar"
"""挂载点（``avatar://`` ≡ ``/avatar``）。"""

DOCS_PREFIX = "/docs/avatar"
"""文档挂载点（``agent://docs/avatar``）。"""

DOC_URI = "agent://docs/avatar/README.md"
"""Avatar 命名空间说明的 URI。"""

CAPABILITIES_NODE = "capabilities.json"
INTERACTIONS_NODE = "interactions.json"
README_NODE = "README.md"

README_TEXT = """# Avatar 表演命名空间

只读投影，不参与搜索。

用这组工具控制当前模型（Live2D / 图片）的表演。工具调用立即生效，早于该轮文本；
需要“现在立刻”改变情绪 / 表情 / 动作 / 姿态时用工具；想让动作跟着某句话出现时，
在输出里写 `<{MotionName}>` 或 `<{EXPRESSION:Name}>`。

## 工具

| 工具 | 用途 |
|---|---|
| `listAvatarCapabilities()` | 查当前模型真正可用的情绪 / 表情 / 动作组 / FACS 键 |
| `setAvatarEmotion(emotion, intensity=0.6)` | 切换情绪（连续过渡） |
| `setAvatarExpression(name, hold_seconds=3.0)` | 切换原生表情（图片模型下是情绪图组） |
| `playAvatarMotion(name, hold_seconds=None)` | 播放原生动作（图片模型不可用） |
| `setAvatarParameters(facs, hold_seconds=3.0)` | 按语义 FACS 键做参数级控制 |
| `clearAvatarPerformance(scope="all")` | 提前把表演控制权交还引擎；scope = all / facs / native |

调用 `setAvatar*` / `playAvatarMotion` 前先用 `listAvatarCapabilities()` 确认名称，
不要凭记忆猜。能力快照缺失或超过 120 秒未更新时，工具会请求前端重新上报，并返回
可操作的错误文案。

## 约束

- 情绪 / 表情 / 动作组名称来自能力快照；未知名称直接报错并回显可用值；
- `intensity` 与 FACS 值会夹到合法范围，越界部分写进 `clamped`；
- `hold_seconds` 夹到 `[0, 30]`，到期自动交还引擎；
- 图片模型没有动作组，请改用 `setAvatarExpression`；
- `clearAvatarPerformance` 只清除 agent 覆盖，不影响引擎自己的 idle / 眨眼。

## VFS

- `avatar://capabilities.json`：前端上报的当前模型能力快照
  （model_type / model_path / emotions / expressions / motions / facs_keys / profile_source）；
- `avatar://interactions.json`：最近 50 条用户与模型的交互（服务端时间、tier、kind）。

用户交互会分级回传：轻度（单击、停留）不打断你，下一轮以“（刚才用户与你互动：…）”
出现；重度（连续戳、长按、抚摸）立即打断并触发回应。需要主动查最近交互时读
`avatar://interactions.json`。
"""


def _now() -> float:
    return time.time()


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _str_list(value: Any) -> list[str]:
    """字符串列表化：非列表返回空，逐项 strip 并丢弃空串（空 Motions 组名是无意义请求）。"""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _hold_ms(seconds: Any, default_seconds: float) -> int:
    """hold_seconds → 毫秒，越界夹到 [0, HOLD_SECONDS_MAX]。"""
    number = _finite_number(seconds)
    if number is None:
        number = default_seconds
    return int(round(min(max(number, 0.0), HOLD_SECONDS_MAX) * 1000))


def _ok(
    command: str,
    applied: dict[str, Any] | None = None,
    clamped: list[str] | None = None,
    hold_ms: int = 0,
) -> str:
    return json.dumps(
        {
            "status": "ok",
            "command": command,
            "applied": applied or {},
            "clamped": clamped or [],
            "hold_ms": hold_ms,
        },
        ensure_ascii=False,
    )


def _err(message: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"status": "error", "error": message}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _normalize_capabilities(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """上报载荷 → 内部能力快照 + 被忽略的未知 FACS 键。"""
    model_type = str(raw.get("model_type") or "").strip().lower()
    if model_type not in MODEL_TYPES:
        model_type = "unknown"
    reported_facs = _str_list(raw.get("facs_keys"))
    unknown_facs = [key for key in reported_facs if key not in FACS_KEYS]
    snapshot = {
        "model_type": model_type,
        "model_path": str(raw.get("model_path") or "").strip(),
        "emotions": _str_list(raw.get("emotions")),
        "expressions": _str_list(raw.get("expressions")),
        "motions": _str_list(raw.get("motions")),
        "facs_keys": [key for key in reported_facs if key in FACS_KEYS],
        "profile_source": str(raw.get("profile_source") or "none").strip(),
        "at": _now(),
    }
    return snapshot, unknown_facs


def _summarize(items: list[dict[str, Any]]) -> str:
    """把同一批交互压成可读短句；重复的同类交互合并为「…（×N）」。

    鼠标掠过（hover）这类高频轻交互会在窗口内反复出现，逐条拼接会把备注撑成噪声。
    """
    order: list[str] = []
    counts: dict[str, int] = {}
    for item in items:
        text = str(item.get("summary") or item.get("kind") or "交互")
        if text not in counts:
            order.append(text)
            counts[text] = 0
        counts[text] += 1
    return "；".join(f"{text}（×{counts[text]}）" if counts[text] > 1 else text for text in order)


def _capability_notes(caps: dict[str, Any]) -> list[str]:
    notes = [
        "工具调用立即生效（早于该轮文本）；文本 token <{MotionName}> / <{EXPRESSION:Name}> "
        "在该句被 TTS 播到时生效，用于让动作穿插在语音中间。",
        "setAvatarParameters 使用语义 FACS 键（模型无关），hold_seconds 到期后自动交还 soullink 引擎。",
    ]
    if caps.get("model_type") == "images":
        notes.append(
            "图片模型没有动作组与参数层：用 setAvatarExpression 换图；"
            "playAvatarMotion / setAvatarParameters 会明确报错。"
        )
        return notes
    if not caps.get("motions"):
        notes.append("该模型未声明任何 Motions 组，playAvatarMotion 无可用名称。")
    if not caps.get("expressions"):
        notes.append("该模型未声明任何 Expressions（原生 exp3），setAvatarExpression 无可用名称。")
    if not caps.get("facs_keys"):
        notes.append("该模型无可用参数层（profile 生成失败？），setAvatarParameters 会明确报错。")
    return notes


class AvatarRealm(BaseRealm):
    """模型表演：六个工具 + 能力缓存 + 交互分级 + 只读 VFS。"""

    id = "avatar"
    state_scope = "agent"
    instance_scope = "agent"

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        # 能力缓存（实例级：每个 Agent 一份，随 realm 生命周期）
        self._capabilities: dict[str, Any] = {}
        self._capabilities_at: float = 0.0
        self._capabilities_requested_at: float = 0.0
        # 交互 ring buffer：服务端时钟入库，VFS / get_state 的数据源
        self._interactions: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=INTERACTION_BUFFER_MAX
        )
        self._last_note_at: float = 0.0

        self._vfs = VirtualFileSystem(owner_id="avatar")
        self._vfs.root.description = "Avatar 表演命名空间（只读投影）"
        self._vfs.root.add_child(
            VfsNode(
                name=CAPABILITIES_NODE,
                description="当前模型的表演能力快照（前端上报：情绪/表情/动作组/FACS 键）",
                provider=self._capabilities_content,
                should_be_included_in_search=False,
                removable=False,
            )
        )
        self._vfs.root.add_child(
            VfsNode(
                name=INTERACTIONS_NODE,
                description="最近用户与模型的交互记录（最多 50 条）",
                provider=self._interactions_content,
                should_be_included_in_search=False,
                removable=False,
            )
        )
        self._docs_vfs = VirtualFileSystem(root_name="avatar-docs", owner_id="avatar:docs")
        self._docs_vfs.root.description = "Avatar 命名空间说明"
        self._docs_vfs.root.add_child(
            VfsNode(
                name=README_NODE,
                content=Text(README_TEXT),
                description="Avatar 命名空间说明",
                should_be_included_in_search=False,
                removable=False,
            )
        )

    # ------------------------------------------------------------------
    # 四件套：挂载 / 提示词
    # ------------------------------------------------------------------

    def mounts(self) -> dict[str, VfsMount]:
        return {
            MOUNT_PREFIX: VfsMount(prefix=MOUNT_PREFIX, vfs=self._vfs, readonly=True),
            DOCS_PREFIX: VfsMount(
                prefix=DOCS_PREFIX,
                vfs=self._docs_vfs,
                readonly=True,
                description="Avatar 命名空间说明（README.md）",
            ),
        }

    def prompt_fragment(self) -> str:
        lines = [
            "[Avatar 表演]",
            "你可以直接控制当前模型（Live2D / 图片）的表演，工具调用立即生效（早于该轮文本）：",
            "- listAvatarCapabilities()：先查当前模型可用的情绪/表情/动作组/FACS 键，不要凭记忆猜名字。",
            "- setAvatarEmotion(emotion, intensity)：切换情绪（驱动引擎的 VAD 表演层，连续过渡）。",
            "- setAvatarExpression(name, hold_seconds)：切换原生表情（exp3；图片模型下是情绪图组）。",
            "- playAvatarMotion(name, hold_seconds)：播放原生动作（motion3 组名；图片模型不可用）。",
            '- setAvatarParameters(facs, hold_seconds)：按语义 FACS 键（模型无关）做参数级控制，'
            '例如 {"headZ": 0.4} 歪头。',
            "- clearAvatarPerformance(scope)：提前把表演控制权交还引擎。",
            "使用条件：想“现在立刻”改变情绪/表情/动作/姿态时用这些工具；想让动作穿插在语音中间、"
            "跟着某句话出现时，在输出里写 <{MotionName}> / <{EXPRESSION:Name}>"
            "（该 token 在所属句子被播到时生效）。",
            "两者同属 agent 表演层，共用同一个原生覆盖槽：后写覆盖前写，hold_seconds 到期后自动交还引擎。",
            "用户对模型的交互会分级回传给你：轻度（单击、鼠标在你身上停留）不打断你，"
            "会在下一轮消息里以“（刚才用户与你互动：…）”出现；"
            "重度（连续戳、长按、来回抚摸）会立即打断并触发你回应。"
            "注意：用户拖动模型只是在挪位置，不算互动，也不会回传——不要把它当成被抚摸。",
            "需要主动查阅最近交互时读 avatar://interactions.json。",
        ]
        if self._capabilities:
            lines.append(
                f"当前模型：{self._capabilities.get('model_type')}；"
                f"情绪 {len(self._capabilities.get('emotions') or [])} 个、"
                f"表情 {len(self._capabilities.get('expressions') or [])} 个、"
                f"动作组 {len(self._capabilities.get('motions') or [])} 个、"
                f"可用 FACS 键 {len(self._capabilities.get('facs_keys') or [])} 个。"
            )
        else:
            lines.append(
                "当前尚未收到前端的能力上报（模型未加载完成？）：这些工具会明确报错，并自动请求前端"
                "重新上报；稍等片刻重试即可（也可先 listAvatarCapabilities() 确认）。"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 宿主消息：能力上报 / 交互 / 状态
    # ------------------------------------------------------------------

    async def on_message(self, message: RealmMessage) -> str:
        """``agent.send_to_realm("avatar", name, data)`` 的落点。

        认三个动作（只看名字最后一段）：

        - ``avatar.report_capabilities``：``{"capabilities": {...}}``
        - ``avatar.interaction``：``{"interaction": {"tier", "kind", "at", ...}}``
        - ``avatar.get_state``：返回能力快照 + 最近交互

        未知动作抛 ``RealmError``（拼错名字要立刻发现）；载荷非法按 faust 的形状返回
        ``{"status":"error","detail":...}``。
        """
        verb = message.name.rsplit(".", 1)[-1].strip().lower()
        data = message.data
        if verb == "get_state":
            return self._state_json()
        if verb == "report_capabilities":
            return json.dumps(self._handle_report(data), ensure_ascii=False)
        if verb == "interaction":
            return json.dumps(self._handle_interaction(data), ensure_ascii=False)
        raise RealmError(
            f"avatar realm 不认识消息 {message.name!r}"
            "（支持 avatar.report_capabilities / avatar.interaction / avatar.get_state）"
        )

    def _state_json(self) -> str:
        return json.dumps(
            {
                "status": "ok",
                "capabilities": self._capabilities_snapshot(),
                "capabilities_age": (
                    round(_now() - self._capabilities_at, 1) if self._capabilities else None
                ),
                "interactions": list(self._interactions),
            },
            ensure_ascii=False,
        )

    def _handle_report(self, data: dict[str, Any]) -> dict[str, Any]:
        raw = data.get("capabilities")
        if not isinstance(raw, dict):
            return {"status": "error", "detail": "capabilities must be an object"}
        snapshot, unknown_facs = _normalize_capabilities(raw)
        self._capabilities = snapshot
        self._capabilities_at = float(snapshot["at"])
        log.info(
            "能力上报: type=%s path=%s motions=%d expressions=%d facs=%d profile=%s",
            snapshot["model_type"],
            snapshot["model_path"],
            len(snapshot["motions"]),
            len(snapshot["expressions"]),
            len(snapshot["facs_keys"]),
            snapshot["profile_source"],
        )
        return {
            "status": "ok",
            "model_type": snapshot["model_type"],
            "facs_key_count": len(snapshot["facs_keys"]),
            "unknown_facs_keys": unknown_facs,
        }

    def _handle_interaction(self, data: dict[str, Any]) -> dict[str, Any]:
        raw = data.get("interaction")
        if not isinstance(raw, dict):
            return {"status": "error", "detail": "interaction must be an object"}
        tier = str(raw.get("tier") or "").strip().lower()
        if tier not in INTERACTION_TIERS:
            return {
                "status": "error",
                "detail": f"tier must be one of {list(INTERACTION_TIERS)}: {tier!r}",
            }
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in INTERACTION_KINDS:
            return {
                "status": "error",
                "detail": f"kind must be one of {list(INTERACTION_KINDS)}: {kind!r}",
            }
        reported_at = _finite_number(raw.get("at"))
        if reported_at is None:
            return {"status": "error", "detail": "at must be a finite number"}

        record = dict(raw)
        record["tier"] = tier
        record["kind"] = kind
        record["reported_at"] = reported_at
        # 入库时间以服务端时钟为准：前端时钟漂移会让备注游标（_last_note_at）失效
        record["at"] = _now()
        if not str(record.get("summary") or "").strip():
            record["summary"] = f"用户与模型交互（{kind}）"
        self._interactions.append(record)

        now = record["at"]
        fresh = self._fresh_interactions(now)
        triggered = False
        if tier == "heavy":
            ctx = self._require_ctx()
            # 先打断（只在真有回合时），再 push —— push 会开新回合回应
            if ctx.turn is not None:
                ctx.interrupt("avatar_interaction")
            ctx.push(
                f"用户与你互动：{_summarize(fresh)}",
                bucket="major",
                origin="avatar",
            )
            triggered = True
        elif fresh:
            # 轻度交互不打断：等下一个安全点物化；游标保证同一批只注入一次
            self._last_note_at = now
            self._require_ctx().inject(
                f"（刚才用户与你互动：{_summarize(fresh)}）",
                source="avatar.interaction",
            )
        return {"status": "ok", "tier": tier, "nudge": [], "triggered": triggered}

    def _fresh_interactions(self, now: float) -> list[dict[str, Any]]:
        """游标之后、TTL 之内的交互（ring buffer 本身不消费，仍是 VFS 的数据源）。"""
        return [
            item
            for item in self._interactions
            if float(item.get("at") or 0.0) > self._last_note_at
            and now - float(item.get("at") or 0.0) <= INTERACTION_NOTE_TTL_SECONDS
        ]

    # ------------------------------------------------------------------
    # 能力缓存 / 前端上报请求
    # ------------------------------------------------------------------

    def _capabilities_snapshot(self) -> dict[str, Any]:
        return dict(self._capabilities)

    def _interactions_snapshot(self) -> dict[str, Any]:
        return {
            "count": len(self._interactions),
            "max": INTERACTION_BUFFER_MAX,
            "interactions": list(self._interactions),
        }

    def _request_capabilities(self) -> None:
        """请求前端重新上报能力；同一节流窗内只发一次（每个 Avatar 工具调用都会走到这里）。"""
        now = _now()
        if now - self._capabilities_requested_at < CAPABILITY_REQUEST_MIN_INTERVAL_SECONDS:
            return
        self._capabilities_requested_at = now
        if self.ctx is not None:
            self.ctx.emit("avatar.request_capabilities")

    def _capabilities_error(self) -> str | None:
        """能力缓存不可用时的错误文案；可用返回 None。

        缓存在前端加载模型时上报一次，后端重启/前端重连都会让它落空或过期，工具自己
        等不回来——因此这里顺带请求前端立刻补报。
        """
        if not self._capabilities:
            self._request_capabilities()
            return "前端尚未上报模型能力（模型可能未加载完成），已请求前端重新上报，请稍后重试"
        age = _now() - self._capabilities_at
        if age > CAPABILITY_STALE_SECONDS:
            self._request_capabilities()
            return f"前端已 {age:.0f} 秒未上报能力（连接断开？），已请求前端重新上报，请稍后重试"
        return None

    # ------------------------------------------------------------------
    # 内部：上下文 / 命令下发
    # ------------------------------------------------------------------

    def _require_ctx(self) -> RealmContext:
        if self.ctx is None:
            raise RealmError("avatar realm 尚未 start()，无法与前端交互")
        return self.ctx

    def _send(self, command: str, payload: dict[str, Any]) -> None:
        """下发一条表演命令（前端转成 WS ``avatar.command`` 帧）。"""
        self._require_ctx().emit("avatar.command", {"command": command, "payload": payload})

    # ------------------------------------------------------------------
    # 工具（名字/参数/返回 JSON 形状与 faust 一致）
    # ------------------------------------------------------------------

    @realm_tool
    async def listAvatarCapabilities(self) -> str:
        """获取当前模型（Live2D / 图片）真正可用的表演能力。

        事实源是前端加载模型后的上报：情绪名、原生表情名、原生动作组名、语义 FACS 键。
        调用 setAvatar* 之前先用它确认名称，不要凭记忆猜。

        Returns:
            str(json): model_type / model_path / emotions / expressions / motions / facs_keys /
                       profile_source / capabilities_age / notes。失败时 {"status":"error",...}。
        """
        error = self._capabilities_error()
        if error:
            return _err(error)
        caps = self._capabilities_snapshot()
        return json.dumps(
            {
                "status": "ok",
                "model_type": caps.get("model_type"),
                "model_path": caps.get("model_path"),
                "emotions": caps.get("emotions") or [],
                "expressions": caps.get("expressions") or [],
                "motions": caps.get("motions") or [],
                "facs_keys": caps.get("facs_keys") or [],
                "profile_source": caps.get("profile_source"),
                "capabilities_age": round(_now() - self._capabilities_at, 1),
                "notes": _capability_notes(caps),
            },
            ensure_ascii=False,
        )

    @realm_tool
    async def setAvatarEmotion(self, emotion: str, intensity: float = 0.6) -> str:
        """切换模型情绪（连续过渡、不打断 idle/眨眼）。

        可用情绪名见 listAvatarCapabilities() 的 emotions。

        Args:
            emotion (str): 情绪名。
            intensity (float): 强度 0~1，越界会被夹取并写进 clamped，默认 0.6。

        Returns:
            str(json): {"status":"ok","command":"AVATAR_EMOTION",...} 或 {"status":"error",...}。
        """
        error = self._capabilities_error()
        if error:
            return _err(error)
        available = list(self._capabilities.get("emotions") or [])
        name = str(emotion or "").strip()
        if name not in available:
            return _err(f"未知情绪: {name}", available=available)
        value = _finite_number(intensity)
        if value is None:
            return _err(f"intensity 必须是有穷数: {intensity!r}")
        bounded = min(max(value, 0.0), 1.0)
        clamped = ["intensity"] if abs(bounded - value) > 1e-9 else []
        applied = {"emotion": name, "intensity": round(bounded, 4)}
        self._send("AVATAR_EMOTION", applied)
        return _ok("AVATAR_EMOTION", applied=applied, clamped=clamped)

    @realm_tool
    async def setAvatarExpression(self, name: str, hold_seconds: float = 3.0) -> str:
        """切换原生表情并保持 hold_seconds。

        名称见 listAvatarCapabilities() 的 expressions；图片模型下换的是情绪图组（emotions）。
        保持期间引擎不抢表情，到期自动交还。

        Args:
            name (str): 表情名（图片模型下为情绪图组名）。
            hold_seconds (float): 保持秒数，夹到 [0, 30]，默认 3。

        Returns:
            str(json): {"status":"ok","command":"AVATAR_EXPRESSION",...} 或 {"status":"error",...}。
        """
        error = self._capabilities_error()
        if error:
            return _err(error)
        if self._capabilities.get("model_type") == "images":
            available = list(self._capabilities.get("emotions") or [])
            label = "情绪图组"
        else:
            available = list(self._capabilities.get("expressions") or [])
            label = "表情"
        target = str(name or "").strip()
        if target not in available:
            return _err(f"未知{label}: {target}", available=available)
        hold_ms = _hold_ms(hold_seconds, HOLD_SECONDS_DEFAULT)
        self._send("AVATAR_EXPRESSION", {"name": target, "hold_ms": hold_ms})
        return _ok("AVATAR_EXPRESSION", applied={"name": target}, hold_ms=hold_ms)

    @realm_tool
    async def playAvatarMotion(self, name: str, hold_seconds: float | None = None) -> str:
        """播放原生动作（motion3 组名，见 listAvatarCapabilities() 的 motions）。

        图片模型没有动作组，调用会明确报错，请改用 setAvatarExpression。

        Args:
            name (str): 动作组名。
            hold_seconds (float, optional): 保持秒数，夹到 [0, 30]，默认 3。

        Returns:
            str(json): {"status":"ok","command":"AVATAR_MOTION",...} 或 {"status":"error",...}。
        """
        error = self._capabilities_error()
        if error:
            return _err(error)
        if self._capabilities.get("model_type") == "images":
            return _err("图片模型没有动作组，请改用 setAvatarExpression")
        available = list(self._capabilities.get("motions") or [])
        target = str(name or "").strip()
        if target not in available:
            return _err(f"未知动作: {target}", available=available)
        hold_ms = _hold_ms(hold_seconds, HOLD_SECONDS_DEFAULT)
        self._send("AVATAR_MOTION", {"name": target, "hold_ms": hold_ms})
        return _ok("AVATAR_MOTION", applied={"name": target}, hold_ms=hold_ms)

    @realm_tool
    async def setAvatarParameters(self, facs: dict[str, float], hold_seconds: float = 3.0) -> str:
        """按语义 FACS 键（模型无关）做参数级控制。

        例如 {"headZ": 0.4} 歪头、{"gazeX": -0.5} 看向左侧。可用键见
        listAvatarCapabilities() 的 facs_keys；值域 [-1, 1]，越界会被夹取并写进 clamped。
        保持 hold_seconds 后自动交还引擎。

        Args:
            facs (dict[str, float]): FACS 键 → 数值。
            hold_seconds (float): 保持秒数，夹到 [0, 30]，默认 3。

        Returns:
            str(json): {"status":"ok","command":"AVATAR_FACS","applied":{...},"clamped":[...],
                        "hold_ms":3000} 或错误。
        """
        error = self._capabilities_error()
        if error:
            return _err(error)
        available = list(self._capabilities.get("facs_keys") or [])
        if not available:
            return _err("当前模型无可用参数层（图片模型或 profile 生成失败）")
        if not isinstance(facs, dict) or not facs:
            return _err("facs 必须是非空对象", available=available)
        keys = [str(key).strip() for key in facs]
        unusable = [key for key in keys if key not in available]
        if unusable:
            return _err(f"键不可用: {', '.join(unusable)}", available=available)
        applied: dict[str, float] = {}
        clamped: list[str] = []
        for key, raw_value in facs.items():
            name = str(key).strip()
            value = _finite_number(raw_value)
            if value is None:
                return _err(f"参数值必须是有穷数: {name}={raw_value!r}")
            bounded = min(max(value, -1.0), 1.0)
            if abs(bounded - value) > 1e-9:
                clamped.append(name)
            applied[name] = round(bounded, 4)
        hold_ms = _hold_ms(hold_seconds, HOLD_SECONDS_DEFAULT)
        self._send("AVATAR_FACS", {"facs": applied, "hold_ms": hold_ms})
        return _ok("AVATAR_FACS", applied=applied, clamped=clamped, hold_ms=hold_ms)

    @realm_tool
    async def clearAvatarPerformance(self, scope: str = "all") -> str:
        """提前清除 agent 对模型的表演覆盖，把控制权交还 soullink 引擎。

        Args:
            scope (str): "all"（全部）/ "facs"（参数层）/ "native"（原生表情与动作）。

        Returns:
            str(json): {"status":"ok","command":"AVATAR_CLEAR",...} 或 {"status":"error",...}。
        """
        target = str(scope or "all").strip().lower()
        if target not in CLEAR_SCOPES:
            return _err(f"未知 scope: {target}", available=list(CLEAR_SCOPES))
        self._send("AVATAR_CLEAR", {"scope": target})
        return _ok("AVATAR_CLEAR", applied={"scope": target})

    # ------------------------------------------------------------------
    # VFS 投影
    # ------------------------------------------------------------------

    def _capabilities_content(self, _node: VfsNode) -> VfsContent:
        return Text(json.dumps(self._capabilities_snapshot(), ensure_ascii=False, indent=2))

    def _interactions_content(self, _node: VfsNode) -> VfsContent:
        return Text(json.dumps(self._interactions_snapshot(), ensure_ascii=False, indent=2))
