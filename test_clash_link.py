"""所有配置、控制管道和注册表均由内存中的模拟对象代替。"""

import hashlib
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
        self.reg = stack.enter_context(patch.object(cl, "winreg"))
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

    def test_smart_prefers_ipv6_retries_and_recovers(self):
        link = cl.ClashLink(PORT)
        for delay, expected in ((150, V6), (cl.ClashError("未响应"), V4), (100, V6)):
            self.delays = {V6: delay, V4: 1}
            self.probes.clear()
            self.assertTrue(link.apply("smart"))
            self.assertEqual(self.now, expected)
            self.assertEqual(self.probes, [V6] if expected == V6 else [V6] * len(cl._CHECKS) + [V4])
        self.assertEqual(self.writes, [V6, V4, V6])
        link.restore()
        self.assertEqual(self.now, V4)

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

    def test_unpaired_node_and_missing_profile_do_not_leak(self):
        self.now = MANUAL
        for cfg in (self.profile.return_value, None):
            self.profile.return_value = cfg
            with self.assertRaises(cl.ClashError) as err:
                cl.ClashLink(PORT)
            self.assertNotIn("PRIVATE", str(err.exception))
        self.assertFalse(self.writes)
        self.assertFalse(self.reg.mock_calls)


if __name__ == "__main__":
    unittest.main()
