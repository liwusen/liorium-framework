"""``/uploads`` 投影：把 ``<inbox_dir>/uploads`` 的图片按需读成 VFS 节点。

图片不再写进内存 VFS：``ConversationHandle.deliver`` 直接落盘到
``<inbox_dir>/uploads/<message_id>/<name>``，Agent 启动时把该目录挂到 VFS 的
``/uploads``。这样：

- 当前进程内 ``agent://uploads/...`` 可读；
- 进程重启后同一路径仍可读（磁盘是真相源）；
- VFS 只持有节点/闭包，不预加载媒体字节；
- 图片 / 视频 / 音频按共享后缀表投影，其它附件不在本投影里出现。

``child_provider`` / ``children_provider`` 每次访问都重新列目录，不缓存结果；
图片内容也只在 ``provider`` 被调用时读盘。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from liorium.core.media import extension_mime, media_kind_for_mime
from liorium.core.types import Audio, Image, Video
from liorium.vfs.fs import VirtualFileSystem
from liorium.vfs.node import VfsNode

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from collections.abc import Iterable

__all__ = ["build_uploads_vfs"]

_MEDIA_TYPES = {"image": Image, "video": Video, "audio": Audio}
"""上传目录按共享后缀表投影成对应媒体节点。"""


def build_uploads_vfs(root: Path, *, owner_id: str = "uploads") -> VirtualFileSystem:
    """构造 ``<inbox_dir>/uploads`` 的只读 VFS 投影；目录不存在时为空树。"""
    root = Path(root)
    fs = VirtualFileSystem(owner_id=owner_id)
    fs.root.is_directory = True
    fs.root.should_be_included_in_search = False
    fs.root.description = "入站媒体（只读，磁盘持久化）"
    fs.root.child_provider = lambda _node, name: _message_node(root, name)
    fs.root.children_provider = lambda _node: _message_children(root)
    return fs


def _safe_component(name: str) -> bool:
    """只接受单层目录/文件名；拒绝 ``.`` / ``..`` 与路径分隔符。"""
    return bool(name) and name not in (".", "..") and not any(
        char in name for char in ("/", "\\", "\x00")
    )


def _message_node(root: Path, name: str) -> VfsNode | None:
    if not _safe_component(name):
        return None
    directory = root / name
    try:
        if directory.is_symlink() or not directory.is_dir():
            return None
    except OSError:
        return None

    def _child(_node: VfsNode, filename: str) -> VfsNode | None:
        return _file_node(root, name, filename)

    def _children(_node: VfsNode) -> Iterable[VfsNode]:
        return _message_file_children(root, name)

    return VfsNode(
        name=name,
        is_directory=True,
        readonly=True,
        should_be_included_in_search=False,
        child_provider=_child,
        children_provider=_children,
        description="上传媒体",
    )


def _message_children(root: Path) -> list[VfsNode]:
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    nodes: list[VfsNode] = []
    for entry in entries:
        node = _message_node(root, entry.name)
        if node is not None:
            nodes.append(node)
    return nodes


def _message_file_children(root: Path, message_id: str) -> list[VfsNode]:
    directory = root / message_id
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    nodes: list[VfsNode] = []
    for entry in entries:
        node = _file_node(root, message_id, entry.name)
        if node is not None:
            nodes.append(node)
    return nodes


def _file_node(root: Path, message_id: str, filename: str) -> VfsNode | None:
    if not _safe_component(filename):
        return None
    path = root / message_id / filename
    mime = extension_mime(path)
    kind = media_kind_for_mime(mime)
    media_type = _MEDIA_TYPES.get(kind or "")
    if mime is None or media_type is None:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
    except OSError:
        return None

    def _provider(
        _node: VfsNode,
        file: Path = path,
        content_type: str = mime,
        cls: type = media_type,
    ) -> Image | Video | Audio | None:
        try:
            data = file.read_bytes()
        except OSError:
            return None
        return cls(data=data, mime=content_type)

    return VfsNode(
        name=filename,
        provider=_provider,
        readonly=True,
        writable=False,
        should_be_included_in_search=False,
        description="上传媒体",
    )
