#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置、版本检查记录与当前平台的自启动设置。"""

import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import threading

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import winreg


def _xdg_home() -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    return root if root.is_absolute() else Path.home() / ".config"


def _base_dir() -> Path:
    if IS_WINDOWS:
        # Windows 的 SYSTEM 计划任务与桌面程序共用同一份配置。
        return Path(sys.executable if getattr(sys, "frozen", False) else __file__).absolute().parent
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/IPGW-AutoConnect"
    return _xdg_home() / "ipgw-autoconnect"


BASE_DIR = str(_base_dir())
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
UPDATE_KEY = r"Software\IPGW-AutoConnect"
UPDATE_PATH = os.path.join(BASE_DIR, "update.json")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "IPGW-AutoConnect"

MAX_INTERVAL_MINUTES = int(threading.TIMEOUT_MAX // 60)

DEFAULT = {
    "username": "",
    "password": "",
    "ac_id": 1,
    "interval_minutes": 3,
    "autostart": True,
    "minimize_to_tray": True,
}


def _normalize(data) -> dict:
    cfg = dict(DEFAULT)
    if not isinstance(data, dict):
        return cfg
    for key, default in DEFAULT.items():
        value = data.get(key)
        if type(default) is int:
            # 兼容旧配置中的数字字符串, 但不把 JSON 布尔值当作整数。
            if type(value) not in (int, str, float):
                continue
            try:
                value = int(value)
            except (ValueError, OverflowError):
                continue
            if value < 1 or (key == "interval_minutes" and value > MAX_INTERVAL_MINUTES):
                continue
        if type(value) is type(default):
            cfg[key] = value
    return cfg


def load() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            return _normalize(json.load(f))
    except (OSError, ValueError, RecursionError):
        return dict(DEFAULT)


def save(cfg: dict) -> None:
    if not isinstance(cfg, dict):
        raise TypeError("Expected a configuration dictionary")
    _write_json(CONFIG_PATH, _normalize(cfg))


def _write_json(path, data):
    _atomic_write(Path(path), json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def _atomic_write(path: Path, data: bytes):
    # 仅在写入时创建目录。NamedTemporaryFile 在 Unix 上以 0600 创建文件。
    if not IS_WINDOWS:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.stem}-",
                                    suffix=".tmp", delete=False)
    try:
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
    except BaseException:
        try:
            os.unlink(f.name)
        except OSError:
            pass
        raise


def _update_state() -> dict:
    try:
        with open(UPDATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def update_value(name):
    if not IS_WINDOWS:
        return _update_state().get(name)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UPDATE_KEY) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def remember_update(name, value):
    try:
        if not IS_WINDOWS:
            data = _update_state()
            data[name] = value
            _write_json(UPDATE_PATH, data)
            return
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UPDATE_KEY, 0, winreg.KEY_SET_VALUE) as key:
            kind = winreg.REG_QWORD if isinstance(value, int) else winreg.REG_SZ
            winreg.SetValueEx(key, name, 0, kind, value)
    except (OSError, ValueError, RecursionError):
        pass  # 记录失败不影响检查。


_AGENT_LABEL = "org.ipgw.autoconnect"


def _startup_path() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/LaunchAgents" / (_AGENT_LABEL + ".plist")
    return _xdg_home() / "autostart/ipgw-autoconnect.desktop"


def _desktop_arg(arg: str) -> str:
    # Exec 先解析桌面文件转义，再解析双引号内的转义。%% 表示字面百分号。
    if any(c in arg for c in "\r\n\0"):
        raise ValueError("启动路径中包含换行符或空字符")
    escaped = "".join(("\\" if c in '\\"$`' else "") + c for c in arg)
    return '"' + escaped.replace("\\", "\\\\").replace("%", "%%") + '"'


def _startup_data() -> bytes:
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args.append(str(Path(__file__).absolute().with_name("app.py")))
    args.append("--minimized")
    if sys.platform == "darwin":
        return plistlib.dumps({"Label": _AGENT_LABEL, "ProgramArguments": args, "RunAtLoad": True})
    command = " ".join(map(_desktop_arg, args))
    return ("[Desktop Entry]\nType=Application\nName=IPGW-AutoConnect\n"
            f"Exec={command}\nTerminal=false\n").encode("utf-8")


# ------------------------------------------------------------------ 开机自启
def _launcher_command() -> str:
    """构造登录后启动托盘的命令行。带 --minimized, 开机只进托盘不弹窗。"""
    if getattr(sys, "frozen", False):
        return '"%s" --minimized' % sys.executable
    script = os.path.join(BASE_DIR, "app.py")
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    return '"%s" "%s" --minimized' % (pyw, script)


def autostart_enabled() -> bool:
    if not IS_WINDOWS:
        return task_exists()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
        return True
    except OSError:
        return False


def autostart_enable() -> bool:
    if not IS_WINDOWS:
        return task_install()[0]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                            0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, _launcher_command())
        return True
    except OSError:
        return False


def autostart_disable() -> bool:
    if not IS_WINDOWS:
        return task_remove()[0]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                            0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_NAME)
        return True
    except OSError:
        return False


def autostart_set(enabled: bool) -> bool:
    return autostart_enable() if enabled else autostart_disable()


# ------------------------------------------------------------------ 开机联网(免登录)
# 注册表 Run 键只在用户登录后才触发, 机器重启停在锁屏时不会联网。
# 用计划任务 + SYSTEM 身份才能在开机瞬间、任何用户登录前就把认证做掉。
# 创建这类任务需要管理员权限, 由界面触发 UAC 提权。
TASK_NAME = "IPGW-AutoConnect-AutoLogin"


