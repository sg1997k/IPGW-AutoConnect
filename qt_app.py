"""macOS 菜单栏和 Linux 系统托盘。界面只在 Qt 主线程中更新。"""
from datetime import datetime
import math
from pathlib import Path
import queue
import signal
import sys
import threading
import time

from PySide6.QtCore import QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QActionGroup, QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFrame, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
                               QPushButton, QSpinBox, QSystemTrayIcon, QToolButton,
                               QVBoxLayout, QWidget)

import config
import sso_core
import update_check
from app_version import NAME, VERSION
from desktop_core import Monitor, UPDATE_PERIOD, _listen_show_requests, single_instance
from net_control import Network, State
from network_log import NetworkLog
from desktop_core import RECONNECT_QUESTION
from net_relay import LABELS

ASSETS = Path(__file__).resolve().parent / "assets"
STATUS = {"online": "已认证在线", "offline": "已掉线", "unknown": "待确认", "idle": "待配置",
          "pending": "待确认", "other": "其他账号在线", "reachable": "网络可用", "failed": "认证失败"}
STYLE = """
QWidget { color: #16222F; font-size: 14px; }
QWidget#home { background: #F3F6FA; }
QFrame#header { background: #00539C; }
QLabel#heading { font-weight: bold; font-size: 20px; color: white; }
QFrame#card { border: 1px solid #DDE5F0; background: white; border-radius: 12px; }
QLineEdit, QSpinBox, QComboBox { padding: 6px 10px; min-height: 22px;
  border: 1px solid #D3DEEB; border-radius: 7px; background: #FBFCFE; }
QLineEdit:focus, QSpinBox:focus { border-color: #287DBE; }
QPushButton { min-height: 36px; border: 1px solid #DBE5F1; background: white;
  border-radius: 8px; padding: 0 12px; font-weight: 600; }
QPushButton:hover { background: #E3F1FD; }
QPushButton#mode { border: none; background: #EDF3F9; padding: 0 6px; }
QPushButton#mode:hover { background: #D9E9FA; }
QPushButton#mode:checked { background: #B6D9FB; color: #003F78; }
QPushButton#primary { background: #00539C; color: white; border: none; }
QPushButton#primary:hover { background: #003F78; }
QPushButton#danger { color: #AD3429; }
QPushButton:disabled { color: #708295; }
QToolButton#more { color: white; border: none; font-weight: bold; font-size: 20px; }
QToolButton::menu-indicator { image: none; }
QPlainTextEdit { font-size: 12px; color: #526780; background: white; border: none; }
QLabel#detail { color: #627994; font-size: 12px; }
QMenu { background: white; color: #16222F; }
QMenu::item:selected { background: #D9E9FA; }
"""


def row(parent, *widgets):
    layout = QHBoxLayout()
    layout.setSpacing(9)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    parent.addLayout(layout)
    return layout


def button(text, callback, kind=""):
    widget = QPushButton(text)
    widget.setObjectName(kind)
    widget.clicked.connect(lambda: callback())
    return widget


def card(parent, stretch=0):
    box = QFrame()
    box.setObjectName("card")
    layout = QVBoxLayout(box)
    layout.setContentsMargins(16, 13, 16, 13)
    layout.setSpacing(10)
    parent.addWidget(box, stretch)
    return layout


