"""``TodoRealm`` —— 状态化待办能力包（``todo://todo.md``）。

一个能力 = 四件套 + 第五拍：

- **VFS**：``todo://`` 可写，单文件 ``todo://todo.md``。``read`` 看清单、``write`` 覆盖
  整份、``edit`` 改一行或删一行 —— 没有专用工具，核心工具就是操作界面；
- **状态**：``state_scope="agent"`` ⇒ ``<inbox>/realm_state/todo.json``，每次写入立刻落盘；
- **prompt 片段**：告诉模型文档格式、四个状态与"什么时候该改状态"；
- **周期上下文**：``context_every=50``、``context_first=True`` —— 每 50 个回合给一次机会，
  只有存在 ``pending`` / ``processing`` 项时才真正注入；清单空着**不消费周期**。

每个 Agent（含子代理）各有自己的 VFS，所以 ``todo://`` 天然是"自己的清单"。
框架写的保留键 ``__context_due__`` 也在同一个状态文件里（``RealmManager`` 管），
本 realm 只读写 ``items`` / ``next_id`` 两个键。
"""

from __future__ import annotations

from typing import Any

from liorium.core.errors import RealmError
from liorium.core.types import ContextItem, Text, VfsContent, content_to_text
from liorium.realm_base import BaseRealm, RealmMessage, TurnInfo, utc_stamp
from liorium.vfs.fs import VirtualFileSystem
from liorium.vfs.node import VfsMount, VfsNode

from .model import (
    ACTIVE_STATES,
    STATES,
    Todo,
    counts_line,
    open_items,
    parse_document,
    parse_state,
    render_context,
    render_document,
    render_item,
    render_list,
    sort_items,
)

MOUNT_PREFIX = "/todo"
"""挂载点（``todo://`` ≡ ``/todo``）。"""

DOC_NAME = "todo.md"
"""清单文件名：``todo://todo.md``。"""


