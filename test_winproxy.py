"""离线模拟 WinINet、注册表、进程互斥，不访问实际代理。"""

import ctypes as ct
from dataclasses import replace
import unittest
import sys

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")
from unittest.mock import MagicMock, Mock, patch

import winproxy as wp


CLASH = wp._Settings(3, "127.0.0.1:7897", "example.org;*.example.org", "")
PORT = 49001


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.current = CLASH
        self.saved = None
        self.busy = False
        self.writes = []
        self.buffers = []
        self.reg = MagicMock()
        self.reg.QueryValueEx.side_effect = self.query_value
        self.reg.SetValueEx.side_effect = self.set_value
        self.reg.DeleteValue.side_effect = self.delete_value
        self.kernel = Mock()
        self.kernel.CreateMutexW.side_effect = self.claim
        self.kernel.CloseHandle.side_effect = self.close_handle
        mocks = patch.multiple(wp, winreg=self.reg, _kernel=self.kernel,
                               _query=self.query, _set=self.set_option)
        mocks.start()
        self.addCleanup(mocks.stop)
        self.lease = wp.ProxyLease()

    def query_value(self, key, name):
        if name == "ProxySettingsPerUser" or self.saved is None:
            raise FileNotFoundError
        self.assertEqual(name, wp._VALUE)
        return self.saved, self.reg.REG_SZ

    def set_value(self, key, name, reserved, kind, data):
        self.assertEqual(name, wp._VALUE)
        self.saved = data

    def delete_value(self, key, name):
        self.assertEqual(name, wp._VALUE)
        self.saved = None

    def claim(self, *args):
        if self.busy:
            ct.set_last_error(183)
            return 2
        self.busy = True
        return 1

    def close_handle(self, handle):
        if handle == 1:
            self.busy = False

    def query(self, handle, kind, data, size):
        self.assertIsNone(handle)
        self.assertEqual(kind, 75)
        options = data._obj.options
        self.assertIn(options[0].kind, (10, 1))
        options[0].value.flags = self.current.flags
        for item, text in zip(options[1:4], (self.current.server, self.current.bypass,
                                             self.current.pac)):
            if text:
                self.buffers.append(ct.create_unicode_buffer(text))
                item.value.ptr = ct.addressof(self.buffers[-1])
        return True

    def set_option(self, handle, kind, data, size):
        self.assertIsNone(handle)
        if kind == 75:
            self.assertIsNotNone(self.saved)
            options = data._obj.options
            self.assertEqual([item.kind for item in options[:4]], [1, 2, 3, 4])
            self.current = wp._Settings(options[0].value.flags,
                                        *(ct.wstring_at(o.value.ptr) for o in options[1:4]))
            self.writes.append(self.current)
        else:
            self.assertIn(kind, (95, 37))
        return True

    def test_round_trip_and_no_request_loop(self):
        self.assertEqual(wp.current_upstream(), 7897)
        self.assertFalse(self.lease.owned())
        self.assertTrue(self.lease.acquire(PORT))
        self.assertTrue(self.lease.acquire(PORT))
        self.assertTrue(self.lease.owned())
        self.assertEqual(self.lease.upstream, 7897)
        self.assertEqual(wp.current_upstream(), 7897)
        self.assertEqual(self.current, wp._Settings(
            3, "http=127.0.0.1:49001;https=127.0.0.1:49001", "example.org;*.example.org;localhost;127.*;[::1];<local>", ""))
        self.assertTrue(self.lease.restore())
        self.assertFalse(self.lease.restore())
        self.assertEqual(self.writes, [wp._target(PORT, CLASH), CLASH])
        self.assertIsNone(self.saved)
        self.assertIsNone(self.lease.upstream)
        self.assertFalse(self.busy)

    def test_pac_auto_detect_and_manual_values_survive_crash(self):
        original = self.current = wp._Settings(15, "localhost:7897", "例外;*.local", "https://pac.invalid/密钥")
        self.lease.acquire(PORT)
        self.assertIsNone(self.lease.upstream)
        self.assertEqual(self.current.pac, "")
        recovery = wp.ProxyLease()
        self.assertFalse(recovery.recover(PORT))  # 原进程还活着
        with self.assertRaises(RuntimeError):
            recovery.acquire(PORT + 1)
        self.busy = False  # 崩溃后操作系统回收句柄
        self.assertFalse(recovery.recover(PORT + 1))
        self.assertIsNotNone(self.saved)
        self.assertTrue(recovery.recover(PORT))
        self.assertEqual(self.current, original)
        self.assertFalse(recovery.recover())

    def test_external_changes_take_precedence(self):
        for change in (dict(server=CLASH.server), dict(bypass="*"), dict(flags=1),
                       dict(pac="https://pac.invalid"), dict(server=wp._target(PORT + 1).server)):
            with self.subTest(change=change):
                self.current = CLASH
                self.lease.acquire(PORT)
                changed = self.current = replace(self.current, **change)
                self.assertFalse(self.lease.owned())
                self.assertFalse(self.lease.restore())
                self.assertEqual(self.current, changed)
                self.assertIsNone(self.saved)

    def test_recovery_skips_external_takeover(self):
        self.lease.acquire(PORT)
        self.busy = False
        self.current = CLASH
        self.assertFalse(wp.ProxyLease().recover())
        self.assertEqual(self.writes, [wp._target(PORT, CLASH)])
        self.assertIsNone(self.saved)

    def test_confirm_original_is_unchanged_before_switch(self):
        def change_settings(*args):
            self.set_value(*args)
            self.current = replace(CLASH, flags=1)
        self.reg.SetValueEx.side_effect = change_settings
        with self.assertRaises(RuntimeError):
            self.lease.acquire(PORT)
        self.assertFalse(self.writes)
        self.assertIsNone(self.saved)
        self.assertFalse(self.busy)

    def test_cannot_write_snapshot(self):
        self.reg.SetValueEx.side_effect = PermissionError("SECRET")
        with self.assertRaises(RuntimeError) as failure:
            self.lease.acquire(PORT)
        self.assertNotIn("SECRET", str(failure.exception))
        self.assertFalse(self.writes)
        self.assertFalse(self.busy)

    def test_revert_after_failed_refresh(self):
        def fail_refresh(*args):
            return self.set_option(*args) and not (args[1] == 37 and len(self.writes) == 1)
        with patch.object(wp, "_set", fail_refresh), self.assertRaises(RuntimeError):
            self.lease.acquire(PORT)
        self.assertEqual(self.current, CLASH)
        self.assertIsNone(self.saved)
        self.assertFalse(self.busy)

    def test_failed_restore_can_retry(self):
        self.lease.acquire(PORT)
        with patch.object(wp, "_set", return_value=False), self.assertRaises(RuntimeError):
            self.lease.restore()
        self.assertTrue(self.lease.owned())
        self.assertIsNotNone(self.saved)
        self.assertTrue(self.lease.restore())
        self.assertEqual(self.current, CLASH)

    def test_machine_policy_blocks_any_change(self):
        self.reg.QueryValueEx.side_effect = lambda key, name: (
            (0, 4) if name == "ProxySettingsPerUser" else self.query_value(key, name))
        with self.assertRaises(RuntimeError):
            self.lease.acquire(PORT)
        self.assertFalse(self.writes)
        self.assertIsNone(self.saved)

    def test_invalid_snapshot_does_not_write_or_expose_contents(self):
        for raw in ("SECRET", '[0,{}]', '[49001,{"flags":"SECRET"}]'):
            self.saved = raw
            with self.assertRaises(RuntimeError) as failure:
                self.lease.recover()
            self.assertNotIn("SECRET", str(failure.exception))
            self.assertFalse(self.busy)
            self.assertFalse(self.writes)

    def test_invalid_ports_and_existing_upstream(self):
        for port in (False, 0, -1, 65536, "49001", 7897):
            with self.assertRaises((ValueError, RuntimeError)):
                self.lease.acquire(port)
        self.assertFalse(self.writes)

    def test_proxy_protocol_map_and_bypass_are_preserved(self):
        original = self.current = replace(
            CLASH, server="http=localhost:7897;https=localhost:7897;socks=localhost:7898;")
        self.lease.acquire(PORT, require_supported=True)
        self.assertEqual(wp.current_upstream(), 7897)
        self.assertIn("socks=localhost:7898", self.current.server)
        self.assertIn("*.example.org", self.current.bypass)
        self.assertTrue(self.lease.restore())
        self.assertEqual(self.current, original)

    def test_unsupported_user_proxy_is_not_replaced(self):
        for setting in (replace(CLASH, flags=7, pac="https://pac.invalid"),
                        replace(CLASH, server="192.0.2.1:7897")):
            self.current = setting
            with self.assertRaises(RuntimeError):
                self.lease.acquire(PORT, require_supported=True)
            self.assertFalse(self.writes)
            self.assertIsNone(self.saved)
            self.assertEqual(self.current, setting)

    def test_only_single_loopback_http_proxy(self):
        for server in ("HTTP://localhost:7897", "http=127.0.0.1:7897;https=127.0.0.1:7897"):
            self.current = replace(CLASH, server=server)
            self.assertEqual(wp.current_upstream(), 7897)
        for server in ("http=127.0.0.1:7897;https=127.0.0.1:7898", "127.0.0.1:0",
                       "127.0.0.1:65536", "socks5://localhost:7897", "192.0.2.1:7897",
                       "http://user:password@localhost:7897", "http=localhost:7897"):
            self.current = replace(CLASH, server=server)
            self.assertIsNone(wp.current_upstream())
        self.current = replace(CLASH, flags=1)
        self.assertIsNone(wp.current_upstream())


if __name__ == "__main__":
    unittest.main()
