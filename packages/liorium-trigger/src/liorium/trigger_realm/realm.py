"""``TriggerRealm`` —— 定时 / 事件 / py-eval 触发器 + 四档投递优先级。

一个能力 = 四件套 + 后台轮询：

- **工具**：``trigger_list`` / ``trigger_add`` / ``trigger_remove``；
- **VFS**：``trigger://docs/TRIGGER.md``（只读，随包发布的使用说明）；
- **状态**：``state_scope="agent"`` ⇒ ``<inbox>/realm_state/trigger.json``；
- **prompt 片段**：告诉模型有哪些工具、四档优先级与文档位置；
- **后台轮询**：``ctx.spawn`` 一个任务，按最近到期时间唤醒，到点用 ``ctx.push`` 投递。

优先级与 Agent 的 ``Bucket`` 一一对应（字符串值相同），本包不 import ``liorium.agent``：

- ``IMMEDIATE`` / ``MAJOR``：开回合（抢占 / 排队）；
- ``BATCHED``：参与合批窗口；
- ``ENVIRONMENT``：永不开回合，只做上下文。

``config`` 可覆盖：

- ``poll_interval``（默认 ``0.5`` 秒）：``py-eval`` 的最小求值间隔，也是后台轮询的上限；
- ``auto_poll``（默认 ``True``）：``False`` 时不启动后台任务，宿主自己调用 ``poll_once()``。
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import datetime as dt
import json
import time
from collections.abc import Mapping
from importlib import resources
from typing import Any

from liorium.core.errors import RealmError
from liorium.core.types import Text
from liorium.realm_base import BaseRealm, RealmMessage, TurnInfo, realm_tool
from liorium.vfs.fs import VirtualFileSystem
from liorium.vfs.node import VfsMount, VfsNode

from .models import (
    BaseTrigger,
    DateTimeTrigger,
    EventTrigger,
    IntervalTrigger,
    PyEvalTrigger,
    parse_trigger,
    render_trigger_text,
    trigger_to_dict,
)

MOUNT_PREFIX = "/trigger"
"""挂载点（``trigger://`` ≡ ``/trigger``）。"""

DOCS_DIR = "docs"
"""VFS 内的文档目录。"""

DOC_NAME = "TRIGGER.md"
"""使用说明文件名：``trigger://docs/TRIGGER.md``。"""

DOC_URI = "trigger://docs/TRIGGER.md"
"""文档的 URI 形式（与 ``/trigger/docs/TRIGGER.md`` 等价）。"""

_STATE_KEY = "triggers"
"""触发器列表在 realm 状态文件里的键。"""


def _load_doc() -> str:
    """读取随包发布的 ``docs/TRIGGER.md``（缺文件就是安装损坏，直接报错）。"""
    return resources.files("liorium.trigger_realm").joinpath(DOCS_DIR, DOC_NAME).read_text(
        encoding="utf-8"
    )