class TodoRealm(BaseRealm):
    """待办清单：一个可写 VFS 文档 + 周期提醒。"""

    id = "todo"
    state_scope = "agent"

    # 第五拍：每 50 个 run() 给一次机会；第 1 回合先提醒一次（针对从上次启动遗留的待办）。
    # RealmSpec.config["context_every"] / ["context_first"] 可覆盖（框架认这两个键）。
    context_every = 50
    context_first = True

    def __init__(self, spec: Any = None) -> None:
        super().__init__(spec)
        self._items: list[Todo] = []
        self._next = 1
        self._vfs = VirtualFileSystem(owner_id="todo")
        self._vfs.root.description = "待办命名空间"
        self._doc = VfsNode(
            name=DOC_NAME,
            description="待办清单：read 看 / write 覆盖 / edit 改一行",
            provider=lambda _node: Text(render_document(self._items)),
            write_handler=self._write_document,
            edit_handler=self._edit_document,
            removable=False,
            should_be_included_in_search=False,
        )
        self._vfs.root.add_child(self._doc)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        raw = await self.state.get("items", [])
        if not isinstance(raw, list):
            raise ValueError(f"todo 状态里的 items 不是列表: {type(raw).__name__}")
        self._items = [Todo.from_dict(item) for item in raw]
        stored = await self.state.get("next_id", 0)
        highest = max((_id_index(todo.id) for todo in self._items), default=0)
        self._next = max(int(stored or 0), highest + 1, 1)

    # ------------------------------------------------------------------
    # 四件套：挂载
    # ------------------------------------------------------------------

    def mounts(self) -> dict[str, VfsMount]:
        return {MOUNT_PREFIX: VfsMount(prefix=MOUNT_PREFIX, vfs=self._vfs, readonly=False)}

    # ------------------------------------------------------------------
    # 宿主 / CLI 用
    # ------------------------------------------------------------------

    def todos(self, *, include_finished: bool = False) -> list[Todo]:
        """当前待办快照（排序稳定；默认不含已完成）。"""
        if include_finished:
            return sort_items(self._items)
        return open_items(self._items)

    def counts(self) -> dict[str, int]:
        return {state: sum(1 for todo in self._items if todo.state == state) for state in STATES}

    # ------------------------------------------------------------------
    # 宿主消息（2026-11-14）：外部主程序不经模型直接改待办
    # ------------------------------------------------------------------

    async def on_message(self, message: RealmMessage) -> str:
        """``agent.send_to_realm("todo", name, data)`` 的落点。

        认四种消息名（``<前缀>.<动作>``，前缀随意，只看最后一段）：

        - ``todo.add``：``{"text": ..., "status"?: ...}``
        - ``todo.update``：``{"id": ..., "text"?: ..., "status"?: ...}``
        - ``todo.remove``：``{"id": ...}``
        - ``todo.list``：``{"include_finished"?: bool}``

        返回与 VFS 写入一致的文本（错误也是 ``错误：…`` 字符串，不抛）；未知消息名抛
        ``RealmError``（拼错名字要立刻发现）。改动照常触发 ``todo.changed`` 事件帧。
        """
        verb = message.name.rsplit(".", 1)[-1].strip().lower()
        data = message.data
        if verb == "list":
            return render_list(self._items, include_finished=bool(data.get("include_finished", False)))
        if verb in ("add", "update", "remove"):
            text = str(data.get("text", "") or "")
            todo_id = str(data.get("id", "") or "")
            status = str(data.get("status", "") or "")
            if verb == "add":
                return await self._add(text, status)
            if verb == "update":
                return await self._update(todo_id, text, status)
            return await self._remove(todo_id)
        raise RealmError(
            f"todo realm 不认识消息 {message.name!r}"
            "（支持 todo.add / todo.update / todo.remove / todo.list）"
        )

    # ------------------------------------------------------------------
    # 四件套：prompt
    # ------------------------------------------------------------------

    def prompt_fragment(self) -> str:
        return (
            "待办（`todo://todo.md`，可读写；状态 pending / processing / blocked / finished）：\n"
            "- `read todo://todo.md` 看清单（规范格式：`# 待办` + 每行 `- [状态] tN 文本`）；"
            "改状态/正文用 `edit`（要替换的原文必须唯一，可先整行复制）；`write` 是整份覆盖。\n"
            "- 新条目可以不写 id（自动分配 `tN`），已有条目必须保留正确的 `tN`；"
            "写错/重复的 id 或格式不对会**整份拒绝**，清单保持原样。\n"
            "- 整份覆盖 = 没写进去的条目会被删除（写空清单就是清空）；删掉某行就是删那条待办。\n"
            "- 开始做某条时置 processing，卡在外部条件上置 blocked，做完置 finished —— "
            "别让状态停在 pending 骗自己。\n"
            "- 未完成的待办会**定期**出现在上下文的 `<context source=\"realm:todo\">` 里；"
            "那只是提醒，不是新任务，也不需要回复它。"
        )

    # ------------------------------------------------------------------
    # 第五拍：周期上下文
    # ------------------------------------------------------------------

    def context_items(self, turn: TurnInfo) -> ContextItem | None:
        """到期时被框架调用（``context_every=50``）。

        - 只有 ``pending`` / ``processing`` 存在才返回内容；全空 / 全完成 / 只剩 ``blocked``
          时返回 ``None`` ⇒ 框架**不消费周期**，下一回合继续问（一有事情立刻提醒）。
        - 纯内存读，不 await、不 IO：本方法在持有输出许可时执行。
        """
        if not any(todo.state in ACTIVE_STATES for todo in self._items):
            return None
        visible = open_items(self._items)
        return ContextItem(
            source="realm:todo",
            text=render_context(self._items),
            meta={"open": len(visible), "ids": [todo.id for todo in visible]},
        )

    # ------------------------------------------------------------------
    # VFS 读写处理
    # ------------------------------------------------------------------

    async def _write_document(self, _node: VfsNode, content: VfsContent) -> str:
        """``write todo://todo.md``：整份替换（先解析校验，再落盘）。"""
        text = content_to_text(content) if content is not None else None
        if text is None:
            raise ValueError("todo://todo.md 需要文本内容")
        return await self._apply_document(text)

    async def _edit_document(
        self, _node: VfsNode, old: str, kwargs: dict[str, Any]
    ) -> str:
        """``edit todo://todo.md``：在一行上做替换（增量改状态 / 删行）。"""
        new = str(kwargs.get("new", ""))
        current = render_document(self._items)
        if old not in current:
            raise ValueError("todo://todo.md 中找不到要替换的片段（先用 read 确认原文）")
        return await self._apply_document(current.replace(old, new, 1))

    async def _apply_document(self, text: str) -> str:
        """解析文档并提交；任何格式/引用错误都在**改状态之前**抛出。"""
        parsed = parse_document(text)
        by_id = {todo.id: todo for todo in self._items}
        seen: set[str] = set()
        for item in parsed:
            if item.id is None:
                continue
            if item.id not in by_id:
                raise ValueError(f"没有 id 为 {item.id!r} 的待办（新条目请省略 id）")
            if item.id in seen:
                raise ValueError(f"待办 id 重复: {item.id}")
            seen.add(item.id)

        stamp = utc_stamp()
        rebuilt: list[Todo] = []
        next_id = self._next
        for item in parsed:
            if item.id is not None:
                todo = by_id[item.id]
                if todo.text != item.text or todo.state != item.state:
                    todo.text = item.text
                    todo.state = item.state
                    todo.updated_at = stamp
                rebuilt.append(todo)
                continue
            rebuilt.append(
                Todo(
                    id=f"t{next_id}",
                    text=item.text,
                    state=item.state,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            next_id += 1
        self._items = sort_items(rebuilt)
        self._next = next_id
        await self._save()
        return counts_line(self._items)

    # ------------------------------------------------------------------
    # 内部（宿主消息复用）
    # ------------------------------------------------------------------

    async def _add(self, text: str, status: str) -> str:
        body = str(text or "").strip()
        if not body:
            return "错误：add 需要非空 text"
        try:
            state = parse_state(status) if status else "pending"
        except ValueError as exc:
            return f"错误：{exc}"
        stamp = utc_stamp()
        todo = Todo(id=f"t{self._next}", text=body, state=state, created_at=stamp, updated_at=stamp)
        self._items.append(todo)
        self._next += 1
        await self._save()
        return f"已添加 {render_item(todo)}"

    async def _update(self, todo_id: str, text: str, status: str) -> str:
        todo = self._find(todo_id)
        if todo is None:
            return self._missing(todo_id, "update")
        body = str(text or "").strip()
        if not body and not status:
            return "错误：update 至少要给 text 或 status"
        if body:
            todo.text = body
        if status:
            try:
                todo.state = parse_state(status)
            except ValueError as exc:
                return f"错误：{exc}"
        todo.updated_at = utc_stamp()
        await self._save()
        return f"已更新 {render_item(todo)}"

    async def _remove(self, todo_id: str) -> str:
        todo = self._find(todo_id)
        if todo is None:
            return self._missing(todo_id, "remove")
        self._items.remove(todo)
        await self._save()
        return f"已删除 {todo.id}：{todo.text}"

    def _find(self, todo_id: str) -> Todo | None:
        needle = str(todo_id or "").strip().lower()
        for todo in self._items:
            if todo.id.lower() == needle:
                return todo
        return None

    @staticmethod
    def _missing(todo_id: str, verb: str) -> str:
        target = str(todo_id or "").strip()
        return f"错误：没有 id 为 {target!r} 的待办，{verb} 没做" if target else f"错误：{verb} 需要 id"

    async def _save(self) -> None:
        await self.save(items=[todo.to_dict() for todo in self._items], next_id=self._next)
        self._emit_changed()

    def _emit_changed(self) -> None:
        """改完就广播（2026-11-14）：宿主 UI 不用等 50 回合的周期上下文。

        没装进 Agent（``ctx.host is None``）时 ``ctx.emit`` 是空操作，所以这里不判空；
        事件内容只放可序列化的摘要，全文仍在 ``todos()`` / 状态文件里。
        """
        if self.ctx is None:
            return
        self.ctx.emit(
            "todo.changed",
            {
                "counts": self.counts(),
                "ids": [todo.id for todo in self._items],
            },
        )

    def summary_line(self) -> str:
        """给宿主 ``/status`` 的一行摘要。"""
        return counts_line(self._items)


def _id_index(todo_id: str) -> int:
    digits = "".join(ch for ch in str(todo_id) if ch.isdigit())
    return int(digits) if digits else 0


__all__ = ["DOC_NAME", "MOUNT_PREFIX", "TodoRealm"]
