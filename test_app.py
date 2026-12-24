import unittest
import queue
import sys

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")
from unittest.mock import Mock, patch

import windows_app as app
import config


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.view = Mock(cfg=dict(config.DEFAULT), _unit_cache="分钟")
        self.view.ent_user.get.return_value = " test "
        self.view.ent_pass.get.return_value = "test-only"

    @patch.object(config, "save")
    def test_invalid_interval_does_not_overwrite(self, save):
        for text in ("nan", "inf", "0", "a", "-1", "1e200"):
            self.view.ent_interval.get.return_value = text
            app.App.save_settings(self.view)
        save.assert_not_called()
        self.view.monitor.trigger.assert_not_called()

    @patch.object(config, "save", side_effect=PermissionError)
    def test_failed_save_does_not_mutate_or_reconnect(self, save):
        self.view.ent_interval.get.return_value = "10"
        app.App.save_settings(self.view)
        self.assertEqual(self.view.cfg, config.DEFAULT)
        self.view.monitor.trigger.assert_not_called()

    @patch.object(config, "save")
    def test_round_trip_hours_avoids_losing_minute(self, save):
        self.view._unit_cache = "小时"
        self.view.ent_interval.get.return_value = "0.083333333"
        app.App.save_settings(self.view)
        self.assertEqual(self.view.cfg["interval_minutes"], 5)
        self.assertEqual(self.view.cfg["username"], "test")
        self.view.monitor.trigger.assert_called_once()

    @patch.object(app.core, "logout", return_value={"error": "request_failed"})
    def test_failed_logout_does_not_report_offline(self, logout):
        app.App._logout_worker(self.view)
        self.assertEqual(self.view.out.put.call_args.args[0][0], "log")
        self.view.monitor.trigger.assert_not_called()

    @patch.object(app.core, "logout", return_value={"error": "ok"})
    def test_logout_rechecks_internet_before_reporting_offline(self, logout):
        app.App._logout_worker(self.view)
        self.assertEqual(self.view.out.put.call_count, 1)
        self.assertEqual(self.view.out.put.call_args.args[0][0], "log")
        self.view.monitor.trigger.assert_called_once()

    def test_quitting_restores_network_before_destroy(self):
        self.view.closing = False
        app.App.quit(self.view)
        self.view.monitor.stop.assert_called_once()
        self.view.net.request.assert_called_once_with("quit")
        self.view.root.destroy.assert_not_called()

    def test_declined_force_does_not_highlight_unapplied_mode(self):
        self.view.net_busy = self.view.closing = False
        self.view.net_state = app.State("smart")
        self.view._confirm.return_value = False
        app.App._set_mode(self.view, "v6")
        self.view.mode_choice.set.assert_called_once_with("智能选择")
        self.view.net.request.assert_not_called()

    @patch.object(app.messagebox, "askyesno")
    def test_reconnect_needs_consent_to_leave_ipv6(self, ask):
        self.view.net_busy = self.view.closing = False
        self.view.monitor.offer_smart.return_value = True
        ask.return_value = False
        app.App.reconnect_now(self.view, save=False)
        self.view._set_mode.assert_not_called()
        self.view.monitor.trigger.assert_called_once()
        ask.return_value = True
        app.App.reconnect_now(self.view, save=False)
        self.view._set_mode.assert_called_once_with("smart")
        self.view.monitor.trigger.assert_called_once()


class TestStatus(unittest.TestCase):
    def setUp(self):
        self.view = app.App.__new__(app.App)
        self.view.net_state = app.State("smart")
        self.view.out = queue.Queue()
        for field in ("root", "lbl_status", "lbl_detail", "badge", "icon"):
            setattr(self.view, field, Mock())

    def show(self, event, data, title, color, icon):
        view = self.view
        view.out.put((event, data))
        view.out.put(("traffic", {"v6": 2048}))
        view._poll()
        view.lbl_status.configure.assert_called_with(text="● " + title, text_color=color)
        view.badge.configure.assert_called_with(text=" " + title + " ", fg_color=color)
        self.assertIs(view.icon.icon, icon)
        self.assertIn(title, view.icon.title)
        self.assertIn("智能选择", view.icon.title)
        return view.lbl_detail.configure.call_args.kwargs["text"]

    def test_stale_details_cleared_on_reachable_or_empty_online(self):
        for kind, data in (("reachable", "互联网可用，校园网认证状态待确认"), ("online", {})):
            text = self.show("online", {"remain_bytes": 1024**3}, "已联网", app.OK, app.ICON_ON)
            self.assertIn("1.00 GiB", text)
            self.assertEqual(self.show(kind, data, "已联网", app.OK, app.ICON_ON), "")

    def test_invalid_gateway_fields_keep_ui_alive(self):
        data = {"remain_bytes": "NaN", "add_time": "invalid"}
        self.assertEqual(self.show("online", data, "已联网", app.OK, app.ICON_ON), "")

    def test_reconnect_offline_and_recovery(self):
        for kind in ("pending", "reconnecting"):
            self.assertEqual(self.show(kind, "", "正在重连", app.WARN, app.ICON_WARN), "")
        for kind in ("failed", "offline", "other", "unknown"):
            self.show(kind, "", "未联网", app.BAD, app.ICON_OFF)
        self.show("online", {}, "已联网", app.OK, app.ICON_ON)


