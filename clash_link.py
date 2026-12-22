"""与正在运行的 Clash Verge 串联。只通过本机命名管道或 Unix 套接字操作当前选择组。"""
from contextlib import contextmanager
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import stat
import time
from urllib.parse import quote, urlencode

import config
from clash_profile import local_socket, profile

if config.IS_WINDOWS:
    import winreg

_KEY = r"Software\IPGW-AutoConnect"
_SAVED = "SelectorLeaseV1"
_CHECKS = ("https://www.gstatic.com/generate_204",
           "https://connectivitycheck.platform.hicloud.com/generate_204")


class ClashError(RuntimeError):
    pass


class ManualSelection(ClashError):
    pass


class _Pipe:
    def __init__(self, stream):
        self.stream = stream

    def makefile(self, mode):
        return io.BufferedReader(self.stream)


@contextmanager
def _send(pipe, request):
    if config.IS_WINDOWS:
        with open(pipe, "r+b", buffering=0) as stream:
            stream.write(request)
            yield _Pipe(stream)
    else:
        if not local_socket(pipe):
            raise ClashError("本机控制接口不可用")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(pipe)
            stream.sendall(request)
            yield stream


def _api(pipe, path, data=None):
    method = "GET" if data is None else "PUT"
    payload = b"" if data is None else json.dumps(data).encode("utf-8")
    header = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
              f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n")
    try:
        with _send(pipe, header.encode("ascii") + payload) as stream:
            with http.client.HTTPResponse(stream) as response:
                response.begin()
                if response.status == 204:
                    return {}
                if response.status == 200:
                    raw = response.read(512 * 1024 + 1)
                    if len(raw) > 512 * 1024:
                        raise ClashError("本机控制接口响应过大")
                    result = json.loads(raw)
                    if isinstance(result, dict):
                        return result
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        pass
    raise ClashError("当前线路未响应，请检查网络设置")


def _hash(name):
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _lease_path():
    return Path(config.BASE_DIR) / "selector-lease.json"


def _clear():
    if not config.IS_WINDOWS:
        _lease_path().unlink(missing_ok=True)
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _SAVED)
    except FileNotFoundError:
        pass


def _remember(port, group, original, selected):
    # 崩溃恢复只需匹配两个候选。不要另存节点名、地址或连接凭据。
    data = json.dumps([port, _hash(group), _hash(original), _hash(selected)])
    if not config.IS_WINDOWS:
        config._atomic_write(_lease_path(), data.encode("ascii"))
        return
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, _SAVED, 0, winreg.REG_SZ, data)


def _read_lease():
    if config.IS_WINDOWS:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            return winreg.QueryValueEx(key, _SAVED)[0]
    path = _lease_path()
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > 512):
        raise ClashError("无法验证线路恢复记录")
    with path.open("rb") as stream:
        return stream.read(513)


def recover_selector():
    try:
        port, group, old, expected = json.loads(_read_lease())
        if type(port) is not int or not all(isinstance(v, str) for v in (group, old, expected)):
            raise ValueError
    except FileNotFoundError:
        return
    except (TypeError, ValueError):
        _clear()
        return
    cfg = profile(port)
    if not cfg or _hash(cfg.group) != group:
        return
    path = "/proxies/" + quote(cfg.group, safe="")
    state = _api(cfg.pipe, path)
    now = state.get("now")
    if (state.get("type") != "Selector" or not isinstance(now, str)
            or not isinstance(state.get("all"), list)):
        raise ClashError("线路已变更，请检查原设置")
    if now and _hash(now) == expected:
        for candidate in cfg.pair(now).values():
            if _hash(candidate) == old and candidate in state.get("all", []):
                _api(cfg.pipe, path, {"name": candidate})
                if _api(cfg.pipe, path).get("now") != candidate:
                    raise ClashError("未能恢复原线路")
                break
    _clear()


class ClashLink:
    def __init__(self, port):
        self.port = port
        self.cfg = profile(port)
        if not self.cfg:
            raise ClashError("当前代理不支持切换，已保留原设置")
        self.path = "/proxies/" + quote(self.cfg.group, safe="")
        self.original = self.selected = self.current()
        self.nodes = self.cfg.pair(self.original)
        self._last_mode = None
        self._candidate = None
        self._recover_at = 0
        if not self.nodes:
            raise ClashError("找不到对应的 IPv4 和 IPv6 线路")

    def current(self):
        group = _api(self.cfg.pipe, self.path)
        name = group.get("now")
        if (group.get("type") != "Selector" or not isinstance(name, str) or not name
                or not isinstance(group.get("all"), list) or name not in group["all"]):
            raise ClashError("线路已变更，请重新启用")
        return name

    def family(self):
        return "v6" if self.selected == self.nodes["v6"] else "v4"

    def check(self):
        if self.current() != self.selected:
            raise ManualSelection("检测到手动切换，已停止自动选择")

    def _works(self, family):
        node = quote(self.nodes[family], safe="")
        for url in _CHECKS:
            path = f"/proxies/{node}/delay?" + urlencode({"timeout": 3000, "url": url})
            try:
                delay = _api(self.cfg.pipe, path).get("delay")
                if type(delay) is int and delay > 0:
                    return True
            except ClashError:
                continue
        return False

    def apply(self, mode):
        self.check()
        target = mode
        continuing = self._last_mode == mode == "smart"
        self._last_mode = mode
        if mode == "smart":
            if self._works("v6"):
                target = "v6"
            elif self._works("v4"):
                target = "v4"
            else:
                self._candidate = None
                self.check()
                return False  # 两边都不通时不来回切换，等待下次探测。
        name = self.nodes[target]
        self.check()
        if continuing and name != self.selected:
            # 一次异常只触发复查。回到 IPv6 还需等冷却结束，当前 IPv4 也失败时除外。
            waiting = target == "v6" and time.monotonic() < self._recover_at
            if self._candidate != target or waiting:
                self._candidate = target
                if target == "v4":
                    return False
                if self._works("v4"):
                    self.check()
                    return True
                self.check()
        self._candidate = None
        if name != self.selected:
            # 配对中只有一个非原始节点。直到证实恢复成功，始终保留其恢复记录。
            if name != self.original:
                _remember(self.port, self.cfg.group, self.original, name)
                self.selected = name
            _api(self.cfg.pipe, self.path, {"name": name})
            if self.current() != name:
                raise ClashError("线路切换未生效，已撤回")
            self.selected = name
            if name == self.original:
                _clear()
        if mode == "smart" and target == "v4":
            if not continuing or not self._recover_at:
                self._recover_at = time.monotonic() + 120
        else:
            self._recover_at = 0
        return True

    def restore(self):
        if self.selected != self.original and self.current() == self.selected:
            _api(self.cfg.pipe, self.path, {"name": self.original})
            if self.current() != self.original:
                raise ClashError("未能恢复原线路")
        _clear()
