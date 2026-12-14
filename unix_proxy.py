"""macOS 主网络服务与 GNOME 桌面代理。只接管直连或同端口的本地 HTTP(S) 代理。"""

import ast
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

import config

_LOCK = threading.RLock()
_LOCAL = "127.0.0.1"
_WEB = ("http", "https")
_NETWORKSETUP = "/usr/sbin/networksetup"
_SERVICE_ID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
_UNSUPPORTED = "无法串联当前代理或 PAC，已保留原设置"
_CHANGED = "系统代理已被其他程序修改"
_FAILED = "系统代理恢复校验失败"


def _run(*args, stdin=""):
    env = dict(os.environ, LC_ALL="C")
    if getattr(sys, "frozen", False):
        # 外部系统工具不能加载 PyInstaller 解包目录中的同名动态库。
        env.pop("LD_LIBRARY_PATH", None)
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    result = subprocess.run(args, input=stdin, env=env, encoding="utf-8",
                            capture_output=True, timeout=5, check=True)
    return result.stdout.strip()


def _service():
    if sys.platform == "darwin":
        out = _run("/usr/sbin/scutil", stdin="show State:/Network/Global/IPv4\n"
                   "show State:/Network/Global/IPv6\n")
        match = re.search(r"(?m)^\s*PrimaryService\s*:\s*(\S+)", out)
        if not match or not _SERVICE_ID.fullmatch(match[1]):
            raise RuntimeError("无法识别 macOS 主网络服务")
        return match[1]
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    if sys.platform.startswith("linux") and "gnome" in desktop:
        return "gnome"
    raise RuntimeError("当前桌面不支持自动设置系统代理")


def _mac_name(service):
    # 恢复时始终按原服务 UUID 查名称。换网、改名后也不会改写新的主服务。
    info = _run("/usr/sbin/scutil", stdin=f"show Setup:/Network/Service/{service}\n")
    match = re.search(r"(?m)^[ \t]*UserDefinedName[ \t]*:[ \t]*(.+)$", info)
    if not match or match[1].startswith("-"):
        raise RuntimeError("无法定位原网络服务")
    return match[1]


def _mac_proxy(proto):
    return "securewebproxy" if proto == "https" else "webproxy"


def _mac_read(name, proto):
    option = "socksfirewallproxy" if proto == "socks" else _mac_proxy(proto)
    fields = {}
    for line in _run(_NETWORKSETUP, "-get" + option, name).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    if (fields["Enabled"] not in ("Yes", "No")
            or fields["Authenticated Proxy Enabled"] not in ("0", "1")):
        raise ValueError
    return ([fields["Server"], int(fields["Port"]), fields["Enabled"] == "Yes"],
            fields["Authenticated Proxy Enabled"] == "1")


def _gsettings(action, proto, key, *values):
    schema = "org.gnome.system.proxy" + (f".{proto}" if proto else "")
    return _run("gsettings", action, schema, key, *values)


def _get(proto, key):
    # 精确读取需要的键，避免 list-recursively 读到代理密码。
    value = _gsettings("get", proto, key)
    if key == "use-authentication":
        if value not in ("true", "false"):
            raise ValueError
        return value == "true"
    return ast.literal_eval(value)


def _gnome_read(proto):
    return [_get(proto, "host"), _get(proto, "port"), True]


def _read(service):
    if service == "gnome":
        mode = _get("", "mode")
        blocked = _get("http", "use-authentication")
        http, https = map(_gnome_read, _WEB)
        # 切到 manual 会同时激活休眠的 SOCKS/FTP 设置，不能替用户开启。
        if mode == "none" or not http[0]:
            blocked |= any(_get(proto, "host") for proto in ("socks", "ftp"))
        return dict(mode=mode, blocked=blocked, http=http, https=https)
    name = _mac_name(service)
    pac = _run(_NETWORKSETUP, "-getautoproxyurl", name)
    auto = _run(_NETWORKSETUP, "-getproxyautodiscovery", name)
    blocked = not (re.search(r"(?m)^Enabled:\s*No$", pac)
                   and re.fullmatch(r"Auto Proxy Discovery:\s*Off", auto))
    http, auth = _mac_read(name, "http")
    https, secure_auth = _mac_read(name, "https")
    if not http[2] and not https[2]:
        blocked |= _mac_read(name, "socks")[0][2]
    return dict(mode="service", blocked=blocked or auth or secure_auth, http=http, https=https)