@patch.object(app, "_remember_update")
@patch.object(app, "messagebox")
class TestUpdateUI(unittest.TestCase):
    def setUp(self):
        self.view = Mock(closing=False, checking_update=False, manual_update=False,
                         last_update=None, notified_version=None)
        self.new = app.update_check.Release("9.0.0", "https://github.com/sg1997k/IPGW-AutoConnect/releases/tag/v9.0.0")

    def test_automatic_check_rate_limit_survives_restart(self, box, remember):
        with patch.object(app.time, "time", return_value=100000):
            self.view.last_update = 99999
            app.App._auto_update(self.view)
            self.view._check_update.assert_not_called()
            self.view.last_update = 100000 - app.UPDATE_PERIOD
            app.App._auto_update(self.view)
            self.view._check_update.assert_called_once_with(manual=False)

    def test_auto_silent_except_once_per_new_version(self, box, remember):
        app.App._update_result(self.view, "暂时不可用")
        app.App._update_result(self.view, app.update_check.Release(app.APP_VER, ""))
        self.view._notify.assert_not_called()
        app.App._update_result(self.view, self.new)
        app.App._update_result(self.view, self.new)
        self.view.update_button.configure.assert_called_with(text="新版 9.0.0", state="normal")
        app.App._update_result(self.view, "暂时不可用")
        self.view.update_button.configure.assert_called_with(text="新版 9.0.0", state="normal")
        self.view._notify.assert_called_once()
        remember.assert_called_once_with("NotifiedVersion", self.new.version)
        self.assertEqual(box.mock_calls, [])

    def test_manual_results_and_browser_only_on_confirmation(self, box, remember):
        with patch.object(app.os, "startfile") as browser:
            self.view.manual_update = True
            app.App._update_result(self.view, "暂时不可用")
            box.showwarning.assert_called_once()
            self.view.manual_update = True
            app.App._update_result(self.view, app.update_check.Release(app.APP_VER, ""))
            box.showinfo.assert_called_once()
            self.view.manual_update = True
            box.askyesno.return_value = False
            app.App._update_result(self.view, self.new)
            browser.assert_not_called()
            self.view.manual_update = True
            box.askyesno.return_value = True
            app.App._update_result(self.view, self.new)
            browser.assert_called_once_with(self.new.url)

    def test_manual_and_auto_share_one_request(self, box, remember):
        with patch.object(app.threading, "Thread") as thread:
            app.App._check_update(self.view, manual=False)
            self.view.update_button.configure.assert_called_with(text="检查中…", state="normal")
            app.App._check_update(self.view)
            self.view.update_button.configure.assert_called_with(text="检查中…", state="disabled")
            thread.return_value.start.assert_called_once()
            self.assertTrue(self.view.manual_update)
            with patch.object(app.update_check, "fetch_latest", return_value=self.new):
                thread.call_args.kwargs["target"]()
            self.view.out.put.assert_called_once_with(("update_result", self.new))

    def test_header_button_starts_manual_check_and_remembers_new_release(self, box, remember):
        self.view.notified_version = self.new.version
        self.view.connection_label = "待检测"
        with patch.object(app, "ctk") as widgets, patch.object(app, "load_brand"), patch.object(app, "load_lab_logo"):
            app.App._build_header(self.view)
            args = widgets.CTkButton.call_args.kwargs
            self.assertEqual(args["text"], "新版 9.0.0")
            args["command"]()
            self.view._check_update.assert_called_once_with()
        app.App._update_result(self.view, app.update_check.Release(app.APP_VER, ""))
        self.view.update_button.configure.assert_called_with(text="检查更新", state="normal")
        remember.assert_called_once_with("NotifiedVersion", "")

    def test_quit_suppresses_late_results(self, box, remember):
        self.view.closing = True
        self.view.manual_update = True
        app.App._update_result(self.view, self.new)
        self.assertEqual(box.mock_calls, [])
        remember.assert_not_called()


if __name__ == "__main__":
    unittest.main()
