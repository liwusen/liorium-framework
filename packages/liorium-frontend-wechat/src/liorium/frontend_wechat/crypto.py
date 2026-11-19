"""媒体解密：AES-128-ECB + PKCS#7（与官方协议一致）。

``cryptography`` 是 ``[media]`` 额外依赖；没装时抛 :class:`MediaUnavailable`，
由前端降级成一条 notice（图片入站不能因为缺依赖把整个会话打死）。
"""

from __future__ import annotations

__all__ = ["MediaUnavailable", "decrypt_ecb", "encrypt_ecb", "pad_pkcs7", "unpad_pkcs7"]


class MediaUnavailable(RuntimeError):
    """没有装 ``cryptography``（或版本不可用）。"""


def pad_pkcs7(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def unpad_pkcs7(data: bytes) -> bytes:
    if not data:
        raise ValueError("空密文")
    pad = data[-1]
    if pad < 1 or pad > 16 or len(data) < pad:
        raise ValueError("PKCS#7 填充不合法")
    if data[-pad:] != bytes([pad]) * pad:
        raise ValueError("PKCS#7 填充不一致")
    return data[:-pad]


def decrypt_ecb(data: bytes, key: bytes) -> bytes:
    """AES-128-ECB 解密并去填充。"""
    if len(key) != 16:
        raise ValueError(f"AES key 必须是 16 字节，收到 {len(key)}")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - 取决于安装环境
        raise MediaUnavailable(
            "微信媒体解密需要 cryptography：pip install 'liorium[wechat]'"
        ) from exc
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    return unpad_pkcs7(plain)


def encrypt_ecb(data: bytes, key: bytes) -> bytes:
    """AES-128-ECB 加密并补 PKCS#7（出站媒体上传）。"""
    if len(key) != 16:
        raise ValueError(f"AES key 必须是 16 字节，收到 {len(key)}")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - 取决于安装环境
        raise MediaUnavailable(
            "微信媒体加密需要 cryptography：pip install 'liorium[wechat]'"
        ) from exc
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(pad_pkcs7(data)) + encryptor.finalize()