def _valid_port(port):
    return type(port) is int and 1 <= port <= 65535


def _upstream(state):
    if state["blocked"] or state["mode"] not in ("none", "manual", "service"):
        raise ValueError
    for proto in _WEB:
        host, port, enabled = state[proto]
        # networksetup 恢复已关闭的端点时会短暂启用它，故休眠的远端也不接管。
        if (type(host) is not str or host.lower() not in ("", _LOCAL, "localhost")
                or type(port) is not int or not 0 <= port <= 65535
                or type(enabled) is not bool):
            raise ValueError
    http, https = state["http"], state["https"]
    if state["mode"] == "none" or not (http[2] or https[2]):
        return None
    if (all(enabled and host.lower() in (_LOCAL, "localhost") and _valid_port(port)
            for host, port, enabled in (http, https)) and http[1] == https[1]):
        return http[1]
    raise ValueError


def _target(service, port):
    return dict(mode="manual" if service == "gnome" else "service", blocked=False,
                http=[_LOCAL, port, True], https=[_LOCAL, port, True])


def _write(service, proto, before, after):
    host, port, enabled = after
    if service == "gnome":
        # 固定写入顺序，便于识别中途退出时留下的半个端点。
        order = (1, 0) if host == _LOCAL else (0, 1)
        expected = before.copy()
        for index in order:
            if before[index] != after[index]:
                if _gnome_read(proto) != expected:
                    raise RuntimeError(_CHANGED)
                key = ("host", "port")[index]
                _gsettings("set", proto, key, repr(after[index]))
                expected[index] = after[index]
        return
    name = _mac_name(service)
    if _mac_read(name, proto) != (before, False):
        raise RuntimeError(_CHANGED)
    option = "-set" + _mac_proxy(proto)
    try:
        if before[:2] != after[:2]:
            _run(_NETWORKSETUP, option, name, host, str(port))
        elif enabled:
            _run(_NETWORKSETUP, option + "state", name, "on")
    finally:
        # -setwebproxy 会同时打开开关。即使清空旧端点失败，也要先停止转发。
        if not enabled and _mac_read(name, proto) in ((before, False), ([host, port, True], False)):
            _run(_NETWORKSETUP, option + "state", name, "off")


def _path():
    return Path(config.BASE_DIR) / "proxy-lease-v1.json"


def _save(service, port, original, writing):
    path = _path()
    f = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with f:
            json.dump([service, port, original, writing], f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def _load():
    try:
        raw = _path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        service, port, original, writing = json.loads(raw)
        if (not _valid_port(port) or type(writing) is not bool
                or set(original) != {"mode", "blocked", "http", "https"}
                or original["blocked"] is not False or _upstream(original) == port):
            raise ValueError
        if sys.platform == "darwin":
            if not _SERVICE_ID.fullmatch(service) or original["mode"] != "service":
                raise ValueError
        elif (service != "gnome" or original["mode"] not in ("manual", "none")
              or not all(original[p][2] for p in _WEB)):
            raise ValueError
        return service, port, original, writing
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise RuntimeError("系统代理恢复记录损坏") from None


def _claim():
    import fcntl

    path = _path().with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = path.open("a+b")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    except OSError:
        f.close()
        raise
    return f


@contextmanager
def _access():
    with _LOCK:
        try:
            yield
        except (OSError, subprocess.SubprocessError, TypeError, ValueError,
                SyntaxError, KeyError, RecursionError):
            # 原始命令、stderr 或解析错误可能包含个人配置。
            raise RuntimeError("无法访问系统代理，请检查桌面环境和网络设置权限") from None


def current_upstream() -> int | None:
    with _access():
        service = _service()
        current = _read(service)
        saved = _load()
        if saved and saved[0] == service and current == _target(service, saved[1]):
            return _upstream(saved[2])
        try:
            return _upstream(current)
        except ValueError:
            return None


def _restore_protocol(service, proto, port, previous, writing):
    target = [_LOCAL, port, True]
    if service == "gnome":
        actual = _gnome_read(proto)
        # 中途退出时，可能只写了端口。
        partial = [previous[0], port, True]
    else:
        actual, auth = _mac_read(_mac_name(service), proto)
        if auth:
            return
        partial = [*previous[:2], True]
    if actual != previous and (actual == target or (writing and actual == partial)):
        _write(service, proto, actual, previous)
        final = (_gnome_read(proto) if service == "gnome"
                 else _mac_read(_mac_name(service), proto)[0])
        if final != previous:
            raise RuntimeError(_FAILED)


def _restore(service, port, original, writing):
    target = _target(service, port)
    current = _read(service)
    matched = current == target
    if matched and not writing:
        # 仅在程序写入期间识别半写入状态。稳定运行时同样的值可能是用户的选择。
        try:
            _save(service, port, original, True)
        except OSError:
            pass  # 磁盘满时仍须尝试解除接管。
    # 代理设置分多次写入。逐协议检查归属，保留外部修改并回滚仍指向本程序的部分。
    if (service == "gnome" and original["mode"] == "none" and matched
            and _get("", "mode") == "manual"):
        _gsettings("set", "", "mode", "'none'")
        if _get("", "mode") != "none":
            raise RuntimeError(_FAILED)
    failed = False
    for proto in _WEB:
        try:
            _restore_protocol(service, proto, port, original[proto], writing)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError):
            # 一项恢复失败时仍须尽力断开另一项，保留快照供下次重试。
            failed = True
    if failed or (matched and _read(service) != original):
        raise RuntimeError(_FAILED)
    _path().unlink(missing_ok=True)
    return matched


