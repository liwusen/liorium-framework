"""``VirtualFileSystem`` —— 树状读模型。

计划依据：

- §D1 VFS 是读模型 / 操作界面，不是状态存储
- §D2 所有权单位是**血缘根**：独立顶层 Agent 各自一棵；Subagent 共享父的实例
- §D4 需要 ``mount_vfs(prefix, other, readonly)`` + **环检测**（记 owner 链）
- §3.6 规则 6 挂载前缀是保留目录，与已有文件/目录冲突时报错，不静默覆盖

线程/协程安全：所有遍历/写入走 ``AsyncRWLock``（写者优先）。
"""

from __future__ import annotations

import fnmatch
import inspect
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from liorium.core.errors import (
    MountConflictError,
    MountCycleError,
    NodeNotFoundError,
    VfsError,
    VfsReadOnlyError,
)
from liorium.core.types import VfsContent, content_to_text
from liorium.core.uri import normalize_vfs_path

from .locks import AsyncRWLock
from .node import VfsMount, VfsNode, maybe_await, resolve_content


def _close_coroutine(value: Any) -> None:
    """同步路径拒绝 async handler 时把协程关掉（否则会有"从未 await"的警告）。"""
    close = getattr(value, "close", None)
    if callable(close):
        close()


@dataclass(frozen=True)
class ResolvedNode:
    """一次路径解析的结果。"""

    node: VfsNode
    path: str
    readonly: bool
    owner: "VirtualFileSystem"


_DELEGATED = object()
"""``_delegate_to_mount`` 的哨兵：没有跨挂载，调用方继续走本源逻辑。"""


