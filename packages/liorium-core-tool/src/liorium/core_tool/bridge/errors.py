"""桥 RPC 错误类型。"""

from __future__ import annotations


class BridgeError(Exception):
    """带稳定错误码的桥错误（客户端会还原成 ``BridgeError``）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"[{self.code}] {self.message}")


__all__ = ["BridgeError"]
