"""后台联网、单实例与无界面入口。导入本模块不会初始化桌面或访问网络。"""
import os
import queue
import socket
import threading
from datetime import datetime

import config as cfgmod
import sso_core as core

SINGLE_PORT = 47321
UPDATE_PERIOD = 24 * 3600
WATCH_SECONDS = 60
RECONNECT_QUESTION = ("强制 IPv6 可能阻断校园网认证。切回智能选择并立即重试吗？\n\n"
                      "切回后允许使用 IPv4。选择「否」会保留强制 IPv6 并重新检查。")


def _base_dir():
    return cfgmod.BASE_DIR


def acquire_single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", SINGLE_PORT))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def check_configured_connection(cfg, mode=None, *, progress=None, current=None):
    try:
        return core.check_connection(cfg.get("username"), cfg.get("password"), int(cfg.get("ac_id", 1)),
                                     mode=mode, progress=progress, current=current)
    except Exception as ex:
        return core.Connection("unknown", "状态检查暂时失败（%s）" % type(ex).__name__)


def next_check(state, failures, interval):
    if state in ("failed", "pending", "unknown", "other", "idle"):
        failures += 1
        first = 15 if state in ("unknown", "pending") else 60
        cap = 900 if state == "failed" else WATCH_SECONDS
        return min(first * 2 ** min(failures - 1, 6), cap), failures
    return interval * 60, 0


def _wait_or_recheck(wait, seconds, connected):
    # 定期更新账号详情，期间只探测外网。长时间认证退避期间也能及时发现恢复。
    while seconds > WATCH_SECONDS:
        if wait(WATCH_SECONDS):
            return
        try:
            if core.internet_available() != connected:
                return
        except Exception:
            # 交给完整检查处理异常，不让短探测终止后台线程。
            return
        seconds -= WATCH_SECONDS
    wait(seconds)


class Monitor(threading.Thread):
    def __init__(self, out: "queue.Queue", log=None):
        super().__init__(daemon=True)
        self.out = out
        self.log = log
        self.mode = "smart"
        self.last_state = None
        self._stopping = threading.Event()
        self._wake = threading.Event()

    def stop(self):
        self._stopping.set()
        self._wake.set()

    def trigger(self):
        self._wake.set()

    def set_mode(self, mode):
        if self.mode != mode:
            self.mode = mode
            self.last_state = None
            self.trigger()

    def offer_smart(self):
        return self.mode == "v6" and self.last_state in ("unknown", "failed", "pending")

    def _wait_for_check(self, seconds, connected):
        def wait(delay):
            return self._wake.wait(delay) or self._stopping.is_set()
        _wait_or_recheck(wait, seconds, connected)

    def run(self):
        failures = 0
        previous = None
        while not self._stopping.is_set():
            self._wake.clear()
            cfg = cfgmod.load()
            interval = max(1, int(cfg.get("interval_minutes", 3)))
            mode = self.mode

            def current():
                return mode == self.mode and not self._stopping.is_set() and not self._wake.is_set()

            def progress(state):
                if current() and (state != "online" or self.last_state not in ("online", "reachable")):
                    self.out.put((state, {}))

            result = check_configured_connection(cfg, mode, progress=progress, current=current)
            if not current():
                continue  # 切换期间得到的旧结果不能覆盖新模式的状态。
            if self.log:
                self.log(模式=mode or "off", 认证="restored" if result.restored else result.state,
                         网关=result.reason, **({"查询": result.path} if result.path else {}))
            connected = result.state in ("online", "reachable")
            if connected:
                self.out.put(("online", result.info if result.state == "online" else {}))
            else:
                self.out.put((result.state, result.message))
            signature = (mode, "online") if connected else (mode, result.state, result.reason)
            if previous != signature or result.restored:
                self.out.put(("log", result.message))
                if result.restored:
                    self.out.put(("notify", ("已重新连上", result.message)))
                elif result.state == "failed":
                    self.out.put(("notify", ("校园网认证失败", result.message)))
            previous = signature
            self.last_state = result.state
            wait, failures = next_check(result.state, failures, interval)
            if not self._stopping.is_set():
                self._wait_for_check(wait, connected)


def run_headless():
    """供开机计划任务调用: 不开窗口、不要托盘, 只闷头把网连上。
    这样机器重启后停在锁屏界面、没人登录也能自动认证。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as guard:
        try:
            guard.bind(("127.0.0.1", SINGLE_PORT + 1))
            guard.listen(1)
        except OSError:
            return
        _run_headless_loop()


def _run_headless_loop():
    import time as _t

    logdir = os.path.join(_base_dir(), "logs")
    try:
        os.makedirs(logdir, exist_ok=True)
    except Exception:
        pass
    logfile = os.path.join(logdir, "auto.log")

    def _log(msg):
        line = "%s  %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        try:
            if os.path.exists(logfile) and os.path.getsize(logfile) > 512 * 1024:
                open(logfile, "w", encoding="utf-8").close()
            with open(logfile, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    _log("headless 启动")
    failures = 0
    while True:
        cfg = cfgmod.load()
        interval = max(1, int(cfg.get("interval_minutes", 3)))
        result = (check_configured_connection(cfg) if cfg.get("username") and cfg.get("password")
                  else core.Connection("idle", "尚未填写账号密码"))
        wait, failures = next_check(result.state, failures, interval)
        if result.state == "idle":
            wait = 30
        _log("%s · %d 秒后检查" % (result.message, wait))
        _wait_or_recheck(_t.sleep, wait, result.state in ("online", "reachable"))


# ================================================================ 入口
def _listen_show_requests(lock, app):
    """监听单实例端口: 用户再次双击程序时, 把已在托盘里的窗口亮出来。"""
    def loop():
        while True:
            try:
                conn, _ = lock.accept()
                try:
                    conn.settimeout(2)
                    data = conn.recv(32)
                    if data == b"show":
                        app.out.put(("show", None))
                except OSError:
                    continue
                finally:
                    conn.close()
            except Exception:
                break
    threading.Thread(target=loop, daemon=True).start()


def single_instance(minimized):
    lock = acquire_single_instance()
    if lock is None and not minimized:
        try:
            with socket.create_connection(("127.0.0.1", SINGLE_PORT), timeout=2) as conn:
                conn.sendall(b"show")
        except OSError:
            pass
    return lock