class Window(QWidget):
    def __init__(self, *, preview=False):
        super().__init__()
        self.preview = preview
        self.cfg = {} if preview else config.load()
        self.out = queue.Queue()
        diagnostics = None if preview else NetworkLog(config.BASE_DIR)
        self.net = Network(self.out, diagnostics)
        self.monitor = Monitor(self.out, diagnostics)
        self.state = State("smart")
        self.busy = self.closing = self.checking = self.manual = False
        self.last_check = None if preview else config.update_value("LastUpdateCheck")
        self.notified = None if preview else config.update_value("NotifiedVersion")
        self.setObjectName("home")
        self.setWindowTitle(f"{NAME} {VERSION}")
        self.setStyleSheet(STYLE)
        self.resize(458, 566)
        self._layout()
        self._menu()
        self.display(self.state)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        if not preview:
            self.timer.start(200)
            self.net.request("smart")
            self.net.start()
            self.monitor.start()
            QTimer.singleShot(30000, self.auto_check)

    def _layout(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        header = QFrame()
        header.setObjectName("header")
        bar = QHBoxLayout(header)
        bar.setContentsMargins(18, 14, 18, 14)
        for name in ("logo_neu.png", "logo_sapi.png"):
            pixmap = QPixmap(str(ASSETS / name))
            if not pixmap.isNull():
                image = QLabel()
                image.setPixmap(pixmap.scaled(QSize(36, 36), Qt.KeepAspectRatio, Qt.SmoothTransformation))
                bar.addWidget(image)
        title = QLabel("校园网")
        title.setObjectName("heading")
        bar.addWidget(title, 1)
        self.more = QToolButton()
        self.more.setObjectName("more")
        self.more.setText("···")
        self.more.setAccessibleName("菜单")
        self.more.setPopupMode(QToolButton.InstantPopup)
        bar.addWidget(self.more)
        outer.addWidget(header)
        body = QVBoxLayout()
        outer.addLayout(body, 1)
        body.setContentsMargins(16, 14, 16, 16)
        body.setSpacing(10)
        modes = card(body)
        self.buttons = {k: button(label, lambda m=k: self.select(m), "mode") for k, label in LABELS.items()}
        strip = row(modes, *self.buttons.values())
        for index, widget in enumerate(self.buttons.values()):
            widget.setCheckable(True)
            strip.setStretch(index, 1)
        self.keep = button("保留", lambda: self.select("keep"), "primary")
        modes.addWidget(self.keep)

        fields = card(body)
        self.username = QLineEdit(self.cfg.get("username", ""))
        self.username.setPlaceholderText("学号 / 工号")
        self.password = QLineEdit(self.cfg.get("password", ""))
        self.password.setEchoMode(QLineEdit.Password)
        self.password.returnPressed.connect(self.save)
        row(fields, QLabel("账号"), self.username)
        row(fields, QLabel("密码"), self.password)

        settings = card(body)
        self.interval = QSpinBox()
        self.interval.setRange(1, min(2147483647, config.MAX_INTERVAL_MINUTES))
        self.interval.setValue(self.cfg.get("interval_minutes", 3))
        self.units = QComboBox()
        self.units.addItems(["分钟", "小时"])
        self.units.currentIndexChanged.connect(self.convert_interval)
        row(settings, QLabel("检查间隔"), None, self.interval, self.units)
        self.startup = QCheckBox("登录后自动联网")
        self.startup.setChecked(False if self.preview else config.task_exists())
        self.startup.clicked.connect(self.toggle_startup)
        settings.addWidget(self.startup)
        info = card(body, 1)
        self.status = QLabel("待检测")
        self.detail = QLabel()
        self.detail.setObjectName("detail")
        self.detail.setWordWrap(True)
        self.detail.setMinimumWidth(120)
        self.detail.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row(info, self.status, self.detail).setStretch(1, 1)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(240)
        self.logs.setMinimumHeight(48)
        info.addWidget(self.logs, 1)
        actions = row(body, button("保存设置", self.save, "primary"),
                      button("立即重连", self.reconnect_now), button("注销", self.logout, "danger"))
        for index in range(3):
            actions.setStretch(index, 1)

    def _menu(self):
        menu = QMenu(self)
        menu.addAction("打开校园网", self.reopen)
        self.group = QActionGroup(self)
        self.choices = {}
        modes = menu.addMenu("网络模式")
        for mode, label in LABELS.items():
            action = modes.addAction(label)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, m=mode: self.select(m))
            self.group.addAction(action)
            self.choices[mode] = action
        menu.addAction("立即重连", lambda: self.reconnect_now(save=False))
        menu.addSeparator()
        self.updates = menu.addAction("检查更新", lambda: self.check(True))
        menu.addAction("退出", self.quit)
        self.more.setMenu(menu)
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.activate)
        if not self.preview:
            self.tray.show()

    def activate(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.reopen()

    def reopen(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def log(self, text):
        if text:
            self.logs.appendPlainText(datetime.now().strftime("%H:%M:%S  ") + text)

    def notify(self, title, message):
        if self.tray.isSystemTrayAvailable() and self.tray.supportsMessages():
            self.tray.showMessage(title, message)
        else:
            self.log(f"{title}  {message}")

    def convert_interval(self, unit):
        minutes = self.interval.value() * (1 if unit else 60)
        factor = 60 if unit else 1
        self.interval.setMaximum(min(2147483647, config.MAX_INTERVAL_MINUTES // factor))
        self.interval.setValue(max(1, math.ceil(minutes / factor)))

    def toggle_startup(self, on):
        ok, msg = config.task_install() if on else config.task_remove()
        self.startup.setChecked(config.task_exists())
        if not ok:
            self.log("登录启动设置失败，请检查目录权限。")

    def save(self, *, wake=True):
        minutes = self.interval.value() * (60 if self.units.currentIndex() else 1)
        cfg = dict(self.cfg, username=self.username.text().strip(), password=self.password.text(),
                   interval_minutes=minutes, autostart=self.startup.isChecked())
        try:
            config.save(cfg)
        except OSError:
            self.log("保存失败，请检查配置目录权限和磁盘空间。")
            return
        self.cfg = cfg
        self.log("设置已保存")
        if wake:
            self.monitor.trigger()
        return True

    def reconnect_now(self, *, save=True):
        if self.busy or self.closing or (save and not self.save(wake=False)):
            return
        if self.monitor.offer_smart():
            self.reopen()
            if QMessageBox.question(self, NAME, RECONNECT_QUESTION, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) == QMessageBox.Yes:
                self.select("smart")
                return
        self.monitor.trigger()

    def logout(self):
        if QMessageBox.question(self, NAME, "确定断开当前校园网连接？后台守护仍会尝试重连。") != QMessageBox.Yes:
            return

        def work():
            try:
                ok = sso_core.logout(self.cfg.get("ac_id", 1)).get("error") == "ok"
            except Exception:
                ok = False
            if ok:
                self.out.put(("offline", {}))
            self.out.put(("log", "已注销" if ok else "网关未确认注销，请检查连接。"))
        threading.Thread(target=work, daemon=True).start()

    def select(self, mode):
        self.refresh_buttons()
        if self.closing or self.busy or mode == self.state.mode:
            return
        if mode in ("v4", "v6"):
            self.reopen()
            other = "IPv4" if mode == "v6" else "IPv6"
            question = (f"启用后将限制整机的非回环 {other} 流量。远控、认证和 DNS 可能中断。"
                        "\n\n需要管理员授权。倒计时内未点「保留」将恢复智能选择。")
            if QMessageBox.question(self, NAME, question, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) != QMessageBox.Yes:
                return
        self.busy = True
        self.refresh_buttons()
        self.net.request(mode)

    def refresh_buttons(self):
        for mode, widget in self.buttons.items():
            widget.setChecked(self.state.mode == mode)
            widget.setEnabled(not self.busy)
            self.choices[mode].setChecked(widget.isChecked())
        self.group.setEnabled(not self.busy)
        self.keep.setVisible(bool(self.state.deadline and not self.busy))

    def display(self, state):
        self.state = state
        self.monitor.set_mode(state.mode)
        self.busy = False
        self.refresh_buttons()
        self.tray.setToolTip(f"{NAME} · {LABELS.get(state.mode, '校园网守护')}")
        self.log(state.message)
        if state.message and state.mode != "smart" and not self.isVisible():
            self.notify("网络模式", state.message)

    def auto_check(self):
        if self.closing:
            return
        if not isinstance(self.last_check, int) or not 0 <= time.time() - self.last_check < UPDATE_PERIOD:
            self.check(False)
        QTimer.singleShot(3600000, self.auto_check)

    def check(self, manual):
        self.manual |= manual
        self.updates.setEnabled(not self.manual)
        if self.checking or self.closing:
            return
        self.checking = True
        self.last_check = int(time.time())
        config.remember_update("LastUpdateCheck", self.last_check)

        def worker():
            try:
                result = update_check.fetch_latest()
            except update_check.UpdateError as ex:
                result = str(ex)
            except Exception:
                result = "无法读取版本信息，请稍后重试。"
            self.out.put(("release", result))
        threading.Thread(target=worker, daemon=True).start()

    def checked(self, result):
        manual = self.manual
        self.manual = self.checking = False
        self.updates.setEnabled(True)
        if self.closing:
            return
        if isinstance(result, str):
            if manual:
                QMessageBox.warning(self, "检查更新", result)
        elif not result.is_newer(VERSION):
            if manual:
                QMessageBox.information(self, "检查更新", f"当前已是最新版本 {VERSION}。")
        elif manual or self.notified != result.version:
            self.notified = result.version
            config.remember_update("NotifiedVersion", result.version)
            if not manual:
                self.notify("发现新版本 " + result.version, "在菜单中选择「检查更新」查看详情。")
            elif QMessageBox.question(self, "检查更新", f"发现新版本 {result.version}，打开 GitHub 发布页？") == QMessageBox.Yes:
                if not QDesktopServices.openUrl(QUrl(result.url)):
                    QMessageBox.warning(self, NAME, f"无法打开浏览器。\n{result.url}")

    def show_status(self, kind, data):
        color = "#148556" if kind == "online" else "#AD3429" if kind in ("failed", "offline") else "#956519"
        self.status.setStyleSheet(f"color: {color}; font-weight: bold;")
        self.status.setText(STATUS[kind])
        details = []
        if kind == "online" and isinstance(data, dict):
            try:
                details.append("上线 " + datetime.fromtimestamp(int(data["add_time"])).strftime("%m-%d %H:%M"))
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                pass
            if str(data.get("online_device_total", "")).isdigit():
                details.append(f"设备 {data['online_device_total']}")
            try:
                details.append(f"余 {int(data['remain_bytes']) / 1024**3:.2f} GiB")
            except (KeyError, ValueError, TypeError, OverflowError):
                pass
        self.detail.setText(data if isinstance(data, str) else " · ".join(details))

    def poll(self):
        if self.state.deadline:
            left = max(0, math.ceil(self.state.deadline - time.monotonic()))
            self.keep.setEnabled(left > 0)
            self.keep.setText(f"保留  {left} 秒")
        while True:
            try:
                key, data = self.out.get_nowait()
            except queue.Empty:
                break
            if key == "net_closed":
                if self.closing:
                    self.tray.hide()
                    QApplication.quit()
                    return
                self.display(State(message="网络模式服务已停止"))
            elif self.closing:
                continue
            elif key == "show":
                self.reopen()
            elif key == "network":
                self.display(data)
            elif key == "traffic" and self.state.mode:
                total = sum(data.values()) / 1024 ** 2
                self.tray.setToolTip(f"{NAME} · {LABELS[self.state.mode]} · {total:.1f} MiB")
            elif key == "release":
                self.checked(data)
            elif key == "log":
                self.log(data)
            elif key == "notify":
                self.notify(*data)
            elif key in STATUS:
                self.show_status(key, data)

    def closeEvent(self, event):
        event.ignore()
        if self.tray.isSystemTrayAvailable():
            self.hide()
        else:
            self.quit()

    def quit(self):
        if self.closing:
            return
        self.closing = True
        self.setEnabled(False)
        self.monitor.stop()
        if self.net.is_alive():
            self.net.request("quit")
        else:
            self.out.put(("net_closed", None))


def main(args):
    preview = "--self-test" in args
    minimized = "--minimized" in args
    lock = None if preview else single_instance(minimized)
    if not preview and not lock:
        return
    app = QApplication([sys.argv[0]])
    app.setApplicationName(NAME)
    app.setApplicationVersion(VERSION)
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    app.setWindowIcon(QIcon(str(ASSETS / "logo_neu.png")))
    window = Window(preview=preview)
    if preview:
        window.show()
        app.processEvents()
        if app.windowIcon().isNull() or not window.buttons["smart"].isChecked():
            return 2
        window.out.put(("online", {"online_device_total": 2, "remain_bytes": 1024**3}))
        window.poll()
        if "1.00 GiB" not in window.detail.text() or window.keep.isVisible():
            return 3
        window.hide()
        return 0
    _listen_show_requests(lock, window)
    if not (minimized and window.cfg.get("username") and window.tray.isSystemTrayAvailable()):
        window.show()
    signal.signal(signal.SIGTERM, lambda *_: window.quit())
    signal.signal(signal.SIGINT, lambda *_: window.quit())
    try:
        return app.exec()
    finally:
        window.quit()
        if window.net.is_alive():
            window.net.join(timeout=12)
        lock.close()
