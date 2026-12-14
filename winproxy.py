"""当前桌面用户的 WinINet LAN 代理。只在本地监听成功后调用 acquire。"""

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
from dataclasses import dataclass, asdict
import json
import re
import threading
import winreg

_DIRECT, _PROXY, _PAC = 1, 2, 4
_FLAGS, _SERVER, _BYPASS, _URL, _FLAGS_UI = 1, 2, 3, 4, 10
_PER_CONNECTION, _PROXY_CHANGED, _REFRESH = 75, 95, 37
_KEY = r"Software\IPGW-AutoConnect"
_VALUE = "ProxyLeaseV1"
_POLICY = r"Software\Policies\Microsoft\Windows\CurrentVersion\Internet Settings"
_MUTEX = r"Local\IPGW-AutoConnect.ProxyLeaseV1"
_LOCK = threading.RLock()


@dataclass(frozen=True, repr=False)
class _Settings:
    flags: int
    server: str
    bypass: str
    pac: str


def _target(port, original=None):
    address = f"127.0.0.1:{port}"
    server = f"http={address};https={address}"
    bypass = "localhost;127.*;[::1];<local>"
    if original and original.flags & _PROXY:
        # 保留原有内网例外以及不由本工具转发的其他协议。
        extras = [item.strip() for item in original.server.split(";")
                  if item.strip().lower().startswith(("socks=", "ftp="))]
        server = ";".join([server, *extras])
        entries = [s.strip() for s in original.bypass.split(";") if s.strip()]
        bypass = ";".join(dict.fromkeys([*entries, *bypass.split(";")]))
    return _Settings(_DIRECT | _PROXY, server, bypass, "")


def _valid_port(port):
    return type(port) is int and 1 <= port <= 65535


def _upstream(settings):
    if not settings.flags & _PROXY or settings.flags & _PAC:
        return None
    server = settings.server.strip().lower()
    if "=" in server:
        parts = {}
        for part in server.rstrip(";").split(";"):
            key, sep, value = part.strip().partition("=")
            if key in parts or key not in ("http", "https", "ftp", "socks") or not sep:
                return None
            parts[key] = value
        if "http" not in parts or parts["http"] != parts.get("https"):
            return None
        server = parts["http"]
    match = re.fullmatch(r"(?:http://)?(?:127\.0\.0\.1|localhost):([0-9]{1,5})", server)
    if match and _valid_port(port := int(match[1])):
        return port
    return None


# INTERNET_PER_CONN_OPTIONW 的 union 需同时兼容 32/64 位对齐。
class _Value(ct.Union):
    _fields_ = [("flags", wt.DWORD), ("ptr", ct.c_void_p), ("time", wt.FILETIME)]


class _Option(ct.Structure):
    _fields_ = [("kind", wt.DWORD), ("value", _Value)]


class _List(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("connection", wt.LPWSTR), ("count", wt.DWORD),
                ("error", wt.DWORD), ("options", ct.POINTER(_Option))]


_inet = ct.WinDLL("wininet", use_last_error=True)
_kernel = ct.WinDLL("kernel32", use_last_error=True)
_query = _inet.InternetQueryOptionW
_query.argtypes = (wt.HANDLE, wt.DWORD, ct.c_void_p, ct.POINTER(wt.DWORD))
_query.restype = wt.BOOL
_set = _inet.InternetSetOptionW
_set.argtypes = (wt.HANDLE, wt.DWORD, ct.c_void_p, wt.DWORD)
_set.restype = wt.BOOL
_kernel.GlobalFree.argtypes = (ct.c_void_p,)
_kernel.GlobalFree.restype = ct.c_void_p
_kernel.CreateMutexW.argtypes = (ct.c_void_p, wt.BOOL, wt.LPCWSTR)
_kernel.CreateMutexW.restype = wt.HANDLE
_kernel.CloseHandle.argtypes = (wt.HANDLE,)
_kernel.CloseHandle.restype = wt.BOOL


def _options(flags):
    options = (_Option * 4)()
    for item, kind in zip(options, (flags, _SERVER, _BYPASS, _URL)):
        item.kind = kind
    return _List(ct.sizeof(_List), None, 4, 0, options)


def _read():
    # UI 标志能区分自动检测的用户选择和 WinINet 的临时检测结果。
    for kind in (_FLAGS_UI, _FLAGS):
        request = _options(kind)
        size = wt.DWORD(request.size)
        items = request.options
        try:
            if _query(None, _PER_CONNECTION, ct.byref(request), ct.byref(size)):
                strings = [ct.wstring_at(item.value.ptr) if item.value.ptr else ""
                           for item in items[1:4]]
                return _Settings(items[0].value.flags, *strings)
        finally:
            for item in items[1:4]:
                if item.value.ptr:
                    _kernel.GlobalFree(item.value.ptr)
    raise RuntimeError("无法读取 Windows 系统代理")


