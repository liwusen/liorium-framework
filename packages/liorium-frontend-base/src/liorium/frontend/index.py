"""前端注册到 Gateway 主索引的链接。

前端在 ``on_start`` 里登记页面地址，停止时由 ``FrontendBase`` / 池统一移除。
主索引渲染器只读这份进程内登记表；这里不依赖 FastAPI，也不持有 Agent。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = [
    "IndexLink",
    "list_index_links",
    "register_index_link",
    "reset_index_links",
    "unregister_index_links",
]

_MAX_TITLE = 120
_MAX_DESCRIPTION = 500
_MAX_LINKS_PER_FRONTEND = 64

_LOCK = threading.RLock()
_LINKS: dict[tuple[str, str], list["IndexLink"]] = {}


@dataclass(frozen=True, slots=True)
class IndexLink:
    """一条可展示的页面链接；``conversation`` 是索引分组键。"""

    conversation: str
    frontend_id: str
    title: str
    url: str
    description: str = ""
    order: int = 0


def _text(value: object, field: str, *, limit: int, required: bool) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"index link 的 {field} 不能为空")
    if len(text) > limit:
        raise ValueError(f"index link 的 {field} 过长（最多 {limit} 字符）")
    return text


def _url(value: object) -> str:
    url = _text(value, "url", limit=4096, required=True)
    if any(ord(char) < 0x20 for char in url):
        raise ValueError("index link 的 url 不能包含控制字符")
    parsed = urlsplit(url)
    if parsed.scheme:
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("index link 的 url 只支持 http(s) 绝对地址或 / 开头的站内路径")
        return url
    if parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
        raise ValueError("index link 的 url 只支持 http(s) 绝对地址或 / 开头的站内路径")
    return url


def register_index_link(
    *,
    conversation: str,
    frontend_id: str,
    title: str,
    url: str,
    description: str = "",
    order: int = 0,
) -> IndexLink:
    """登记一条链接；同一前端重复登记相同标题和地址时原位更新。"""
    key = (str(conversation).strip(), str(frontend_id).strip())
    if not key[0] or not key[1]:
        raise ValueError("index link 的 conversation / frontend_id 不能为空")
    link = IndexLink(
        conversation=key[0],
        frontend_id=key[1],
        title=_text(title, "title", limit=_MAX_TITLE, required=True),
        url=_url(url),
        description=_text(description, "description", limit=_MAX_DESCRIPTION, required=False),
        order=int(order),
    )
    with _LOCK:
        links = _LINKS.setdefault(key, [])
        for index, current in enumerate(links):
            if current.title == link.title and current.url == link.url:
                links[index] = link
                return link
        if len(links) >= _MAX_LINKS_PER_FRONTEND:
            raise ValueError(
                f"index link 数量超过上限（每个前端最多 {_MAX_LINKS_PER_FRONTEND} 条）"
            )
        links.append(link)
    return link


def unregister_index_links(conversation: str, frontend_id: str) -> None:
    """移除某个前端登记的全部链接；停止、启动失败时调用。"""
    with _LOCK:
        _LINKS.pop((str(conversation).strip(), str(frontend_id).strip()), None)


def list_index_links() -> list[IndexLink]:
    """返回当前全部链接的只读快照，按 conversation / order / title 排序。"""
    with _LOCK:
        links = [item for group in _LINKS.values() for item in group]
    return sorted(
        links,
        key=lambda item: (item.conversation, item.order, item.title, item.url),
    )


def reset_index_links() -> None:
    """清空登记表；仅供测试和宿主停机清理。"""
    with _LOCK:
        _LINKS.clear()
