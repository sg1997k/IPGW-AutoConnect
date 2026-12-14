"""Windows 进程间协作。提权辅助进程只接受两种固定的过滤策略，不读用户配置。"""
import ctypes as ct
from ctypes import wintypes as wt
from contextlib import ExitStack
import os
import re
import secrets
import subprocess
import sys

from family_filter import FamilyFilter

_kernel = ct.WinDLL("kernel32", use_last_error=True)
_shell = ct.WinDLL("shell32", use_last_error=True)
_SYNC = 0x100000
_MODIFY_EVENT = 2
_INFINITE = 0xFFFFFFFF
_TIMEOUT = 258
_EVENTS = ("stop", "v6", "v4", "ready", "keep", "kept")
TRIAL_SECONDS = 30


class _Execute(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD), ("mask", wt.ULONG), ("window", wt.HWND),
        ("verb", wt.LPCWSTR), ("file", wt.LPCWSTR), ("params", wt.LPCWSTR),
        ("directory", wt.LPCWSTR), ("show", ct.c_int), ("instance", wt.HINSTANCE),
        ("id_list", ct.c_void_p), ("class_name", wt.LPCWSTR), ("key", wt.HKEY),
        ("hot_key", wt.DWORD), ("icon", wt.HANDLE), ("process", wt.HANDLE),
    ]


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


_create = _bind(_kernel, "CreateEventW", wt.HANDLE, ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
_open = _bind(_kernel, "OpenEventW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)
_process = _bind(_kernel, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_set = _bind(_kernel, "SetEvent", wt.BOOL, wt.HANDLE)
_close = _bind(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
_many = _bind(_kernel, "WaitForMultipleObjects", wt.DWORD, wt.DWORD,
              ct.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD)
_execute = _bind(_shell, "ShellExecuteExW", wt.BOOL, ct.POINTER(_Execute))


def _wait(handles, timeout=_INFINITE):
    values = (wt.HANDLE * len(handles))(*handles)
    index = _many(len(handles), values, False, timeout)
    if index == 0xffffffff:
        raise ct.WinError(ct.get_last_error())
    return index


def _hold(stack, handle):
    if not handle:
        raise ct.WinError(ct.get_last_error())
    stack.callback(_close, handle)
    return handle


def _signal(handle):
    if not _set(handle):
        raise ct.WinError(ct.get_last_error())


def _events(stack, token, create=False):
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("无效标识")
    events = {}
    for name in _EVENTS:
        path = f"Local\\IPGW-{token}-{name}"
        handle = (_create(None, False, False, path) if create
                  else _open(_SYNC | _MODIFY_EVENT, False, path))
        events[name] = _hold(stack, handle)
    return events


def _command(*args):
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py"), *args]


def guard_main(pid, token):
    with ExitStack() as stack:
        parent = _hold(stack, _process(_SYNC, False, int(pid)))
        e = _events(stack, token)
        policy = FamilyFilter()
        stack.callback(policy.close)
        wait = 20000
        while True:
            # 父进程崩溃或首次切换后未确认时，独立结束动态会话。
            action = _wait([parent, e["stop"], e["v6"], e["v4"], e["keep"]], wait)
            if action in (0, 1, _TIMEOUT):
                return
            if action == 4:
                wait = _INFINITE
                _signal(e["kept"])
            else:
                policy.apply("v6" if action == 2 else "v4")
                wait = int(TRIAL_SECONDS * 1000)
                _signal(e["ready"])


class Guard:
    def __init__(self):
        self.handles = ExitStack()
        self.process = None

    def _launch(self):
        token = secrets.token_hex(16)
        self.events = _events(self.handles, token, create=True)
        exe, *args = _command("--ip-guard", str(os.getpid()), token)
        info = _Execute(size=ct.sizeof(_Execute), mask=0x40 | 0x100 | 0x400,
                        verb="runas", file=exe, params=subprocess.list2cmdline(args), show=0)
        if not _execute(ct.byref(info)):
            raise RuntimeError("未获得管理员授权，未启用强制模式")
        self.process = _hold(self.handles, info.process)

    def apply(self, mode):
        if mode not in ("v6", "v4"):
            raise ValueError("无效的过滤模式")
        try:
            if not self.process:
                self._launch()
            _signal(self.events[mode])
            if _wait([self.process, self.events["ready"]], 20000) != 1:
                raise RuntimeError("Windows 网络过滤未就绪，已撤回切换")
        except Exception:
            self.close()
            raise

    def confirm(self):
        _signal(self.events["keep"])
        if _wait([self.process, self.events["kept"]], 3000) != 1:
            raise RuntimeError("强制模式确认超时")

    def alive(self):
        return bool(self.process) and _wait([self.process], 0) == _TIMEOUT

    def close(self):
        if self.process and self.alive():
            _signal(self.events["stop"])
            if _wait([self.process], 6000) != 0:
                raise RuntimeError("正在等待 Windows 解除过滤")
        self.handles.close()
        self.process = None


def start_watchdog(port):
    # 监护进程必须独立解包，否则父进程退出时会同时删除它仍在使用的 DLL。
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    return subprocess.Popen(_command("--proxy-watch", str(os.getpid()), str(port)),
                            creationflags=subprocess.CREATE_NO_WINDOW, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True)


def watchdog_main(pid, port):
    from winproxy import ProxyLease
    with ExitStack() as stack:
        parent = _process(_SYNC, False, int(pid))
        if parent:
            _wait([_hold(stack, parent)])
        elif ct.get_last_error() != 87:  # 父进程已退出时，OpenProcess 返回 ERROR_INVALID_PARAMETER。
            return
        if ProxyLease().recover(expected_port=int(port)):
            from clash_link import recover_selector
            recover_selector()
