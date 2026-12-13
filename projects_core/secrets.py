"""门户密码的保存方式。

Windows 上用系统自带的账户加密（DPAPI）保存，密文只能由本机的同一个 Windows 账户解开，
整份数据目录被拷到别的电脑或别的账户下时，密码不会随之泄露。
其他系统没有这个接口，保持明文，读取时两种格式都认。

文件里的写法：
  明文：  "password": "..."
  密文：  "password_enc": "dpapi:v1:<Base64>"
"""

from __future__ import annotations

import base64
import sys

PREFIX = "dpapi:v1:"
_APP_ENTROPY = b"PMWorkbench/srm/v1"


def available() -> bool:
    return sys.platform == "win32"


def encrypt(text: str) -> str:
    if not text or not available():
        return ""
    return PREFIX + base64.b64encode(_protect(text.encode("utf-8"))).decode("ascii")


def decrypt(token: str) -> str:
    token = (token or "").strip()
    if not token.startswith(PREFIX):
        raise ValueError("不是加密保存的密码")
    if not available():
        raise OSError("当前系统不支持解开加密密码")
    return _unprotect(base64.b64decode(token[len(PREFIX):])).decode("utf-8")


# ---------------------------------------------------------------- Windows DPAPI

_blob_cache = None          # 系统 DLL 与结构体定义只加载一次，解密不再每次重新加载


def _blob_module():
    global _blob_cache
    if _blob_cache is None:
        _blob_cache = _load_blob_module()
    return _blob_cache


def _load_blob_module():
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(BLOB), wintypes.LPCWSTR, ctypes.POINTER(BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(BLOB)]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(BLOB), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(BLOB)]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return ctypes, BLOB, crypt32, kernel32


def _protect(raw: bytes) -> bytes:
    ctypes, BLOB, crypt32, kernel32 = _blob_module()
    buf = ctypes.create_string_buffer(raw, len(raw))
    src = BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    entropy_buf = ctypes.create_string_buffer(_APP_ENTROPY, len(_APP_ENTROPY))
    entropy = BLOB(len(_APP_ENTROPY), ctypes.cast(entropy_buf, ctypes.POINTER(ctypes.c_char)))
    out = BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(src), None, ctypes.byref(entropy), None, None, 0x1, ctypes.byref(out))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptProtectData")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def _unprotect(raw: bytes) -> bytes:
    ctypes, BLOB, crypt32, kernel32 = _blob_module()
    buf = ctypes.create_string_buffer(raw, len(raw))
    src = BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    entropy_buf = ctypes.create_string_buffer(_APP_ENTROPY, len(_APP_ENTROPY))
    entropy = BLOB(len(_APP_ENTROPY), ctypes.cast(entropy_buf, ctypes.POINTER(ctypes.c_char)))
    out = BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(src), None, ctypes.byref(entropy), None, None, 0x1, ctypes.byref(out))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
