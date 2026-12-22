"""所有配置、控制管道和注册表均由内存中的模拟对象代替。"""

import hashlib
import io
import os
import stat
from tempfile import TemporaryDirectory
import json
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch
from urllib.parse import quote, unquote

import clash_link as cl


PORT = 7897
GROUP = "PRIVATE/选择 组"
PIPE = "PRIVATE_PIPE"
V6, V4, MANUAL = "PRIVATE /节点6", "PRIVATE /节点4", "PRIVATE_MANUAL"


class TestClashLink(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.api = stack.enter_context(patch.object(cl, "_api", side_effect=self.request))
        stack.enter_context(patch.object(cl.config, "IS_WINDOWS", True))
        self.reg = stack.enter_context(patch.object(cl, "winreg", create=True))
        cfg = Mock(group=GROUP, pipe=PIPE)
        cfg.pair.side_effect = lambda name: {"v6": V6, "v4": V4} if name in (V6, V4) else {}
        self.profile = stack.enter_context(patch.object(cl, "profile", return_value=cfg))
        self.reg.SetValueEx.side_effect = self.save
        self.reg.QueryValueEx.side_effect = self.read
        self.reg.DeleteValue.side_effect = lambda *_: setattr(self, "saved", None)
        self.saved = None
        self.now = V4
        self.writes = []
        self.probes = []
        self.delays = {}
        self.fail_write = False

    def save(self, key, name, reserved, kind, value):
        self.assertEqual(name, cl._SAVED)
        self.saved = value

    def read(self, key, name):
        if self.saved is None:
            raise FileNotFoundError
        return self.saved, self.reg.REG_SZ

    def request(self, pipe, path, data=None):
        self.assertEqual(pipe, PIPE)
        if "/delay?" in path:
            node = unquote(path.split("/")[2])
            self.assertIn(node, (V6, V4))
            self.probes.append(node)
            delay = self.delays.get(node, 0)
            if isinstance(delay, Exception):
                raise delay
            return {"delay": delay}
        self.assertEqual(path, "/proxies/" + quote(GROUP, safe=""))
        if data is None:
            return {"type": "Selector", "all": [V6, V4, MANUAL], "now": self.now}
        if self.fail_write:
            raise cl.ClashError("模拟切换失败")
        self.writes.append(data["name"])
        self.now = data["name"]
        return {}

    def test_force_both_families_without_probes(self):
        for old, target, family in ((V4, V6, "v6"), (V6, V4, "v4")):
            self.now = old
            link = cl.ClashLink(PORT)
            self.assertTrue(link.apply(family))
            self.assertEqual(link.family(), family)
            self.assertEqual(self.now, target)
            self.assertTrue(link.apply(family))
            link.restore()
            self.assertEqual(self.now, old)
            self.assertIsNone(self.saved)
        self.assertEqual(self.writes, [V6, V4, V4, V6])
        self.assertFalse(self.probes)

    @patch.object(cl.time, "monotonic")
    def test_smart_prefers_ipv6_retries_and_recovers(self, clock):
        link = cl.ClashLink(PORT)
        for seconds, delay, expected, ok in [
                (0, 150, V6, True), (60, 0, V6, False), (68, 100, V6, True),
                (130, cl.ClashError("未响应"), V6, False), (138, 0, V4, True),
                (198, 100, V4, True), (210, 110, V4, True), (258, 100, V6, True)]:
            clock.return_value = seconds
            self.delays = {V6: delay, V4: 1}
            self.probes.clear()
            self.assertEqual(link.apply("smart"), ok)
            self.assertEqual(self.now, expected)
            self.assertEqual(self.probes[0], V6)
        self.assertEqual(self.writes, [V6, V4, V6])
        link.restore()
        self.assertEqual(self.now, V4)

    def test_recovery_needs_two_successes_even_after_cooldown(self):
        link = cl.ClashLink(PORT)
        with patch.object(cl.time, "monotonic", side_effect=[100, 300, 360, 420]):
            for delay, target in ((0, V4), (5, V4), (0, V4), (10, V4), (20, V6)):
                self.delays = {V6: delay, V4: 10}
                self.assertTrue(link.apply("smart"))
                self.assertEqual(self.now, target)

    def test_only_working_ipv6_can_rescue_bad_ipv4_in_cooldown(self):
        link = cl.ClashLink(PORT)
        self.delays = {V6: 0, V4: 10}
        self.assertTrue(link.apply("smart"))
        self.delays = {V6: 10, V4: 0}
        self.assertTrue(link.apply("smart"))
        self.assertEqual(self.now, V6)

    def test_both_unreachable_preserves_previous_selection(self):
        link = cl.ClashLink(PORT)
        link.apply("v6")
        self.delays = {V6: 0, V4: True}
        self.assertFalse(link.apply("smart"))
        self.assertEqual(self.writes, [V6])
        self.assertEqual(self.now, V6)
        self.assertEqual(set(self.probes), {V6, V4})
        link.restore()
        self.assertEqual(self.now, V4)

    def test_manual_change_during_probe_prevents_switch_and_restore(self):
        link = cl.ClashLink(PORT)
        link.apply("v6")

        def change(family):
            self.now = MANUAL
            return family == "v4"

        with patch.object(link, "_works", side_effect=change), self.assertRaises(cl.ClashError) as err:
            link.apply("smart")
        self.assertNotIn("PRIVATE", str(err.exception))
        link.restore()
        self.assertEqual(self.now, MANUAL)
        self.assertEqual(self.writes, [V6])
        self.assertIsNone(self.saved)

    def test_failed_switch_back_keeps_previous_selection_recoverable(self):
        link = cl.ClashLink(PORT)
        link.apply("v6")
        self.fail_write = True
        with self.assertRaises(cl.ClashError):
            link.apply("v4")
        self.fail_write = False
        link.restore()
        self.assertEqual(self.now, V4)
        self.assertIsNone(self.saved)

    def test_initial_switch_fails_before_or_after_update(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                link = cl.ClashLink(PORT)

                def interrupted(pipe, path, data=None):
                    if data is None:
                        return self.request(pipe, path)
                    if applied:
                        self.request(pipe, path, data)
                    raise cl.ClashError("未收到响应")

                with patch.object(cl, "_api", side_effect=interrupted), self.assertRaises(cl.ClashError):
                    link.apply("v6")
                link.restore()
                self.assertEqual(self.now, V4)
                self.assertIsNone(self.saved)
        self.assertEqual(self.writes, [V6, V4])

    def test_recovery_verifies_actual_selection_before_clearing(self):
        cl.ClashLink(PORT).apply("v6")
        saved = self.saved

        def ignored(pipe, path, data=None):
            return self.request(pipe, path) if data is None else {}

        with patch.object(cl, "_api", side_effect=ignored), self.assertRaises(cl.ClashError):
            cl.recover_selector()
        self.assertEqual(self.saved, saved)
        cl.recover_selector()
        self.assertEqual(self.now, V4)
        self.assertIsNone(self.saved)

    def test_failed_restore_retry_and_private_crash_record(self):
        link = cl.ClashLink(PORT)
        link.apply("v6")
        hashes = [hashlib.sha256(text.encode()).hexdigest() for text in (GROUP, V4, V6)]
        self.assertEqual(json.loads(self.saved), [PORT, *hashes])
        self.assertNotIn("PRIVATE", str(self.reg.mock_calls))
        self.fail_write = True
        with self.assertRaises(cl.ClashError):
            link.restore()
        self.assertIsNotNone(self.saved)
        self.fail_write = False
        cl.recover_selector()
        self.assertEqual(self.now, V4)
        self.assertIsNone(self.saved)
        cl.recover_selector()
        self.assertEqual(self.writes, [V6, V4])

    def test_crash_recovery_never_overwrites_manual_selection(self):
        cl.ClashLink(PORT).apply("v6")
        self.now = MANUAL
        cl.recover_selector()
        self.assertEqual(self.now, MANUAL)
        self.assertEqual(self.writes, [V6])
        self.assertIsNone(self.saved)

    @patch.object(cl.config, "IS_WINDOWS", False)
    def _unix_lease(self, directory):
        with patch.object(cl.config, "BASE_DIR", directory):
            link = cl.ClashLink(PORT)
            link.apply("v6")
            path = cl._lease_path()
            self.assertNotIn("PRIVATE", path.read_text("ascii"))
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            link.restore()
            self.assertFalse(path.exists())
            for manual in (False, True):
                cl.ClashLink(PORT).apply("v6")
                if manual:
                    self.now = MANUAL
                info = Mock(st_mode=stat.S_IFREG | 0o600, st_uid=42, st_size=214)
                with patch.object(cl.Path, "lstat", return_value=info), \
                        patch.object(cl.os, "getuid", return_value=42, create=True):
                    cl.recover_selector()
                self.assertEqual(self.now, MANUAL if manual else V4)
                self.assertFalse(path.exists())

    def test_unix_lease(self):
        with TemporaryDirectory() as directory:
            self._unix_lease(directory)
        self.assertFalse(self.reg.mock_calls)

    def test_unpaired_node_and_missing_profile_do_not_leak(self):
        self.now = MANUAL
        for cfg in (self.profile.return_value, None):
            self.profile.return_value = cfg
            with self.assertRaises(cl.ClashError) as err:
                cl.ClashLink(PORT)
            self.assertNotIn("PRIVATE", str(err.exception))
        self.assertFalse(self.writes)
        self.assertFalse(self.reg.mock_calls)


@patch.object(cl.config, "IS_WINDOWS", False)
@patch.object(cl.socket, "AF_UNIX", 1, create=True)
class TestSocket(unittest.TestCase):
    @patch.object(cl, "local_socket", return_value=True)
    @patch.object(cl.socket, "socket")
    def test_local_http(self, factory, local):
        path = "/tmp/verge/verge-mihomo.sock"
        stream = factory.return_value.__enter__.return_value
        stream.makefile.return_value = io.BytesIO(b'HTTP/1.1 200 OK\r\n\r\n{"now":"v6"}')
        self.assertEqual(cl._api(path, "/proxies/group"), {"now": "v6"})
        factory.assert_called_once_with(cl.socket.AF_UNIX, cl.socket.SOCK_STREAM)
        stream.settimeout.assert_called_once_with(5)
        stream.connect.assert_called_once_with(path)
        stream.makefile.return_value = io.BytesIO(b'HTTP/1.1 204 No Content\r\n\r\n')
        self.assertEqual(cl._api(path, "/proxies/group", {"name": "v4"}), {})
        self.assertTrue(stream.sendall.call_args.args[0].startswith(b'PUT /proxies/group '))
        stream.connect.side_effect = TimeoutError
        with self.assertRaises(cl.ClashError):
            cl._api(path, "/proxies/group")

    @patch.object(cl, "local_socket", return_value=False)
    @patch.object(cl.socket, "socket")
    def test_untrusted_path(self, factory, local):
        with self.assertRaises(cl.ClashError):
            cl._api(PIPE, "/proxies/group")
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