class VirtualFileSystem:
    """一棵可挂载的虚拟文件系统。

    ``owner_id`` 是该血缘根的标识（日志/环检测/诊断用），不参与权限判断。
    """

    def __init__(self, *, root_name: str = "", owner_id: str = "") -> None:
        self.root = VfsNode(name=root_name, is_directory=True)
        self.owner_id = owner_id
        self._lock = AsyncRWLock()
        self._mounts: dict[str, VfsNode] = {}
        # 挂载反向索引：谁挂了我（用于环检测）。保存实例的弱引用语义不重要：
        # 挂载关系由 unmount 显式解除。
        self._parents: list["VirtualFileSystem"] = []

    # ------------------------------------------------------------------
    # 锁
    # ------------------------------------------------------------------

    @property
    def lock(self) -> AsyncRWLock:
        return self._lock

    # ------------------------------------------------------------------
    # 路径解析
    # ------------------------------------------------------------------

    @staticmethod
    def _parts(path: str) -> list[str]:
        norm = normalize_vfs_path(path)
        return [p for p in norm.split("/") if p]

    def _child(self, node: VfsNode, name: str) -> VfsNode | None:
        """取子节点：先查 ``children``，再问 ``child_provider``（懒加载投影）。

        不缓存 provider 的结果：投影的真相源可能在 VFS 之外被改（另一个进程写了库），
        缓存会让 ``read memories://`` 看到过期目录。每次问一次真相源，DB 有索引。
        """
        child = node.children.get(name)
        if child is not None:
            return child
        provider = node.child_provider
        if provider is None:
            return None
        found = provider(node, name)
        if inspect.isawaitable(found):
            _close_coroutine(found)
            raise VfsError("child_provider 必须是同步函数（懒加载投影不支持 async）")
        return found

    def _children_of(self, node: VfsNode, *, for_search: bool = False) -> list[VfsNode]:
        """列出一层子节点：``children`` + ``children_provider`` 合并（同名以 ``children`` 为准）。

        ``for_search=True`` 且节点声明了 ``search_children_provider`` 时，改用完整列表，
        这样内容检索不会被分页上限（如 memory ``list_limit``）截断；普通 ``list()``
        仍走 ``children_provider``。
        """
        provider = node.children_provider
        if for_search and node.search_children_provider is not None:
            provider = node.search_children_provider
        if provider is None:
            return [node.children[k] for k in sorted(node.children)]
        extra = provider(node)
        if inspect.isawaitable(extra):
            _close_coroutine(extra)
            raise VfsError("children_provider 必须是同步函数（懒加载投影不支持 async）")
        merged: dict[str, VfsNode] = dict(node.children)
        for item in extra or ():  # type: ignore[union-attr]
            merged.setdefault(item.name, item)
        return [merged[k] for k in sorted(merged)]

    def _resolve(self, path: str) -> ResolvedNode | None:
        """解析路径（穿透挂载点），不取锁。"""
        parts = self._parts(path)
        node = self.root
        owner: VirtualFileSystem = self
        readonly = False
        seen: set[int] = set()
        trail: list[str] = []
        for part in parts:
            guard = 0
            while node.mount is not None:
                if id(node) in seen:
                    raise MountCycleError(f"挂载环：{path!r}")
                seen.add(id(node))
                if node.readonly:
                    readonly = True
                owner = node.mount
                node = node.mount.root
                guard += 1
                if guard > 64:
                    raise MountCycleError(f"挂载链过深：{path!r}")
            nxt = self._child(node, part)
            if nxt is None:
                return None
            node = nxt
            trail.append(part)
        # 路径正好停在挂载点上：它自己仍可读（目录）
        return ResolvedNode(
            node=node,
            path="/" + "/".join(trail),
            readonly=readonly or node.readonly,
            owner=owner,
        )

    def resolve(self, path: str) -> ResolvedNode:
        """解析路径，缺失即抛 ``NodeNotFoundError``。"""
        found = self._resolve(path)
        if found is None:
            raise NodeNotFoundError(f"VFS 节点不存在: {path}")
        return found

    def exists(self, path: str) -> bool:
        return self._resolve(path) is not None

    # ------------------------------------------------------------------
    # 挂载
    # ------------------------------------------------------------------

    def mount_vfs(self, prefix: str, other: "VirtualFileSystem", *, readonly: bool = True) -> VfsNode:
        """把另一个 VFS 挂到 ``prefix``。

        实现即计划 §D4 的 ``mount_vfs(prefix, other_vfs, readonly)``：
        记 owner 链并做环检测（A 挂 B、B 挂 A 会无限递归）。
        """
        prefix = normalize_vfs_path(prefix)
        if prefix == "/":
            raise MountConflictError("不能把其它 VFS 挂到根 /（根属于本源生 Agent）")
        if other is self:
            raise MountCycleError(f"不能把 VFS 挂到自己: {prefix}")
        # 环检测：加边 self -> other 成环 ⇔ 已存在 other ->* self 的路径，
        # 即 self 的挂载祖先链里已经有 other（A 挂 B 后 B 再挂 A）。
        if self._is_reachable_from(self, other):
            raise MountCycleError(
                f"挂载成环：{prefix} 处的 VFS 已经是当前 VFS 的祖先"
            )

        parts = self._parts(prefix)
        name = parts[-1]
        parent = self._ensure_dir("/".join(parts[:-1]))
        existing = parent.children.get(name)
        if existing is not None:
            if existing.mount is not None:
                raise MountConflictError(f"挂载点已存在: {prefix}")
            raise MountConflictError(
                f"挂载前缀与已有{'目录' if existing.is_directory else '文件'}冲突: {prefix}"
            )

        node = VfsNode(
            name=name,
            is_directory=True,
            mount=other,
            readonly=readonly,
            removable=False,
            should_be_included_in_search=other.root.should_be_included_in_search,
            description=f"mounted:{other.owner_id or 'vfs'}",
        )
        parent.add_child(node)
        self._mounts[prefix] = node
        other._parents.append(self)
        return node

    def mount_node(
        self,
        prefix: str,
        node: VfsNode,
        *,
        readonly: bool = True,
        description: str = "",
    ) -> VfsNode:
        """把单个节点（可含子树）挂到 ``prefix``。"""
        prefix = normalize_vfs_path(prefix)
        if prefix == "/":
            raise MountConflictError("不能覆盖根 /")
        parts = self._parts(prefix)
        name = parts[-1]
        parent = self._ensure_dir("/".join(parts[:-1]))
        if name in parent.children:
            raise MountConflictError(f"挂载前缀与已有节点冲突: {prefix}")
        node.name = name
        node.readonly = readonly or node.readonly
        node.removable = False
        if description:
            node.description = description
        parent.add_child(node)
        self._mounts[prefix] = node
        return node

    def mount(self, mount: VfsMount) -> VfsNode:
        """按 ``VfsMount`` 描述挂载（realm 装配走这里）。"""
        if mount.vfs is not None:
            return self.mount_vfs(mount.prefix, mount.vfs, readonly=mount.readonly)
        assert mount.node is not None
        return self.mount_node(
            mount.prefix, mount.node, readonly=mount.readonly, description=mount.description
        )

    def unmount(self, prefix: str) -> bool:
        prefix = normalize_vfs_path(prefix)
        parts = self._parts(prefix)
        parent = self._resolve("/".join(parts[:-1])) if len(parts) > 1 else None
        container = parent.node if parent else self.root
        node = container.children.get(parts[-1])
        if node is None or node.mount is None and prefix not in self._mounts:
            return False
        if node.mount is not None and self in node.mount._parents:
            node.mount._parents.remove(self)
        container.children.pop(parts[-1], None)
        self._mounts.pop(prefix, None)
        return True

    @property
    def mounts(self) -> dict[str, VfsNode]:
        """``prefix -> 挂载点节点`` 的快照。"""
        return dict(self._mounts)

    def mount_parents(self) -> list["VirtualFileSystem"]:
        """挂载到我的 VFS 列表（环检测用）。"""
        return list(self._parents)

    @staticmethod
    def _is_reachable_from(start: "VirtualFileSystem", target: "VirtualFileSystem") -> bool:
        """``target`` 是否在 ``start`` 的挂载祖先链上（含 start 自身）。"""
        seen: set[int] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur is target:
                return True
            if id(cur) in seen:
                continue
            seen.add(id(cur))
            stack.extend(cur._parents)
        return False

    def _ensure_dir(self, path: str) -> VfsNode:
        node = self.root
        for part in self._parts(path):
            nxt = node.children.get(part)
            if nxt is None:
                nxt = VfsNode(name=part, is_directory=True, removable=True)
                node.add_child(nxt)
            elif not nxt.is_directory:
                raise MountConflictError(f"路径中间是文件，不能当目录用: {path}")
            node = nxt
        return node

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    async def read(self, path: str) -> VfsContent | None:
        """读节点内容；目录返回 None（目录用 ``list``），缺失抛 ``NodeNotFoundError``。

        锁只保护**解析**：``provider`` 是用户代码，可能在 await 期间回调本 VFS
        （Agile / 能力包的动态节点），持锁 await 会自锁。
        """
        async with self._lock.read_lock():
            found = self.resolve(path)
            if found.node.is_directory:
                return None
            node = found.node
        return await resolve_content(node)

    async def read_text(self, path: str) -> str:
        """读文本内容；非文本节点抛 ``VfsError``。"""
        content = await self.read(path)
        text = content_to_text(content) if content is not None else None
        if text is None:
            raise VfsError(f"{path} 不是文本节点")
        return text

    async def stat(self, path: str) -> VfsNode | None:
        async with self._lock.read_lock():
            found = self._resolve(path)
            return found.node if found else None

    async def list(self, path: str = "/") -> list[VfsNode]:
        """列目录（穿透挂载点），按名字排序。懒加载目录按需展开（不缓存）。"""
        async with self._lock.read_lock():
            found = self.resolve(path)
            node = found.node
            if node.mount is not None:
                node = node.mount.root
            if not node.is_directory:
                raise VfsError(f"{path} 不是目录")
            return self._children_of(node)

    async def walk(
        self,
        root: str = "/",
        *,
        prune_hidden: bool = False,
        for_search: bool = False,
    ) -> list[tuple[str, VfsNode]]:
        """深度优先遍历（含挂载子树）。

        - ``prune_hidden=True``：从祖先遍历时跳过 ``should_be_included_in_search=False``
          的节点（目录剪掉整棵子树）；显式给出的 ``root`` 本身始终进入。
        - ``for_search=True``：懒加载目录优先使用 ``search_children_provider`` 取完整子节点。
        """
        async with self._lock.read_lock():
            out: list[tuple[str, VfsNode]] = []
            visited: set[int] = set()
            self._walk_into(
                self._parts_root(root),
                out,
                visited,
                prune_hidden=prune_hidden,
                for_search=for_search,
            )
            return out

    def _parts_root(self, root: str) -> ResolvedNode:
        found = self._resolve(root)
        if found is None:
            raise NodeNotFoundError(f"VFS 节点不存在: {root}")
        return found

    def _walk_into(
        self,
        start: ResolvedNode,
        out: list[tuple[str, VfsNode]],
        visited: set[int],
        *,
        prune_hidden: bool = False,
        for_search: bool = False,
    ) -> None:
        base_path = start.path.rstrip("/")
        stack: list[tuple[str, VfsNode, bool]] = [(base_path, start.node, True)]
        while stack:
            path, node, is_root = stack.pop()
            if prune_hidden and not is_root and not node.should_be_included_in_search:
                # 目录剪掉整棵子树；显式搜索根（is_root）不剪。
                continue
            if id(node) in visited:
                raise MountCycleError(f"遍历时发现挂载环: {path}")
            visited.add(id(node))
            if node.mount is not None:
                mounted = node.mount.root
                # 挂载点自身先入结果，再遍历被挂载树（其子节点路径前缀不变）
                out.append((path, node))
                visited.discard(id(node))
                visited.add(id(mounted))
                stack.extend(
                    reversed(
                        [
                            (f"{path}/{item.name}", item, False)
                            for item in self._children_of(mounted, for_search=for_search)
                        ]
                    )
                )
                continue
            out.append((path, node))
            if node.is_directory:
                for item in reversed(self._children_of(node, for_search=for_search)):
                    stack.append((f"{path}/{item.name}", item, False))

    async def find(
        self, pattern: str, root: str = "/", *, include_projected: bool = False
    ) -> list[str]:
        """按 glob 找路径。

        ``pattern`` 不含 ``/`` 时匹配 basename；含 ``/`` 时匹配相对 ``root`` 的路径。
        默认遵守 ``should_be_included_in_search``（目录剪枝、显式根本身仍进入）；
        ``include_projected=True`` 时包含所有节点。遍历使用完整子节点列表。
        """
        matches: list[str] = []
        base = normalize_vfs_path(root).rstrip("/")
        for path, node in await self.walk(
            root, prune_hidden=not include_projected, for_search=True
        ):
            if node.is_directory:
                continue
            target = node.name if "/" not in pattern else path[len(base):].lstrip("/")
            if fnmatch.fnmatch(target, pattern):
                matches.append(path)
        return sorted(matches)

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    async def write(self, path: str, content: VfsContent) -> None:
        """写文件内容；缺失则创建（中间目录自动补齐，跨挂载时委托给被挂载的 VFS）。

        返回节点 handler（``write_handler`` / ``create_handler``）给出的 ACK 文本
        （没有 handler 或 handler 不返回字符串时返回 ``None``）。
        """
        async with self._lock.write_lock():
            result = await self._delegate_to_mount(path, "write", (content,))
            if result is not _DELEGATED:
                return result if isinstance(result, str) and result else None
            return self._write_locked(path, content)

    async def _delegate_to_mount(self, path: str, op: str, args: tuple[Any, ...]) -> Any:
        """如果路径跨入挂载点，把剩余路径委托给被挂载的 VFS（不改本树）。

        返回 ``_DELEGATED`` 的子类语义：跨挂载时返回被委托方法的返回值，
        否则返回模块级哨兵 ``_DELEGATED``，调用方继续走本源逻辑。
        """
        parts = self._parts(path)
        node = self.root
        for index, part in enumerate(parts):
            if node.mount is not None:
                if node.readonly:
                    raise VfsReadOnlyError(f"{path} 位于只读挂载 {node.name!r} 下")
                rest = "/".join(parts[index:])
                return await getattr(node.mount, op)(rest, *args)
            child = node.children.get(part)
            if child is None:
                return _DELEGATED
            node = child
        if node.mount is not None:
            # 路径正好停在挂载点上：目录操作交给被挂载的 VFS
            if node.readonly:
                raise VfsReadOnlyError(f"{path} 位于只读挂载 {node.name!r} 下")
            return await getattr(node.mount, op)("/", *args)
        return _DELEGATED

    def _write_locked(self, path: str, content: VfsContent) -> str | None:
        found = self._resolve(path)
        if found is not None:
            if found.node.is_directory:
                raise VfsError(f"{path} 是目录，不能写文件")
            if found.readonly or not found.node.writable:
                raise VfsReadOnlyError(f"{path} 是只读节点")
            if found.node.has_write_handler:
                result = found.node.write_handler(found.node, content)
                if inspect.isawaitable(result):
                    _close_coroutine(result)
                    raise VfsError("write_handler 是异步的，请使用 write_async")
                return result if isinstance(result, str) and result else None
            if found.node.has_edit_handler or found.node.provider is not None:
                raise VfsError(f"{path} 是投影节点，不能直接覆盖（请通过 realm 的能力/工具修改真相源）")
            found.node.content = content
            found.node.removable = True
            return None

        parts = self._parts(path)
        if not parts:
            raise VfsError("不能写根")
        # 投影目录（v1.1）：本树里还不存在的路径交给最深已存在目录的 create_handler，
        # 而不是在 VFS 里凭空建一个临时节点（那节点不会进真相源，重启即丢）。
        container, rest = self._deepest_existing(path)
        if container is not None and container.create_handler is not None:
            if container.readonly or not container.writable:
                raise VfsReadOnlyError(f"{path} 位于只读节点 {container.name!r} 下")
            result = container.create_handler(container, rest, content)
            if inspect.isawaitable(result):
                _close_coroutine(result)
                raise VfsError("create_handler 是异步的，请使用 write_async")
            return result if isinstance(result, str) and result else None

        parent = self._ensure_dir("/".join(parts[:-1]))
        node = VfsNode(
            name=parts[-1], is_directory=False, content=content, removable=True
        )
        parent.add_child(node)
        return None

    def _deepest_existing(self, path: str) -> tuple[VfsNode | None, str]:
        """返回 ``(最深已存在的祖先节点, 剩余相对路径)``；根本身也算已存在。

        懒加载目录也参与"已存在"判定：写 ``memories://a/b/c.md`` 时，若 ``a``、``a/b``
        由 provider 提供，落到最深的那个目录节点上（它带 ``create_handler``）。
        """
        parts = self._parts(path)
        node = self.root
        index = 0
        for i, part in enumerate(parts):
            child = self._child(node, part)
            if child is None:
                break
            node = child
            index = i + 1
        return node, "/".join(parts[index:])

    async def write_async(self, path: str, content: VfsContent) -> str | None:
        """写文件内容，但允许节点上的 async handler；返回 handler 的 ACK。

        handler 是用户代码（能力包常常在写盘前后再调 VFS），所以锁只保护解析与
        校验，``await handler`` 在锁外执行（否则 handler 里的 VFS 调用会自锁）。
        """
        handler: Callable[..., Any] | None = None
        handler_node: VfsNode | None = None
        container: VfsNode | None = None
        rest = ""
        async with self._lock.write_lock():
            result = await self._delegate_to_mount(path, "write_async", (content,))
            if result is not _DELEGATED:
                return result if isinstance(result, str) and result else None
            found = self._resolve(path)
            if found is not None and found.node.has_write_handler and not found.node.is_directory:
                if found.readonly or not found.node.writable:
                    raise VfsReadOnlyError(f"{path} 是只读节点")
                handler, handler_node = found.node.write_handler, found.node
            elif found is None:
                deepest, tail = self._deepest_existing(path)
                if deepest is not None and deepest.create_handler is not None:
                    if deepest.readonly or not deepest.writable:
                        raise VfsReadOnlyError(f"{path} 位于只读节点 {deepest.name!r} 下")
                    handler, container, rest = deepest.create_handler, deepest, tail
            if handler is None and handler_node is None and container is None:
                return self._write_locked(path, content)
        assert handler is not None
        if handler_node is not None:
            ack = await maybe_await(handler(handler_node, content))  # type: ignore[misc]
        else:
            ack = await maybe_await(handler(container, rest, content))  # type: ignore[misc]
        return ack if isinstance(ack, str) and ack else None

    async def edit(self, path: str, old: str, new: str, **kwargs: Any) -> None:
        """按字符串替换编辑；投影节点走 ``edit_handler``（handler 在锁外 await）。"""
        async with self._lock.write_lock():
            found = self.resolve(path)
            if found.node.is_directory:
                raise VfsError(f"{path} 是目录")
            if found.readonly or not found.node.writable:
                raise VfsReadOnlyError(f"{path} 是只读节点")
            if found.node.has_edit_handler:
                handler, node = found.node.edit_handler, found.node
            else:
                handler, node = None, found.node
                content = await resolve_content(node)
                if content is None:
                    raise VfsError(f"{path} 没有内容")
                text = content_to_text(content)
                if text is None:
                    raise VfsError(f"{path} 不是文本节点")
                if old not in text:
                    raise VfsError(f"{path} 中找不到要替换的片段")
                node.content = type(content)(text.replace(old, new, 1))  # type: ignore[call-arg]
        if handler is not None:
            await maybe_await(handler(node, old, {"new": new, **kwargs}))  # type: ignore[misc]

    async def mkdir(self, path: str) -> VfsNode:
        async with self._lock.write_lock():
            result = await self._delegate_to_mount(path, "mkdir", ())
            if result is not _DELEGATED:
                return result
            return self._ensure_dir(path)

    async def remove(self, path: str, recursive: bool = False) -> tuple[bool, str]:
        """删除节点；返回 ``(ok, message)``。

        ``remove_handler`` 是副作用权威：它返回成功后才从树里移除 concrete 节点；
        lazy 投影不 pop，由 handler 让真相源消失。根、挂载根、只读节点、``removable=False``
        一律拒绝。
        """
        async with self._lock.write_lock():
            parts = self._parts(path)
            if not parts:
                raise VfsError("不能删除根")
            normalized = normalize_vfs_path(path)
            found = self._resolve(path)
            if normalized in self._mounts or (
                found is not None and found.node.mount is not None
            ):
                raise VfsReadOnlyError(f"{path} 是挂载根，不能删除")
            result = await self._delegate_to_mount(path, "remove", (recursive,))
            if result is not _DELEGATED:
                if (
                    not isinstance(result, tuple)
                    or len(result) != 2
                    or not isinstance(result[0], bool)
                    or not isinstance(result[1], str)
                ):
                    raise VfsError("remove_handler 返回值非法（需要 (bool, str)）")
                return result
            if found is None:
                return False, "不存在"
            node = found.node
            if found.readonly or node.readonly:
                raise VfsReadOnlyError(f"{path} 是只读节点")
            if node.mount is not None:
                raise VfsReadOnlyError(f"{path} 是挂载根，不能删除")
            if not node.removable:
                return False, f"{path} 不可删除"
            if node.has_remove_handler:
                raw = node.remove_handler(node, recursive)  # type: ignore[misc]
                outcome = await maybe_await(raw)
                if (
                    not isinstance(outcome, tuple)
                    or len(outcome) != 2
                    or not isinstance(outcome[0], bool)
                    or not isinstance(outcome[1], str)
                ):
                    raise VfsError("remove_handler 返回值非法（需要 (bool, str)）")
                ok, message = outcome
                if not ok:
                    return False, message
                parent = self._resolve("/".join(parts[:-1]))
                container = parent.node if parent else self.root
                if container.children.get(parts[-1]) is node:
                    container.children.pop(parts[-1], None)
                return True, message
            if node.is_directory:
                children = self._children_of(node)
                if children and not recursive:
                    return False, f"{path} 不是空目录；需要 recursive=True"
                if recursive:
                    self._assert_removable_tree(node, path)
            parent = self._resolve("/".join(parts[:-1]))
            container = parent.node if parent else self.root
            if container.children.get(parts[-1]) is not node:
                return False, f"{path} 是投影节点；需要 remove_handler"
            container.children.pop(parts[-1], None)
            return True, ""

    def _assert_removable_tree(self, node: VfsNode, path: str) -> None:
        """递归删除前检查整棵子树；任何节点不可删就整体拒绝。"""
        if node.mount is not None or node.readonly or not node.removable:
            raise VfsError(f"{path} 的子树包含不可删除节点: {node.name}")
        for child in self._children_of(node):
            self._assert_removable_tree(child, f"{path.rstrip('/')}/{child.name}")

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------

    def dump_tree(self, path: str = "/", max_depth: int = 3) -> str:
        """把树渲染成缩进文本（日志/调试）。"""
        found = self._resolve(path)
        if found is None:
            raise NodeNotFoundError(f"VFS 节点不存在: {path}")

        lines: list[str] = []

        def _render(node: VfsNode, prefix: str, depth: int) -> None:
            lines.append(prefix + node.name + ("/" if node.is_directory else ""))
            if depth >= max_depth or not node.is_directory:
                return
            target = node.mount.root if node.mount is not None else node
            for child in self._children_of(target):
                _render(child, prefix + "  ", depth + 1)

        _render(found.node, "", 0)
        return "\n".join(lines)

    def __iter__(self) -> Iterator[str]:
        return iter(self._mounts)


__all__ = ["ResolvedNode", "VirtualFileSystem"]
