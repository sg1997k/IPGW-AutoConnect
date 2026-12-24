"""Windows 和 Qt 共用的联网状态、可见账号数据和版本提示。"""
from datetime import datetime
import re

from app_version import VERSION
from update_check import Release


OK, BAD, WARN = "#148556", "#AD3429", "#956519"
STATUS = {
    "online": ("已联网", OK),
    "reachable": ("已联网", OK),
    "reconnecting": ("正在重连", WARN),
    "pending": ("正在重连", WARN),
    "offline": ("未联网", BAD),
    "unknown": ("未联网", BAD),
    "other": ("未联网", BAD),
    "failed": ("未联网", BAD),
    "idle": ("待配置", WARN),
}


def status_detail(kind, data):
    # 每次只展示本次拿到的账号信息。连通性探测不代表查到了账号。
    if kind != "online" or not isinstance(data, dict):
        if kind in ("idle", "unknown", "failed", "other") and isinstance(data, str):
            return data
        return ""
    parts = []
    try:
        parts.append("上线 " + datetime.fromtimestamp(int(data["add_time"])).strftime("%m-%d %H:%M"))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    count = str(data.get("online_device_total", ""))
    if count.isdigit():
        parts.append("设备 " + count)
    try:
        parts.append(f"余 {int(data['remain_bytes']) / 1024**3:.2f} GiB")
    except (KeyError, ValueError, TypeError, OverflowError):
        pass
    return " · ".join(parts)


def update_label(notified_version, checking=False):
    if checking:
        return "检查中…"
    if (isinstance(notified_version, str)
            and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}", notified_version)
            and Release(notified_version, "").is_newer(VERSION)):
        return "新版 " + notified_version if len(notified_version) <= 10 else "发现新版"
    return "检查更新"
