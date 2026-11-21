"""``remove`` 核心工具：真实文件系统 + VFS 删除协议。"""

from __future__ import annotations

from langchain_core.tools import tool

from liorium.core.errors import VfsError, VfsReadOnlyError

from .runtime import ToolRuntime


def make_remove_tool(runtime: ToolRuntime):
    """构造绑定 ``runtime`` 的 ``remove`` 工具。"""

    @tool
    async def remove(path: str, recursive: bool = False, force: bool = False) -> str:
        """删除真实文件/目录或 VFS 节点。

        - 裸路径 / `file://`：真实文件系统；默认只允许工作区内，越界必须 `force=True`。
        - `<scheme>://`：VFS；有删除语义的投影节点由 remove_handler 处理。
        - 非空目录必须 `recursive=True`；`force` 不能用于 VFS。

        Args:
            path (str): 文件/目录路径或 VFS URI。
            recursive (bool): 递归删除非空目录。
            force (bool): 允许删除工作区外的真实路径；根/工作区根仍拒绝。
        """
        raw = str(path or "").strip()
        if not raw:
            return "错误: path 不能为空"
        target = runtime.resolve_path(raw, follow_symlinks=False)
        if target.uri.selector:
            return f"错误: {raw} 带行选择器；remove 只接受文件/目录路径"
        try:
            ok, message = await runtime.remove_path(
                target, recursive=recursive, force=force
            )
        except VfsReadOnlyError as exc:
            return f"错误: {exc}"
        except VfsError as exc:
            return f"错误: {exc}"
        except FileNotFoundError:
            return f"不存在: {target.display}"
        except OSError as exc:
            return f"错误: 删除失败: {exc}"
        if not ok:
            if message == "不存在":
                return f"不存在: {target.display}"
            return f"错误: {message}"
        text = f"已删除 {target.display}"
        if message:
            text += f"\n↳ {message}"
        return text

    return remove


__all__ = ["make_remove_tool"]