def _write(settings):
    # 受整机策略管理时不能改动其他用户的代理。
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _POLICY) as key:
            per_user, _ = winreg.QueryValueEx(key, "ProxySettingsPerUser")
    except FileNotFoundError:
        per_user = 1
    if per_user != 1:
        raise RuntimeError("Windows 代理由整机策略管理")
    request = _options(_FLAGS)
    request.options[0].value.flags = settings.flags
    strings = [ct.create_unicode_buffer(s)
               for s in (settings.server, settings.bypass, settings.pac)]
    for item, buf in zip(request.options[1:4], strings):
        item.value.ptr = ct.addressof(buf)
    if not _set(None, _PER_CONNECTION, ct.byref(request), request.size):
        raise RuntimeError("无法写入 Windows 系统代理")
    _set(None, _PROXY_CHANGED, None, 0)
    if not _set(None, _REFRESH, None, 0):
        raise RuntimeError("无法刷新 Windows 系统代理")


def _load():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            data, kind = winreg.QueryValueEx(key, _VALUE)
    except FileNotFoundError:
        return None
    try:
        if kind != winreg.REG_SZ:
            raise ValueError
        port, original = json.loads(data)
        settings = _Settings(**original)
        if (not _valid_port(port) or type(settings.flags) is not int
                or not 0 <= settings.flags <= 15
                or any(type(s) is not str or "\x00" in s
                       for s in (settings.server, settings.bypass, settings.pac))):
            raise ValueError
        return port, settings
    except (TypeError, ValueError, RecursionError):
        raise RuntimeError("系统代理恢复记录损坏") from None


def _save(port, original):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, _VALUE, 0, winreg.REG_SZ, json.dumps([port, asdict(original)]))


def _clear():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _VALUE)
    except FileNotFoundError:
        pass


def _claim():
    # 只用对象的存活期做互斥，支持跨线程释放，进程崩溃由 Windows 回收句柄。
    ct.set_last_error(0)
    handle = _kernel.CreateMutexW(None, False, _MUTEX)
    if not handle:
        raise RuntimeError("无法锁定系统代理")
    if ct.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        _kernel.CloseHandle(handle)
        return None
    return handle


@contextmanager
def _access():
    with _LOCK:
        try:
            yield
        except (OSError, UnicodeError, ct.ArgumentError):
            # 不把包含原始系统设置的异常带到 UI 或日志中。
            raise RuntimeError("无法访问 Windows 系统代理或恢复记录") from None


def current_upstream() -> int | None:
    """仅返回单一本机 HTTP 上游端口，排除本工具自身。"""
    with _access():
        current = _read()
        saved = _load()
        if saved and current == _target(*saved):
            return _upstream(saved[1])
        return _upstream(current)


def _restore(port, original):
    # 只有完整设置仍匹配时才恢复，用户手工关闭代理也算外部变更。
    matched = _read() == _target(port, original)
    if matched:
        _write(original)
        if _read() != original:
            raise RuntimeError("系统代理恢复校验失败")
    _clear()
    return matched


class ProxyLease:
    """由持有者显式 restore，崩溃后可在下次启动或守护进程中 recover。"""

    def __init__(self):
        self._handle = None
        self._saved = None
        self.upstream: int | None = None

    def owned(self) -> bool:
        with _access():
            return self._saved is not None and _read() == _target(*self._saved)

    def recover(self, expected_port=None) -> bool:
        with _access():
            if expected_port is not None and not _valid_port(expected_port):
                raise ValueError("系统代理端口无效")
            handle = _claim()
            if handle is None:
                return False
            try:
                saved = _load()
                if saved is None or (expected_port is not None and saved[0] != expected_port):
                    return False
                return _restore(*saved)
            finally:
                _kernel.CloseHandle(handle)

    def acquire(self, port: int, *, require_supported=False) -> bool:
        with _access():
            if not _valid_port(port):
                raise ValueError("系统代理端口无效")
            if self._saved:
                if self._saved[0] == port and self.owned():
                    return True
                raise RuntimeError("系统代理已变更，请先结束本次代理")
            handle = _claim()
            if handle is None:
                raise RuntimeError("已有实例正在使用系统代理")
            try:
                pending = _load()
                if pending:
                    _restore(*pending)
                original = _read()
                if not 0 <= original.flags <= 15:
                    raise RuntimeError("不支持当前系统代理配置")
                upstream = _upstream(original)
                if require_supported and original.flags & (_PROXY | _PAC) and upstream is None:
                    raise RuntimeError("无法串联当前代理或 PAC，已保留原设置")
                if upstream == port or original == _target(port, original):
                    raise RuntimeError("本地代理端口冲突")
                _save(port, original)
                if _read() != original:
                    _clear()
                    raise RuntimeError("系统代理已被其他程序修改")
            except Exception:
                _kernel.CloseHandle(handle)
                raise
            self._handle = handle
            self._saved = (port, original)
            self.upstream = upstream
            try:
                _write(_target(port, original))
                if not self.owned():
                    raise RuntimeError("系统代理接管校验失败")
            except Exception:
                self.restore()
                raise
            return True

    def restore(self) -> bool:
        with _access():
            if self._saved is None:
                return False
            restored = _restore(*self._saved)
            _kernel.CloseHandle(self._handle)
            self._handle = self._saved = self.upstream = None
            return restored