class ProxyLease:
    def __init__(self):
        self._handle = self._saved = self.upstream = None

    def owned(self) -> bool:
        with _access():
            if not self._saved:
                return False
            service, port, _, _ = self._saved
            return service == _service() and _read(service) == _target(service, port)

    def recover(self, expected_port=None) -> bool:
        if expected_port is not None and not _valid_port(expected_port):
            raise ValueError("系统代理端口无效")
        with _access():
            handle = _claim()
            if handle is None:
                return False
            with handle:
                saved = _load()
                if saved is None or (expected_port is not None and saved[1] != expected_port):
                    return False
                return _restore(*saved)

    def acquire(self, port: int, *, require_supported=False) -> bool:
        if not _valid_port(port):
            raise ValueError("系统代理端口无效")
        with _access():
            if self._saved:
                if self._saved[1] == port and self.owned():
                    return True
                raise RuntimeError("系统代理已变更，请先结束本次代理")
            handle = _claim()
            if handle is None:
                raise RuntimeError("已有实例正在使用系统代理")
            try:
                pending = _load()
                if pending:
                    _restore(*pending)
                service = _service()
                original = _read(service)
                try:
                    # Unix 后端始终保留不支持的配置，包括无上游探测的调用。
                    upstream = _upstream(original)
                except ValueError:
                    raise RuntimeError(_UNSUPPORTED) from None
                if upstream == port:
                    raise RuntimeError("本地代理端口冲突")
                _save(service, port, original, True)
                if service != _service() or _read(service) != original:
                    _path().unlink()
                    raise RuntimeError(_CHANGED)
            except Exception:
                handle.close()
                raise
            self._handle, self._saved = handle, (service, port, original, True)
            self.upstream = upstream
            try:
                target = _target(service, port)
                for proto in _WEB:
                    if original[proto] != target[proto]:
                        _write(service, proto, original[proto], target[proto])
                if original["mode"] == "none":
                    if _read(service) != dict(target, mode="none"):
                        raise RuntimeError(_CHANGED)
                    _gsettings("set", "", "mode", "'manual'")
                if not self.owned():
                    raise RuntimeError("系统代理接管校验失败")
                _save(service, port, original, False)
                self._saved = (service, port, original, False)
            except Exception:
                self.restore()
                raise
            return True

    def restore(self) -> bool:
        with _access():
            if not self._saved:
                return False
            try:
                restored = _restore(*self._saved)
            except Exception:
                self._saved = (*self._saved[:3], True)
                raise
            self._handle.close()
            self._saved = self._handle = self.upstream = None
            return restored


def start_watchdog(port):
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args.append(str(Path(__file__).resolve().with_name("app.py")))
    args.extend(["--proxy-watch", str(os.getpid()), str(port)])
    return subprocess.Popen(args, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def watchdog_main(pid, port):
    pid, port = int(pid), int(port)
    if not 1 < pid <= 2**31 - 1 or not _valid_port(port):
        raise ValueError("监护进程参数无效")
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(1)
    if ProxyLease().recover(expected_port=port):
        from clash_link import recover_selector
        recover_selector()