def _run(args: list) -> tuple:
    """执行外部命令, 返回 (退出码, 输出文本)。"""
    import subprocess
    try:
        r = subprocess.run(args, capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        raw = (r.stdout or b"") + (r.stderr or b"")
        try:
            text = raw.decode("gbk", "ignore")
        except Exception:
            text = raw.decode("utf-8", "ignore")
        return r.returncode, text.strip()
    except Exception as ex:
        return -1, repr(ex)


def _task_command() -> str:
    """计划任务要执行的命令行: 同一程序以 --headless 方式跑。"""
    if getattr(sys, "frozen", False):
        return '"%s" --headless' % sys.executable
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    return '"%s" "%s" --headless' % (pyw, os.path.join(BASE_DIR, "app.py"))


def task_exists() -> bool:
    """判断自启动项是否已创建。

    Windows 上踩过两次坑, 最终改用文件系统判断:
    · `schtasks /query` 和 `Get-ScheduledTask` 在普通权限下读不到 SYSTEM 任务的
      ACL, 会返回"拒绝访问"/空结果, 于是被误判成"任务不存在", 界面开关莫名其妙弹回去。
    · 但任务文件本身是实体存在的。os.stat 能区分:
        拒绝访问(PermissionError) -> 文件在, 只是无权读 -> 任务存在
        文件不存在(FileNotFoundError) -> 任务确实没有
    这比调计划任务模块快得多(毫秒级), 也不会拖慢启动。
    """
    if not IS_WINDOWS:
        return _startup_path().is_file()
    root = os.environ.get("SystemRoot", r"C:\Windows")
    path = os.path.join(root, "System32", "Tasks", TASK_NAME)
    try:
        os.stat(path)
        return True
    except PermissionError:
        return True          # 存在但无权读
    except FileNotFoundError:
        return False
    except Exception:
        # 兜底: 退回计划任务模块
        ps = ("$t = Get-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue; "
              "if ($t) { 'TASK_YES' } else { 'TASK_NO' }" % TASK_NAME)
        _, out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])
        return "TASK_YES" in out


def task_install() -> tuple:
    """创建登录启动项或 Windows 开机任务(SYSTEM 身份, 无需登录)。返回 (成功?, 说明)。

    改用计划任务模块而不是 schtasks, 因为 schtasks 的默认值有几个坑:
    · 电池供电时默认不启动(笔记本拔了电源就白搭)
    · 运行超过 3 天自动结束
    这里逐个显式打开。
    """
    if not IS_WINDOWS:
        try:
            _atomic_write(_startup_path(), _startup_data())
            return True, "ok"
        except (OSError, ValueError) as exc:
            return False, str(exc)
    if getattr(sys, "frozen", False):
        exe, wd, arg = sys.executable, os.path.dirname(sys.executable), "--headless"
    else:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else sys.executable
        wd = BASE_DIR
        arg = '"%s" --headless' % os.path.join(BASE_DIR, "app.py")

    # 注意: 必须 try/catch + 事后验证。PowerShell 遇到非终止错误默认继续往后跑,
    # 原来的写法在"拒绝访问"时依然会输出成功标记, 导致上层误以为建成了。
    ps = (
        "$ErrorActionPreference='Stop'; "
        "try { "
        "$a = New-ScheduledTaskAction -Execute '%s' -Argument '%s' -WorkingDirectory '%s'; "
        "$t = New-ScheduledTaskTrigger -AtStartup; "
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable "
        "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); "
        "$p = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest; "
        "Register-ScheduledTask -TaskName '%s' -Action $a -Trigger $t -Settings $s "
        "-Principal $p -Force | Out-Null; "
        "if (Get-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue) { 'TASK_INSTALLED' } "
        "else { 'TASK_NOT_CREATED' } "
        "} catch { 'TASK_ERROR: ' + $_.Exception.Message }"
    ) % tuple(value.replace("'", "''") for value in (exe, arg, wd, TASK_NAME, TASK_NAME))

    code, out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])
    if code == 0 and "TASK_INSTALLED" in out.splitlines():
        return True, "ok"
    low = out.lower()
    if ("拒绝访问" in out or "access is denied" in low
            or "denied" in low or "administrator" in low):
        return False, "需要管理员权限"
    return False, (out.strip() or "创建失败")


def task_remove() -> tuple:
    if not IS_WINDOWS:
        try:
            _startup_path().unlink(missing_ok=True)
            return True, "ok"
        except OSError as exc:
            return False, str(exc)
    # 直接检查 schtasks 的退出码, 避免 PowerShell 忽略注销错误后仍输出成功。
    code, out = _run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    return code == 0, out


def task_run_now() -> tuple:
    if not IS_WINDOWS:
        return False, "自启动设置将在下次登录桌面时生效"
    code, out = _run(["schtasks", "/run", "/tn", TASK_NAME])
    return code == 0, out


def is_admin() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin(extra_arg: str) -> bool:
    """以管理员身份重新启动自己, 用于创建计划任务。"""
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        if getattr(sys, "frozen", False):
            exe, params = sys.executable, extra_arg
        else:
            exe = sys.executable
            params = '"%s" %s' % (os.path.join(BASE_DIR, "app.py"), extra_arg)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return rc > 32
    except Exception:
        return False
