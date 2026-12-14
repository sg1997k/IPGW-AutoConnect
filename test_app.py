import unittest
from unittest.mock import Mock, patch

import app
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

    def test_invalid_gateway_fields_keep_ui_alive(self):
        app.App._status(self.view, True, {"remain_bytes": "NaN", "add_time": "invalid"})
        self.view.downloads.set_balance.assert_called_once_with(None)
        self.view.lbl_detail.configure.assert_called_once()

    @patch.object(app.core, "logout", return_value={"error": "request_failed"})
    def test_failed_logout_does_not_report_offline(self, logout):
        app.App._logout_worker(self.view)
        self.assertEqual(self.view.out.put.call_args.args[0][0], "log")

    def test_quitting_prompts_when_downloading(self):
        self.view.downloads.busy = True
        self.view._confirm.return_value = False
        self.assertFalse(app.App.quit(self.view))
        self.view.monitor.stop.assert_not_called()
        self.view.downloads.stop.set.assert_not_called()


if __name__ == "__main__":
    unittest.main()