class TriggerRealm(BaseRealm):
    """触发器能力包：持久化触发器 + 后台轮询 + 四档 ``ctx.push``。"""

    id = "trigger"
    state_scope = "agent"

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        self.poll_interval = float(self.config.get("poll_interval", 0.5))
        if self.poll_interval <= 0:
            raise ValueError("trigger 的 poll_interval 必须 > 0")
        self.auto_poll = bool(self.config.get("auto_poll", True))

        self._triggers: dict[str, BaseTrigger] = {}
        self._last_interaction_ts = 0.0
        self._wake = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None
        self._stopping = False

        self._vfs = VirtualFileSystem(owner_id="trigger")
        self._vfs.root.description = "触发器命名空间"
        docs = VfsNode(name=DOCS_DIR, is_directory=True, description="触发器使用说明")
        docs.add_child(
            VfsNode(
                name=DOC_NAME,
                content=Text(_load_doc()),
                description="触发器类型 / 四档优先级 / 工具与宿主消息的完整用法",
            )
        )
        self._vfs.root.add_child(docs)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        raw = await self.state.get(_STATE_KEY, [])
        if not isinstance(raw, list):
            raise ValueError(f"trigger 状态里的 {_STATE_KEY} 不是列表: {type(raw).__name__}")
        loaded: dict[str, BaseTrigger] = {}
        for item in raw:
            try:
                trigger = parse_trigger(item)
            except Exception as exc:
                raise ValueError(f"trigger 状态里有非法触发器 {item!r}: {exc}") from exc
            if trigger.id in loaded:
                raise ValueError(f"trigger 状态里 id 重复: {trigger.id}")
            loaded[trigger.id] = trigger
        self._triggers = loaded
        self._last_interaction_ts = 0.0
        self._stopping = False
        self._wake = asyncio.Event()
        if self.auto_poll:
            self._task = self.ctx.spawn(self._watch(), name="trigger:watch")

    async def on_stop(self) -> None:
        self._stopping = True
        self._wake.set()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def on_turn_start(self, turn: TurnInfo) -> None:
        """用户回合开始时刷新 ``USER_IDLE_SEC`` 的计时起点（触发器回合不算）。"""
        if turn.origin == "user":
            self._last_interaction_ts = time.time()

    # ------------------------------------------------------------------
    # 四件套：挂载 / prompt / 工具
    # ------------------------------------------------------------------

    def mounts(self) -> dict[str, VfsMount]:
        return {
            MOUNT_PREFIX: VfsMount(
                prefix=MOUNT_PREFIX,
                vfs=self._vfs,
                readonly=True,
                description="触发器使用说明（docs/TRIGGER.md）",
            )
        }

    def prompt_fragment(self) -> str:
        return (
            f"触发器（`{DOC_URI}`，只读；详细用法先读它）：\n"
            "- `trigger_list` 列出现有触发器；`trigger_add` 接收一条触发器 JSON（同 id 覆盖）；"
            "`trigger_remove` 按 id 删除。\n"
            "- 四种类型：`datetime`（到点一次）、`interval`（固定间隔）、"
            "`py-eval`（表达式为真就触发）、`event`（下一次轮询触发一次后删除）。\n"
            "- 四档优先级：`IMMEDIATE` 抢当前回合；`MAJOR` 排队等本轮结束（默认）；"
            "`BATCHED` 按合批窗口合并；`ENVIRONMENT` 永不开回合，只作为上下文搭车。\n"
            "- 触发器到点只会唤醒你，不会替你做决定；删除触发器不会撤回已经投递的唤醒。"
        )

    @realm_tool
    async def trigger_list(self) -> str:
        """列出当前所有触发器（JSON，含类型、优先级、下次到期相关信息）。"""
        return self.trigger_information()

    @realm_tool
    async def trigger_add(self, trigger_json: str) -> str:
        r"""添加或覆盖一条触发器（同 id 覆盖旧的）。

        通用字段：id、type、priority（immediate / major / batched / environment，
        默认 major）、recall_description（可选）、lifespan（可选，秒）。
        类型专属：interval → interval_seconds；datetime → target
        （"YYYY-MM-DD HH:MM:SS" 或 ISO 8601）；py-eval → eval_code；
        event → event_name，可选 payload（对象）。

        示例：{"id":"heartbeat","type":"interval","interval_seconds":300,
               "priority":"major","recall_description":"每 5 分钟自检一次"}

        py-eval 在进程内执行任意 Python 表达式（可用 HOUR / MINUTE / SECOND /
        WEEKDAY / MONTH / DAY / EPOCH / FREETIME_MIN / USER_IDLE_SEC），只应存可信代码。

        Args:
            trigger_json (str): 触发器 JSON 字符串。
        """
        try:
            trigger = await self.add_trigger(trigger_json)
        except Exception as exc:  # noqa: BLE001 - 工具把错误变成文本，不中断回合
            return f"添加触发器出错: {exc}"
        return f"触发器添加成功：{trigger.id}（{trigger.type} / {trigger.priority.value}）"

    @realm_tool
    async def trigger_remove(self, trigger_id: str) -> str:
        """按 id 删除一个触发器；不会撤回已经投递到 Agent 的唤醒。

        Args:
            trigger_id (str): 触发器 id。
        """
        try:
            removed = await self.remove_trigger(trigger_id)
        except Exception as exc:  # noqa: BLE001
            return f"移除触发器出错: {exc}"
        if not removed:
            return f"错误：没有 id 为 {trigger_id!r} 的触发器"
        return f"触发器移除成功，ID: {trigger_id}"

    # ------------------------------------------------------------------
    # 公共读写 API（宿主 / 测试 / on_message 共用）
    # ------------------------------------------------------------------

    def list_triggers(self) -> list[dict[str, Any]]:
        """当前触发器快照（按添加顺序）。"""
        return [trigger_to_dict(trigger) for trigger in self._triggers.values()]

    def get_trigger(self, trigger_id: str) -> dict[str, Any] | None:
        trigger = self._triggers.get(str(trigger_id or "").strip())
        return trigger_to_dict(trigger) if trigger is not None else None

    def trigger_information(self) -> str:
        """``trigger_list`` 的返回文本（稳定 JSON）。"""
        return json.dumps(
            {"triggers": self.list_triggers()},
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    async def add_trigger(
        self, trigger: BaseTrigger | Mapping[str, Any] | str
    ) -> BaseTrigger:
        """添加/覆盖一条触发器并立刻落盘；非法输入抛 ``ValueError``。"""
        if isinstance(trigger, BaseTrigger):
            parsed = trigger
        elif isinstance(trigger, str):
            try:
                raw = json.loads(trigger)
            except json.JSONDecodeError as exc:
                raise ValueError(f"无效的触发器 JSON: {exc}") from exc
            parsed = parse_trigger(raw)
        else:
            parsed = parse_trigger(trigger)
        self._triggers[parsed.id] = parsed
        await self._persist()
        self._emit_changed("added", parsed)
        self._wake.set()
        return parsed

    async def update_trigger(
        self, trigger_id: str, trigger: BaseTrigger | Mapping[str, Any] | str
    ) -> BaseTrigger:
        """按 id 覆盖一条触发器（``id`` 以参数为准）。"""
        target = str(trigger_id or "").strip()
        if not target:
            raise ValueError("update_trigger 需要非空 id")
        if isinstance(trigger, BaseTrigger):
            payload: Any = trigger.model_dump()
        elif isinstance(trigger, str):
            payload = json.loads(trigger)
        else:
            payload = dict(trigger)
        if not isinstance(payload, Mapping):
            raise ValueError("触发器必须是对象")
        data = dict(payload)
        data["id"] = target
        current = self._triggers.get(target)
        if current is not None and "type" not in data:
            # 局部更新：只改给出的字段，其余沿用当前触发器（``type`` 变则整体替换）。
            data = {**trigger_to_dict(current), **data}
        return await self.add_trigger(data)

    async def remove_trigger(self, trigger_id: str) -> bool:
        """删除一条触发器；返回是否真的删掉了。"""
        target = str(trigger_id or "").strip()
        removed = self._triggers.pop(target, None)
        if removed is None:
            return False
        await self._persist()
        self._emit_changed("removed", removed)
        self._wake.set()
        return True

    async def clear_triggers(self) -> int:
        """清空全部触发器，返回被清掉的条数。"""
        count = len(self._triggers)
        if not count:
            return 0
        removed = list(self._triggers.values())
        self._triggers.clear()
        await self._persist()
        self._emit_changed("cleared", removed[0] if removed else None)
        self._wake.set()
        return count

    # ------------------------------------------------------------------
    # 后台轮询 / 判定
    # ------------------------------------------------------------------

    async def _watch(self) -> None:
        """按最近到期时间睡眠；``py-eval`` 至少每 ``poll_interval`` 秒求值一次。"""
        while not self._stopping:
            delay = self._next_delay(time.time())
            if delay is None:
                await self._wake.wait()
            elif delay > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
            if self._stopping:
                break
            self._wake.clear()
            await self.poll_once()

    def _next_delay(self, now: float) -> float | None:
        """距下一次需要轮询的秒数；``None`` = 没有触发器，等待添加信号。"""
        delays: list[float] = []
        for trigger in self._triggers.values():
            if trigger.lifespan is not None:
                delays.append(max(0.0, trigger.created_at + trigger.lifespan - now))
            if isinstance(trigger, DateTimeTrigger):
                delays.append(max(0.0, trigger.target.timestamp() - now))
            elif isinstance(trigger, IntervalTrigger):
                delays.append(max(0.0, trigger.last_triggered + trigger.interval_seconds - now))
            elif isinstance(trigger, PyEvalTrigger):
                delays.append(self.poll_interval)
            elif isinstance(trigger, EventTrigger):
                delays.append(0.0)
        return min(delays) if delays else None

    async def poll_once(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """检查一轮触发器并投递到期的唤醒；返回本轮到点的触发器快照。

        ``now`` 可注入（秒，epoch）；默认取 ``time.time()``。单测用它避免 sleep。
        """
        if self.ctx is None:
            return []
        now_ts = time.time() if now is None else float(now)
        fired: list[dict[str, Any]] = []
        changed = False
        for trigger in list(self._triggers.values()):
            if self._is_expired(trigger, now_ts):
                del self._triggers[trigger.id]
                changed = True
                self.log.info("触发器 %s 已过 lifespan，删除（未触发）", trigger.id)
                continue
            if not self._is_due(trigger, now_ts):
                continue
            if not self._fire(trigger):
                continue
            fired.append(trigger_to_dict(trigger))
            if isinstance(trigger, (DateTimeTrigger, EventTrigger)):
                del self._triggers[trigger.id]
            elif isinstance(trigger, IntervalTrigger):
                trigger.last_triggered = now_ts
            changed = True
        if changed:
            await self._persist()
        return fired

    def _is_expired(self, trigger: BaseTrigger, now: float) -> bool:
        return trigger.lifespan is not None and trigger.created_at + trigger.lifespan <= now

    def _is_due(self, trigger: BaseTrigger, now: float) -> bool:
        if isinstance(trigger, DateTimeTrigger):
            return now >= trigger.target.timestamp()
        if isinstance(trigger, IntervalTrigger):
            return now - trigger.last_triggered >= trigger.interval_seconds
        if isinstance(trigger, EventTrigger):
            return True
        if isinstance(trigger, PyEvalTrigger):
            return self._eval_trigger(trigger, now)
        return False

    def _eval_trigger(self, trigger: PyEvalTrigger, now: float) -> bool:
        try:
            return bool(
                eval(  # noqa: S307 - 与 faust 触发器系统一致的显式能力
                    trigger.eval_code,
                    {"__builtins__": builtins},
                    self._pyeval_context(now),
                )
            )
        except Exception as exc:  # noqa: BLE001 - 单条表达式失败不拖垮轮询
            self.log.error("评估触发器 %s 出错: %s", trigger.id, exc)
            return False

    def _pyeval_context(self, now: float) -> dict[str, Any]:
        """py-eval 触发器可用的只读常量快照。"""
        moment = dt.datetime.fromtimestamp(now)
        idle_sec = (now - self._last_interaction_ts) if self._last_interaction_ts > 0 else 1e9
        return {
            "HOUR": moment.hour,
            "MINUTE": moment.minute,
            "SECOND": moment.second,
            "WEEKDAY": moment.weekday(),  # 0=周一 … 6=周日
            "MONTH": moment.month,
            "DAY": moment.day,
            "EPOCH": now,
            "FREETIME_MIN": idle_sec / 60.0,
            "USER_IDLE_SEC": idle_sec,
        }

    def _fire(self, trigger: BaseTrigger) -> bool:
        """把一条到点的触发器投进 Agent；没有宿主端口时记日志并放弃。"""
        if self.ctx is None:
            return False
        try:
            entry_id = self.ctx.push(
                render_trigger_text(trigger),
                bucket=trigger.priority.value,
                origin=f"trigger:{trigger.id}",
            )
        except RealmError as exc:
            self.log.warning("触发器 %s 投递失败: %s", trigger.id, exc)
            return False
        self.ctx.emit(
            "trigger.fired",
            {
                "id": trigger.id,
                "type": trigger.type,
                "priority": trigger.priority.value,
                "entry_id": entry_id,
            },
        )
        return True

    async def _persist(self) -> None:
        await self.save(**{_STATE_KEY: self.list_triggers()})

    def _emit_changed(self, action: str, trigger: BaseTrigger | None) -> None:
        if self.ctx is None:
            return
        self.ctx.emit(
            "trigger.changed",
            {
                "action": action,
                "id": trigger.id if trigger is not None else "",
                "count": len(self._triggers),
                "ids": list(self._triggers),
            },
        )

    # ------------------------------------------------------------------
    # 宿主消息（不经模型）
    # ------------------------------------------------------------------

    async def on_message(self, message: RealmMessage) -> str:
        """``agent.send_to_realm("trigger", name, data)`` 的落点。

        只看名字最后一段：``list`` / ``add`` / ``update`` / ``remove`` / ``clear``。
        ``add`` / ``update`` 的 ``data`` 可以直接是触发器对象，也可以包在 ``trigger``
        或 ``trigger_json`` 里。业务错误返回 ``错误：…`` 文本（不抛）；未知消息名抛错。
        """
        verb = message.name.rsplit(".", 1)[-1].strip().lower()
        data = dict(message.data)
        if verb == "list":
            return self.trigger_information()
        if verb in ("add", "update"):
            payload = self._message_payload(data)
            if verb == "update":
                target = str(data.get("id") or "").strip()
                if not target:
                    return "错误：update 需要 id"
                try:
                    trigger = await self.update_trigger(target, payload)
                except Exception as exc:  # noqa: BLE001 - 与工具一样返回文本
                    return f"错误：{exc}"
                return f"已更新触发器 {trigger.id}（{trigger.type} / {trigger.priority.value}）"
            try:
                trigger = await self.add_trigger(payload)
            except Exception as exc:  # noqa: BLE001 - 与工具一样返回文本
                return f"错误：{exc}"
            return f"已添加触发器 {trigger.id}（{trigger.type} / {trigger.priority.value}）"
        if verb == "remove":
            target = str(data.get("id") or "").strip()
            if not target:
                return "错误：remove 需要 id"
            removed = await self.remove_trigger(target)
            return f"已删除触发器 {target}" if removed else f"错误：没有 id 为 {target!r} 的触发器"
        if verb == "clear":
            count = await self.clear_triggers()
            return f"已清空 {count} 个触发器"
        raise RealmError(
            f"trigger realm 不认识消息 {message.name!r}"
            "（支持 trigger.list / trigger.add / trigger.update / trigger.remove / trigger.clear）"
        )

    @staticmethod
    def _message_payload(data: Mapping[str, Any]) -> Any:
        nested = data.get("trigger")
        if isinstance(nested, Mapping):
            return dict(nested)
        if "trigger_json" in data:
            return data["trigger_json"]
        return dict(data)


__all__ = [
    "DOC_NAME",
    "DOCS_DIR",
    "DOC_URI",
    "MOUNT_PREFIX",
    "TriggerRealm",
]
