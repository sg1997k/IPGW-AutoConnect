import http.client
import queue
import socket
from urllib.error import URLError
import unittest
from unittest.mock import Mock, patch

import sys
import desktop_core as app
import sso_core as core

CFG = {"username": "sample", "password": "test-only", "interval_minutes": 480}
OFFLINE = 'cb({"error":"not_online_error"});'
ONLINE = 'cb({"error":"ok","user_name":"sample"});'


class TestSessionChecks(unittest.TestCase):
    def setUp(self):
        self.physical = self.enterContext(patch.object(core.campus_path, "fetch_status", return_value=None))

    def test_gateway_diagnostics_under_strict_ipv6_do_not_leak_or_submit(self):
        for error, expected, reason in [
            (socket.gaierror("PRIVATE"), "解析失败", "dns"), (TimeoutError("PRIVATE"), "超时", "timeout"),
            (PermissionError("PRIVATE"), "受限", "blocked"), (OSError(10051, "PRIVATE"), "不可达", "unreachable"),
            (ConnectionRefusedError("PRIVATE"), "拒绝", "refused"),
            (ConnectionResetError("PRIVATE"), "中断", "reset")]:
            with patch.object(core, "_get", side_effect=URLError(error)), \
                    patch.object(core, "internet_available", return_value=False), \
                    patch.object(core, "login") as login:
                result = app.check_configured_connection(CFG, "v6")
                self.assertEqual((result.state, result.reason), ("unknown", reason))
                self.assertIn(expected, result.message)
                self.assertIn("智能选择", result.message)
                self.assertNotIn("PRIVATE", result.message)
                self.assertNotIn("URLError", result.message)
                login.assert_not_called()

    def test_second_204_can_prevent_false_login(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.status = 204
        response.__enter__.return_value.read.return_value = b""
        opener = Mock()
        opener.open.side_effect = [TimeoutError(), response]
        with patch.object(core, "_get", return_value=OFFLINE), \
                patch("urllib.request.build_opener", return_value=opener), patch.object(core, "login") as login:
            result = app.check_configured_connection(CFG)
            self.assertEqual(result.state, "reachable")
            self.assertEqual(opener.open.call_count, 2)
            login.assert_not_called()

    def test_mode_change_discards_stale_status_and_checks_again(self):
        monitor = app.Monitor(queue.Queue(), Mock())
        monitor.set_mode("v6")
        monitor.last_state = "unknown"
        self.assertTrue(monitor.offer_smart())
        def check(cfg, mode, **kwargs):
            if mode == "v6":
                monitor.set_mode("smart")
                return core.Connection("failed", "STALE")
            return core.Connection("online", "OK", reason="ok")
        with patch.object(app.cfgmod, "load", return_value=CFG), \
                patch.object(app, "check_configured_connection", side_effect=check), \
                patch.object(monitor._wake, "wait", side_effect=lambda _: monitor.stop()):
            monitor.run()
        self.assertFalse(monitor.offer_smart())
        self.assertEqual(list(monitor.out.queue), [("online", {}), ("log", "OK")])
        monitor.log.assert_called_once_with(模式="smart", 认证="online", 网关="ok")

    def check(self, replies, internet=False):
        with patch.object(core, "_get", side_effect=replies), \
             patch.object(core, "internet_available", **(
                 {"side_effect": internet} if isinstance(internet, list) else {"return_value": internet})) as probe, \
             patch.object(core, "login", return_value=(True, "ok")) as login:
            result = app.check_configured_connection(CFG)
        return result, probe.call_count, login.call_count

    def test_vpn_disconnect_and_internet_works(self):
        response = http.client.RemoteDisconnected("connection without response")
        result, _, submissions = self.check([response], internet=True)
        self.assertEqual((result.state, submissions), ("reachable", 0))

    def test_offline_from_vpn_egress_with_working_internet(self):
        result, _, submissions = self.check([OFFLINE], internet=True)
        self.assertEqual((result.state, submissions), ("reachable", 0))

    def test_public_probe_requires_204_and_rejects_redirect(self):
        from unittest.mock import MagicMock
        redirect = core._NoRedirect()
        self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, "https://example.org"))
        for code, content, expected in [(204, b"", True), (200, b"login", False), (204, b"x", False)]:
            opener = MagicMock()
            response = opener.open.return_value.__enter__.return_value
            response.status = code
            response.read.return_value = content
            with self.subTest(code=code, content=content), patch("urllib.request.build_opener", return_value=opener):
                self.assertEqual(core.internet_available(), expected)

    def test_inconclusive_responses_never_submit(self):
        for reply in [TimeoutError(), http.client.RemoteDisconnected(), "cb([])",
                      "<html>login</html>", 'cb({"error":"busy"})', 'cb({"error":"ok"})']:
            with self.subTest(reply=reply):
                result, _, submissions = self.check([reply])
                self.assertEqual((result.state, submissions), ("unknown", 0))

    def test_portal_session_is_not_proof_of_connectivity(self):
        result, probes, submissions = self.check([ONLINE])
        self.assertEqual((result.state, probes, submissions), ("unknown", 1, 0))
        self.assertEqual(result.reason, "ok")
        self.assertFalse(result.info)
        result, probes, submissions = self.check([ONLINE], internet=True)
        self.assertEqual((result.state, probes, submissions), ("online", 1, 0))
        self.assertTrue(result.info)
        self.physical.assert_not_called()

    def test_preserves_other_users_session(self):
        result, probes, submissions = self.check([ONLINE.replace("sample", "other")])
        self.assertEqual((result.state, probes, submissions), ("other", 1, 0))
        result, _, submissions = self.check([ONLINE.replace("sample", "other")], internet=True)
        self.assertEqual((result.state, submissions, result.info), ("reachable", 0, {}))

    def test_real_dropout_and_confirmation(self):
        result, _, submissions = self.check([OFFLINE, OFFLINE, ONLINE], internet=[False, False, True])
        self.assertEqual((result.state, result.restored, submissions), ("online", True, 1))

    def test_login_can_restore_connectivity_before_gateway_responds(self):
        result, _, submissions = self.check([OFFLINE, OFFLINE, TimeoutError()], internet=[False, False, True])
        self.assertEqual((result.state, result.restored, submissions), ("reachable", True, 1))
        self.assertEqual(result.message, "已恢复联网")

    def test_physical_status_only_supplements_safe_results(self):
        self.physical.return_value = ONLINE
        for reply in (OFFLINE, TimeoutError(), "bad"):
            result, _, submissions = self.check([reply], internet=True)
            self.assertEqual((result.state, submissions, result.path), ("online", 0, "physical"))
        result, _, submissions = self.check([OFFLINE], internet=False)
        self.assertEqual((result.state, submissions), ("unknown", 0))
        self.physical.return_value = ONLINE.replace("sample", "someone")
        result, _, submissions = self.check([OFFLINE], internet=False)
        self.assertEqual((result.state, result.info, submissions), ("other", {}, 0))
        self.physical.return_value = OFFLINE
        result, _, submissions = self.check([TimeoutError()], internet=False)
        self.assertEqual((result.state, submissions), ("unknown", 0))

    def test_force_ipv6_skips_physical_v4_query_even_when_online(self):
        self.physical.return_value = ONLINE
        with patch.object(core, "_get", side_effect=TimeoutError), \
                patch.object(core, "internet_available", return_value=True):
            result = app.check_configured_connection(CFG, "v6")
        self.physical.assert_not_called()
        self.assertEqual((result.state, result.message), ("reachable", "已联网"))

    def test_no_login_when_internet_reappears_while_checking(self):
        result, _, submissions = self.check([OFFLINE, OFFLINE], internet=[False, True])
        self.assertEqual((result.state, submissions), ("reachable", 0))

    def test_mode_switch_aborts_pending_submission(self):
        with patch.object(core, "_get", return_value=OFFLINE), \
                patch.object(core, "internet_available", return_value=False), patch.object(core, "login") as login:
            app.check_configured_connection(CFG, current=lambda: False)
        login.assert_not_called()

    def test_unconfigured_user_sees_connectivity_without_account_query(self):
        with patch.object(core, "_get") as get, patch.object(core, "login") as login, \
                patch.object(core, "internet_available", side_effect=[True, False]):
            self.assertEqual(app.check_configured_connection({}).state, "reachable")
            self.assertEqual(app.check_configured_connection({}).state, "idle")
        get.assert_not_called()
        login.assert_not_called()

    def test_state_changes_while_waiting(self):
        result, _, submissions = self.check([OFFLINE, ONLINE], internet=[False, True])
        self.assertEqual((result.state, submissions), ("online", 0))

    def test_lost_confirmation_stops_after_one_submission(self):
        result, _, submissions = self.check([OFFLINE, OFFLINE, TimeoutError()])
        self.assertEqual((result.state, result.restored, submissions), ("unknown", False, 1))
        result, _, submissions = self.check([OFFLINE, OFFLINE, ONLINE])
        self.assertEqual((result.state, result.restored, submissions), ("unknown", False, 1))

    def test_tray_and_system_cannot_submit_at_once(self):
        with core._authentication_slot() as first:
            self.assertTrue(first)
            result, _, submissions = self.check([OFFLINE])
        self.assertEqual((result.state, submissions), ("unknown", 0))

    @unittest.skipUnless(sys.platform == "win32", "Windows desktop")
    def test_gui_neutral_status_clears_previous_offline_text(self):
        from windows_app import App
        view = Mock()
        view.out = queue.Queue()
        view.out.put(("reachable", "互联网可用，校园网认证状态待确认"))
        App._poll(view)
        self.assertIn("已联网", view.lbl_status.configure.call_args.kwargs["text"])
        self.assertEqual("", view.lbl_detail.configure.call_args.kwargs["text"])
        view._notify.assert_not_called()

    def test_monitor_reports_uncertainty_without_failure_notifications(self):
        monitor = app.Monitor(queue.Queue())
        with patch.object(app.cfgmod, "load", return_value=CFG), \
             patch.object(core, "_get", side_effect=TimeoutError), \
             patch.object(core, "internet_available", return_value=False), \
             patch.object(core, "login") as login, patch.object(monitor._wake, "wait", side_effect=lambda _: monitor.stop()):
            monitor.run()
        events = list(monitor.out.queue)
        self.assertEqual(events[0][0], "reconnecting")
        self.assertEqual(events[1][0], "unknown")
        self.assertFalse(any(k == "notify" for k, _ in events))
        login.assert_not_called()

    def test_headless_boot_recovers_when_network_becomes_ready(self):
        import tempfile
        from pathlib import Path
        class Done(Exception):
            pass
        waits = []
        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise Done()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(app, "_base_dir", return_value=directory), \
             patch.object(app.cfgmod, "load", return_value=CFG), \
             patch.object(core, "_get", side_effect=[TimeoutError(), OFFLINE, OFFLINE, ONLINE]), \
             patch.object(core, "internet_available", side_effect=[False, False, False, True]), \
             patch.object(core, "login", return_value=(True, "ok")) as login, \
             patch("time.sleep", side_effect=wait), self.assertRaises(Done):
            try:
                # 直接测主循环，不与本机已运行的 SYSTEM 任务争抢单实例端口。
                app._run_headless_loop()
            finally:
                log = (Path(directory) / "logs" / "auto.log").read_text(encoding="utf-8")
                self.assertIn("未返回有效响应", log)
                self.assertIn("已恢复联网", log)
        self.assertEqual(waits, [15, app.WATCH_SECONDS])
        self.assertEqual(login.call_count, 1)

    def test_retry_backoff_and_reset(self):
        count = 0
        delays = []
        for _ in range(12):
            delay, count = app.next_check("unknown", count, 480)
            delays.append(delay)
        self.assertEqual(delays[:4], [15, 30, 60, 60])
        self.assertEqual(delays[-1], 60)
        self.assertEqual(app.next_check("reachable", count, 480), (8 * 3600, 0))

    def test_watchdog_wakes_early_for_dropout_but_skips_account_while_working(self):
        monitor = app.Monitor(queue.Queue())
        with patch.object(monitor._wake, "wait", return_value=False) as wait, \
                patch.object(core, "internet_available", side_effect=[True, True, False]), \
                patch.object(core, "query_status") as status:
            monitor._wait_for_check(1800, True)
        self.assertEqual([c.args for c in wait.call_args_list], [(60,)] * 3)
        status.assert_not_called()

    def test_watchdog_probe_errors_and_recovery_return_to_full_check(self):
        for probes, online in (([RuntimeError()], True), ([True], False), ([False], True)):
            wait = Mock(return_value=False)
            with patch.object(core, "internet_available", side_effect=probes):
                app._wait_or_recheck(wait, 900, online)
            wait.assert_called_once_with(app.WATCH_SECONDS)

    def test_manual_refresh_interrupts_watchdog_immediately(self):
        monitor = app.Monitor(queue.Queue())
        monitor.trigger()
        with patch.object(core, "internet_available") as probe:
            monitor._wait_for_check(1800, True)
        probe.assert_not_called()

    def test_direct_status_rejects_oversize_response_and_does_not_follow_redirects(self):
        import io
        from urllib.request import ProxyHandler
        data = io.BytesIO(ONLINE.encode() + b" " * 65536)
        with patch("urllib.request.OpenerDirector.open", autospec=True, return_value=data) as op:
            result = core.query_status("sample")
        self.assertEqual(result["state"], "unknown")
        handlers = op.call_args.args[0].handlers
        self.assertTrue(any(isinstance(h, core._NoRedirect) for h in handlers))
        self.assertFalse(any(isinstance(h, ProxyHandler) and h.proxies for h in handlers))


if __name__ == "__main__":
    unittest.main()
