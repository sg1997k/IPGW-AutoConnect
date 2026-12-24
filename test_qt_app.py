"""Exercise actual Qt widgets in memory. No login, desktop writes or firewall access."""
import os
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    import qt_app as qt
except ModuleNotFoundError as exc:
    if os.name != "nt" or exc.name != "PySide6":
        raise
    raise unittest.SkipTest("Unix Qt desktop") from exc


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt.QApplication.instance() or qt.QApplication(["test"])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.window = qt.Window(preview=True)
        self.window.show()
        self.app.processEvents()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.hide)

    def test_mode_and_confirmation(self):
        w = self.window
        self.assertTrue(w.buttons["smart"].isChecked())
        self.assertFalse(w.keep.isVisible())
        with patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.No):
            w.buttons["v4"].click()
        self.assertTrue(w.net.commands.empty())
        self.assertTrue(w.buttons["smart"].isChecked())
        with patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.Yes):
            w.buttons["v6"].click()
        self.assertEqual(w.net.commands.get_nowait(), "v6")
        w.display(qt.State("v6", deadline=time.monotonic() + 18))
        w.poll()
        self.assertTrue(w.keep.isVisible())
        w.keep.click()
        self.assertEqual(w.net.commands.get_nowait(), "keep")
        w.display(qt.State("smart"))
        self.assertFalse(w.keep.isVisible())

    def test_save_and_show_account(self):
        w = self.window
        w.username.setText("  sample  ")
        w.password.setText("temporary")
        w.units.setCurrentIndex(1)
        w.interval.setValue(2)
        with patch.object(qt.config, "save") as save, patch.object(w.monitor, "trigger") as trigger:
            w.save()
        trigger.assert_called_once()
        self.assertEqual(save.call_args.args[0]["interval_minutes"], 120)
        self.assertEqual(w.cfg["username"], "sample")
        w.out.put(("online", {"online_device_total": 3, "remain_bytes": 1024**3}))
        w.poll()
        self.assertIn("1.00 GiB", w.detail.text())
        self.assertIn("设备 3", w.detail.text())
        w.out.put(("unknown", ""))
        w.poll()
        self.assertEqual(w.detail.text(), "")

    def test_reconnect_prompts_only_in_strict_ipv6_with_gateway_issue(self):
        w = self.window
        w.display(qt.State("v6"))
        w.monitor.last_state = "unknown"
        with patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.No) as ask:
            w.reconnect_now(save=False)
            self.assertTrue(w.net.commands.empty())
            ask.return_value = qt.QMessageBox.Yes
            w.reconnect_now(save=False)
            self.assertEqual(w.net.commands.get_nowait(), "smart")
            w.display(qt.State("smart"))
            w.reconnect_now(save=False)
            self.assertEqual(ask.call_count, 2)
            self.assertTrue(w.net.commands.empty())

    def test_connection_status_and_tray(self):
        w = self.window
        w.out.put(("online", {"remain_bytes": 1024**3}))
        w.poll()
        self.assertIn("1.00 GiB", w.detail.text())
        for key, value, label, color in [
            ("reachable", "互联网可用，校园网认证状态待确认", "已联网", qt.OK),
            ("reconnecting", "", "正在重连", qt.WARN), ("pending", "", "正在重连", qt.WARN),
            ("unknown", "", "未联网", qt.BAD), ("failed", "", "未联网", qt.BAD),
            ("offline", "", "未联网", qt.BAD), ("other", "", "未联网", qt.BAD),
            ("online", {}, "已联网", qt.OK),
        ]:
            w.out.put((key, value))
            w.out.put(("traffic", {"v4": 1234}))
            w.poll()
            self.assertEqual(w.status.text(), label)
            self.assertIn(color, w.status.styleSheet())
            self.assertEqual(w.detail.text(), "")
            self.assertIn(label, w.tray.toolTip())
            self.assertEqual(w.tray.icon().cacheKey(), w.tray_icons[color].cacheKey())
            self.assertFalse(w.tray.icon().isNull())

    def test_logout_rechecks_network_without_assuming_offline(self):
        w = self.window
        w.show_status("online", {})
        with patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.Yes), \
                patch.object(qt.threading, "Thread") as thread, patch.object(w.monitor, "trigger") as trigger, \
                patch.object(qt.sso_core, "logout", return_value={"error": "ok"}):
            w.logout()
            thread.call_args.kwargs["target"]()
            trigger.assert_called_once()
            w.poll()
            self.assertEqual(w.status.text(), "已联网")

    def test_header_shares_requests_with_menu_and_preserves_available_update(self):
        w = self.window
        release = qt.update_check.Release("9.0.0", "https://github.com/sg1997k/IPGW-AutoConnect/releases")
        self.assertTrue(w.update_button.isVisible())
        self.assertEqual(w.update_button.text(), "检查更新")
        with patch.object(qt.config, "remember_update"), patch.object(qt.threading, "Thread") as thread, \
                patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.No) as ask:
            w.check(False)
            self.assertEqual(w.update_button.text(), "检查中…")
            w.update_button.click()
            self.assertFalse(w.update_button.isEnabled())
            self.assertFalse(w.updates.isEnabled())
            thread.return_value.start.assert_called_once()
            w.checked(release)
            ask.assert_called_once()
            self.assertTrue(w.update_button.isEnabled())
            self.assertTrue(w.updates.isEnabled())
            self.assertEqual(w.update_button.text(), "新版 9.0.0")
            w.checked("临时离线")
            self.assertEqual(w.update_button.text(), "新版 9.0.0")
            w.checked(qt.update_check.Release(qt.VERSION, ""))
            self.assertEqual(w.update_button.text(), "检查更新")

    def test_stable_update_does_not_open_browser_without_permission(self):
        w = self.window
        release = qt.update_check.Release("9.0.0", "https://github.com/sg1997k/IPGW-AutoConnect/releases")
        with patch.object(qt.config, "remember_update"), patch.object(w, "notify") as notify, \
             patch.object(qt.QDesktopServices, "openUrl") as launch, \
             patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.No):
            w.checked(release)
            w.checked(release)
            self.assertEqual(w.update_button.text(), "新版 9.0.0")
            notify.assert_called_once()
            w.manual = True
            w.checked(release)
            launch.assert_not_called()
