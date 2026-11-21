"""``jobs://`` 投影：overview / output / stderr / stdin / process。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from liorium.core.types import Text, content_to_text
from liorium.vfs import VfsNode

from .manager import overview_text, snapshot_text
from .models import JobRecord

if TYPE_CHECKING:  # pragma: no cover
    from .manager import JobManager


def mount_node(manager: JobManager) -> VfsNode:
    root = VfsNode(name="jobs", is_directory=True, removable=False)
    root.child_provider = lambda _node, name: _child(manager, name)
    root.children_provider = lambda _node: [_job_node(manager, item) for item in manager.records()]
    return root


def _child(manager: JobManager, name: str) -> VfsNode | None:
    record = manager.get(name)
    return None if record is None else _job_node(manager, record)


def _job_node(manager: JobManager, record: JobRecord) -> VfsNode:
    node = VfsNode(
        name=record.id,
        is_directory=True,
        removable=True,
        description=f"后台任务 {record.id}",
    )
    node.remove_handler = lambda _node, _recursive: manager.remove_record(record.id)
    node.add_child(
        VfsNode(
            name="overview.md",
            provider=lambda _node, item=record: Text(overview_text(item)),
            writable=False,
            removable=False,
        )
    )
    node.add_child(
        VfsNode(
            name="output.md",
            provider=lambda _node, item=record: Text(item.tail_text("stdout")),
            writable=False,
            removable=False,
        )
    )
    node.add_child(
        VfsNode(
            name="stderr.md",
            provider=lambda _node, item=record: Text(item.tail_text("stderr")),
            writable=False,
            removable=False,
        )
    )
    node.add_child(
        VfsNode(
            name="stdin",
            provider=lambda _node, item=record: Text(
                "closed" if item.stdin_closed else "open"
            ),
            write_handler=lambda _node, content, item=record: _write_stdin(
                manager, item, content
            ),
            remove_handler=lambda _node, _recursive, item=record: manager.close_stdin(
                item.id
            ),
            removable=True,
            description="写入原样送入子进程标准输入；remove = 关闭 stdin",
        )
    )
    node.add_child(
        VfsNode(
            name="process",
            provider=lambda _node, item=record: Text(
                snapshot_text(item, include_tail=False)
            ),
            writable=False,
            remove_handler=lambda _node, _recursive, item=record: manager.cancel(
                item.id
            ),
            removable=True,
            description="remove = 终止进程树",
        )
    )
    return node


async def _write_stdin(manager: JobManager, record: JobRecord, content: object) -> str:
    text = content_to_text(content)  # type: ignore[arg-type]
    if text is None:
        raise ValueError("jobs://stdin 只接受文本")
    ok, message = await manager.write_stdin(record.id, text.encode("utf-8"))
    if not ok:
        raise ValueError(message)
    return message


__all__ = ["mount_node"]
