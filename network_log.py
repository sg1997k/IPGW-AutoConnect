"""本地网络诊断。只接受预定义状态码，不接收地址、异常文本或配置内容。"""
from datetime import datetime
import os
from pathlib import Path
import threading

_VALUES = {
    "模式": {"smart", "v4", "v6", "off"},
    "隧道": {"v4", "v6", "dual", "none", "split", "unknown"},
    "策略": {"direct", "tunnel", "chain", "yield", "paired-v4", "paired-v6", "off"},
    "事件": {"start", "mode", "route", "manual", "unhealthy", "recovered",
             "proxy-change", "yield", "guard-warning", "stop", "error", "keep"},
    "认证": {"idle", "online", "reachable", "other", "failed", "pending", "unknown", "restored"},
    "查询": {"physical"},
    "网关": {"ok", "other", "dns", "timeout", "blocked", "unreachable", "refused", "reset",
             "invalid", "certificate", "network", "offline", "unknown", "busy"},
}


class NetworkLog:
    def __init__(self, base):
        self.path = Path(base) / "logs" / "network.log"
        self.lock = threading.Lock()
        self.last = {}

    def __call__(self, **fields):
        items = [f"{k}={v}" for k, v in fields.items() if k in _VALUES and v in _VALUES[k]]
        if not items:
            return
        key = "认证" if "认证" in fields else "网络"
        line = " ".join(items)
        with self.lock:
            if self.last.get(key) == line:
                return
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if self.path.is_symlink():
                    return
                if self.path.exists() and self.path.stat().st_size >= 256 * 1024:
                    self.path.replace(self.path.with_suffix(".log.1"))
                fd = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY |
                             getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as stream:
                    stream.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
                self.last[key] = line
            except OSError:
                pass  # 只读安装目录不影响联网。
