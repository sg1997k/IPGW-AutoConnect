"""与正在运行的 Clash Verge 串联。只通过本机命名管道操作当前选择组。"""
import hashlib
import http.client
import io
import json
from urllib.parse import quote, urlencode
import winreg

from clash_profile import profile

_KEY = r"Software\IPGW-AutoConnect"
_SAVED = "SelectorLeaseV1"
_CHECKS = ("https://www.gstatic.com/generate_204",
           "https://connectivitycheck.platform.hicloud.com/generate_204")


class ClashError(RuntimeError):
    pass


class _Pipe:
    def __init__(self, stream):
        self.stream = stream

    def makefile(self, mode):
        return io.BufferedReader(self.stream)


def _api(pipe, path, data=None):
    method = "GET" if data is None else "PUT"
    payload = b"" if data is None else json.dumps(data).encode("utf-8")
    header = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
              f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n")
    try:
        with open(pipe, "r+b", buffering=0) as stream:
            stream.write(header.encode("ascii") + payload)
            with http.client.HTTPResponse(_Pipe(stream)) as response:
                response.begin()
                if response.status == 204:
                    return {}
                if response.status == 200:
                    result = json.loads(response.read(512 * 1024))
                    if isinstance(result, dict):
                        return result
    except (OSError, ValueError, http.client.HTTPException):
        pass
    raise ClashError("当前线路未响应，请检查网络设置")


def _hash(name):
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _clear():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _SAVED)
    except FileNotFoundError:
        pass


def _remember(port, group, original, selected):
    # 崩溃恢复只需匹配两个候选。不要在注册表中另存节点名、地址或连接凭据。
    data = json.dumps([port, _hash(group), _hash(original), _hash(selected)])
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, _SAVED, 0, winreg.REG_SZ, data)


def recover_selector():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            data = winreg.QueryValueEx(key, _SAVED)[0]
    except FileNotFoundError:
        return
    try:
        port, group, old, expected = json.loads(data)
    except (TypeError, ValueError):
        _clear()
        return
    cfg = profile(port)
    if not cfg or _hash(cfg.group) != group:
        return
    path = "/proxies/" + quote(cfg.group, safe="")
    now = _api(cfg.pipe, path).get("now")
    if now and _hash(now) == expected:
        for candidate in cfg.pair(now).values():
            if _hash(candidate) == old:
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
        if not self.nodes:
            raise ClashError("找不到对应的 IPv4 和 IPv6 线路")

    def current(self):
        group = _api(self.cfg.pipe, self.path)
        name = group.get("now")
        if group.get("type") != "Selector" or not name or name not in group.get("all", []):
            raise ClashError("线路已变更，请重新启用")
        return name

    def family(self):
        return "v6" if self.selected == self.nodes["v6"] else "v4"

    def check(self):
        if self.current() != self.selected:
            raise ClashError("检测到手动切换，已停止自动选择")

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
        if mode == "smart":
            if self._works("v6"):
                target = "v6"
            elif self._works("v4"):
                target = "v4"
            else:
                self.check()
                return False  # 两边都不通时不来回切换，等待下次探测。
        name = self.nodes[target]
        self.check()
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
        return True

    def restore(self):
        if self.selected != self.original and self.current() == self.selected:
            _api(self.cfg.pipe, self.path, {"name": self.original})
            if self.current() != self.original:
                raise ClashError("未能恢复原线路")
        _clear()
