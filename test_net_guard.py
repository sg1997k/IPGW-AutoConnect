"""用真实 Windows 事件和模拟过滤器验证确认、超时及退出协议。"""
from contextlib import ExitStack
import ctypes as ct
import os
import secrets
import threading
import unittest
import sys

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")
from unittest.mock import patch

import net_guard as guard


class GuardTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.policy = stack.enter_context(patch.object(guard, "FamilyFilter")).return_value
        token = secrets.token_hex(16)
        self.events = guard._events(stack, token, create=True)
        self.errors = []

        def worker():
            try:
                guard.guard_main(os.getpid(), token)
            except Exception as exc:
                self.errors.append(exc)
        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_helper)

    def stop_helper(self):
        guard._signal(self.events["stop"])
        self.worker.join(timeout=3)
        self.assertEqual(self.errors, [])
        self.assertFalse(self.worker.is_alive())
        self.policy.close.assert_called_once()

    def signal(self, action, ack):
        guard._signal(self.events[action])
        self.assertEqual(guard._wait([self.events[ack]], 2000), 0)

    def test_leave_on_no_confirmation(self):
        with patch.object(guard, "TRIAL_SECONDS", 0.08):
            self.signal("v6", "ready")
            self.worker.join(timeout=2)
            self.assertFalse(self.worker.is_alive())
            self.policy.apply.assert_called_once_with("v6")

    def test_keep_and_switch_families(self):
        self.signal("v6", "ready")
        self.signal("keep", "kept")
        self.signal("v4", "ready")
        self.signal("keep", "kept")
        self.assertEqual([c.args[0] for c in self.policy.apply.call_args_list], ["v6", "v4"])
        self.policy.close.assert_not_called()

    def test_no_admin_permission_no_mode(self):
        elevated = guard.Guard()
        with patch.object(guard, "_execute", return_value=False), self.assertRaises(RuntimeError):
            elevated.apply("v6")
        self.assertFalse(elevated.alive())
        self.policy.apply.assert_not_called()
        if ct.sizeof(ct.c_void_p) == 8:
            self.assertEqual(ct.sizeof(guard._Execute), 112)
