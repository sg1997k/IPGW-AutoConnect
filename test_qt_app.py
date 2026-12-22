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

    def test_stable_update_does_not_open_browser_without_permission(self):
        w = self.window
        release = qt.update_check.Release("9.0.0", "https://github.com/sg1997k/IPGW-AutoConnect/releases")
        with patch.object(qt.config, "remember_update"), patch.object(w, "notify") as notify, \
             patch.object(qt.QDesktopServices, "openUrl") as launch, \
             patch.object(qt.QMessageBox, "question", return_value=qt.QMessageBox.No):
            w.checked(release)
            w.checked(release)
            notify.assert_called_once()
            w.manual = True
            w.checked(release)
            launch.assert_not_called()
