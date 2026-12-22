"""完整运行 Network 的命令循环。监听器、控制管道、权限、代理和时钟均隔离。"""

from contextlib import ExitStack
import unittest
from unittest.mock import Mock, call, patch

import net_control as nc


LISTEN, UPSTREAM = 49123, 7897
START = 100.0


class TestNetwork(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name in ("Relay", "Guard", "ProxyLease", "ClashLink", "start_watchdog",
                     "current_upstream", "recover_selector", "tunnel_route"):
            stack.enter_context(patch.object(nc, name, autospec=True))
        nc.tunnel_route.return_value = "none"
        self.clock = stack.enter_context(patch.object(nc, "time")).monotonic
        self.clock.return_value = START
        self.guard = nc.Guard.return_value
        self.guard.alive.return_value = True
        self.lease = nc.ProxyLease.return_value
        self.lease.recover.return_value = False
        self.lease.owned.return_value = True
        self.lease.upstream = nc.current_upstream.return_value = UPSTREAM
        self.clash = nc.ClashLink.return_value
        self.clash.family.return_value = "v6"
        self.clash.apply.return_value = True
        self.relay = nc.Relay.return_value
        self.relay.start.return_value = LISTEN
        self.relay.failed_at = 0
        self.relay.stats = {"original": 12}
        nc.start_watchdog.return_value.poll.return_value = None
        self.events = []
        self.net = nc.Network(Mock(put=self.events.append))

    def drive(self, *steps):
        """按相对秒数投递命令，保留真实的异常处理、回滚及退出路径。"""
        def scheduled():
            for seconds, command in steps:
                self.clock.return_value = START + seconds
                yield command
            yield "quit"

        schedule = scheduled()
        self.net.commands.get = Mock(side_effect=lambda *_: next(schedule, "quit"))
        self.net.run()
        self.assertEqual(self.events[-1], ("net_closed", None))
        self.assertIsNone(self.net.mode)
        self.assertIsNone(self.net.clash)
        self.assertEqual(self.net.deadline, 0)
        self.states = [state for key, state in self.events if key == "network"]
        self.active = [s for s in self.states if s.mode is not None]
        self.messages = " ".join(s.message for s in self.states)

    def test_first_start_chains_original_port_and_quit_restores(self):
        self.drive((0, "smart"), (1, "tick"))
        self.relay.start.assert_awaited_once_with()
        nc.start_watchdog.assert_called_once_with(LISTEN)
        nc.ClashLink.assert_called_once_with(UPSTREAM)
        self.lease.acquire.assert_called_once_with(LISTEN, require_supported=True)
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])
        self.assertIn(("traffic", self.relay.stats), self.events)
        self.assertEqual("IPv6", self.active[0].via)
        self.assertEqual(self.active[0].deadline, 0)
        self.guard.apply.assert_not_called()
        self.clash.restore.assert_called_once_with()
        self.lease.restore.assert_called_once_with()
        self.guard.close.assert_called_once_with()
        self.relay.close.assert_awaited_once_with()

    def test_smart_failure_probes_after_cooldown_then_retries_ipv6(self):
        self.relay.failed_at = START + 2

        def probe(mode):
            self.clash.family.return_value = "v4" if self.clock() == START + 8 else "v6"
            return True

        self.clash.apply.side_effect = probe
        self.drive((0, "smart"), (7, "tick"), (8, "tick"), (20, "tick"),
                   (67, "tick"), (68, "tick"))
        self.assertEqual(self.clash.apply.call_args_list, [call("smart")] * 3)
        self.assertEqual([s.via[-4:] for s in self.active], ["IPv6", "IPv4", "IPv6"])
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])

    def test_both_fail_preserves_chain_without_direct_fallback(self):
        self.clash.apply.return_value = False
        self.drive((0, "smart"), (60, "tick"))
        self.assertIn("未通过", self.active[0].via)
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])

    def test_failed_probe_rechecks_once_then_backs_off_without_reset(self):
        self.clash.apply.side_effect = [True, nc.ClashError("PRIVATE"), False, True]
        self.drive((0, "smart"), (60, "tick"), (67, "tick"), (68, "tick"),
                   (76, "tick"), (127, "tick"), (128, "tick"))
        self.assertEqual(self.clash.apply.call_count, 4)
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])
        self.assertNotIn("PRIVATE", self.messages)
        self.assertEqual([s.via for s in self.active], ["IPv6", "网络未通过检测", "IPv6"])

    def test_denied_elevation_changes_neither_selector_nor_proxy(self):
        self.guard.apply.side_effect = RuntimeError("未获得管理员授权")
        self.drive((0, "v6"))
        self.assertFalse(self.active)
        self.assertIn("授权", self.messages)
        self.clash.apply.assert_not_called()
        self.lease.acquire.assert_not_called()
        self.assertTrue(all(c == call(None) for c in self.relay.switch.await_args_list))
        self.guard.close.assert_called()

    def test_confirmation_disarms_timer_and_force_never_downgrades(self):
        self.relay.failed_at = START + 3
        self.drive((0, "v6"), (2, "keep"), (70, "tick"))
        self.guard.confirm.assert_called_once_with()
        self.guard.apply.assert_called_once_with("v6")
        self.clash.apply.assert_called_once_with("v6")
        self.assertEqual(self.relay.switch.await_args_list, [call("v6", UPSTREAM), call(None)])
        self.assertGreater(self.active[0].deadline, START)
        self.assertLess(self.active[0].deadline, START + nc.TRIAL_SECONDS)
        self.assertEqual(self.active[-1].deadline, 0)
        self.assertIn(("traffic", self.relay.stats), self.events)

    def test_switching_family_starts_a_new_trial_and_rolls_back(self):
        self.drive((0, "v6"), (1, "keep"), (3, "v4"), (4 + nc.TRIAL_SECONDS, "tick"))
        self.assertEqual(self.guard.apply.call_args_list, [call("v6"), call("v4")])
        self.assertEqual(self.clash.apply.call_args_list, [call("v6"), call("v4"), call("smart")])
        self.assertEqual(self.relay.switch.await_args_list[:2],
                         [call("v6", UPSTREAM), call("v4", UPSTREAM)])
        self.lease.acquire.assert_called_once_with(LISTEN, require_supported=True)
        self.assertGreater(self.active[-2].deadline, START + 3)
        self.assertEqual(self.active[-1].mode, "smart")
        self.assertIn("未确认", self.messages)
        self.clash.restore.assert_called_once_with()
        self.guard.close.assert_called()
        self.lease.restore.assert_called()

    def test_late_confirmation_cannot_keep_filter(self):
        self.drive((0, "v4"), (nc.TRIAL_SECONDS, "keep"))
        self.guard.confirm.assert_not_called()
        self.assertIn("超时", self.messages)
        self.guard.close.assert_called()

    def test_auto_follows_proxy_on_off_and_changes_without_restart(self):
        nc.current_upstream.side_effect = [None, UPSTREAM, UPSTREAM + 1, None, None]
        ports = iter([None, UPSTREAM, UPSTREAM + 1, None])
        self.lease.acquire.side_effect = lambda *a, **k: setattr(self.lease, "upstream", next(ports))
        self.lease.owned.side_effect = [True, False, True, False, True, False, False, True]
        self.drive((0, "tick"), (2, "tick"), (4, "tick"), (6, "tick"), (9, "tick"))
        self.relay.start.assert_awaited_once()
        self.assertEqual(self.relay.switch.await_args_list,
                         [call("smart", None), call("smart", UPSTREAM),
                          call("smart", UPSTREAM + 1), call("smart", None), call(None)])
        self.assertEqual(self.lease.acquire.call_count, 4)
        self.assertEqual(self.lease.restore.call_count, 4)
        self.assertEqual(self.clash.restore.call_count, 2)

    def test_external_proxy_off_preserves_confirmed_filter(self):
        nc.current_upstream.side_effect = [UPSTREAM, None, None]
        self.lease.owned.side_effect = [True, True, False, False, True]
        self.lease.acquire.side_effect = lambda *a, **k: setattr(
            self.lease, "upstream", UPSTREAM if self.clock() == START else None)
        self.drive((0, "v6"), (1, "keep"), (5, "tick"), (8, "tick"))
        self.assertEqual(self.relay.switch.await_args_list, [call("v6", UPSTREAM), call("v6", None), call(None)])
        self.guard.apply.assert_called_once_with("v6")
        self.guard.close.assert_called_once_with()
        self.assertEqual(self.active[-1].mode, "v6")
        self.assertEqual(self.active[-1].deadline, 0)

    def test_proxy_guard_fight_pauses_instead_of_continual_writes(self):
        nc.current_upstream.side_effect = lambda: UPSTREAM + int(self.clock() - START)
        self.lease.acquire.side_effect = lambda *a, **k: setattr(
            self.lease, "upstream", UPSTREAM + int(self.clock() - START))
        self.lease.owned.side_effect = [True] + [False, True] * 3 + [False]
        self.drive((0, "smart"), (1, "tick"), (2, "tick"), (3, "tick"), (4, "tick"), (6, "tick"))
        self.assertIn("频繁", self.messages)
        self.assertEqual(self.lease.acquire.call_count, 4)

    def test_lost_ownership_during_retry_rolls_back(self):
        nc.current_upstream.side_effect = [UPSTREAM, UPSTREAM + 1]
        self.lease.acquire.side_effect = lambda *a, **k: setattr(
            self.lease, "upstream", UPSTREAM + int(self.clock() - START))
        self.lease.owned.side_effect = lambda: self.clock() == START
        self.drive((0, "smart"), (1, "tick"))
        self.assertEqual(self.lease.acquire.call_count, 2)
        self.assertIn("其他程序", self.messages)
        self.assertFalse(any(k == "traffic" for k, _ in self.events))
        self.assertEqual(self.clash.restore.call_count, 2)
        self.assertEqual(self.lease.restore.call_count, 3)  # 重绑前、失败和退出

    def test_changed_upstream_at_acquisition_is_rolled_back(self):
        self.lease.upstream = UPSTREAM + 1
        self.drive((0, "smart"))
        self.assertFalse(self.active)
        self.assertIn("原代理", self.messages)
        self.clash.restore.assert_called_once_with()
        self.lease.restore.assert_called()
        self.assertEqual(self.relay.switch.await_args_list[-1], call(None))

    def test_guard_exit_does_not_enable_smart_or_direct(self):
        self.guard.alive.side_effect = lambda: self.clock() == START
        self.drive((0, "v6"), (1, "tick"))
        self.assertIn("过滤", self.messages)
        self.clash.apply.assert_called_once_with("v6")
        self.assertFalse(any(k == "traffic" for k, _ in self.events))
        self.guard.close.assert_called()

    def test_clash_or_system_proxy_failure_cannot_release_confirmed_filter(self):
        nc.current_upstream.side_effect = [UPSTREAM, OSError(), OSError()]
        self.lease.owned.side_effect = lambda: self.clock() < START + 5
        self.drive((0, "v6"), (2, "keep"), (6, "tick"), (9, "tick"))
        self.guard.close.assert_called_once_with()  # 只在明确退出时解除
        self.assertEqual(self.active[-1].mode, "v6")
        self.assertIn("仍生效", self.active[-1].message)

    def test_same_proxy_rewrite_yields_without_retaking_or_restarting(self):
        self.lease.owned.side_effect = [True, False]
        self.lease.restore.side_effect = lambda: setattr(self.lease, "upstream", None)
        self.drive((0, "smart"), (2, "tick"), (5, "tick"), (65, "tick"),
                   (70, "v4"), (72, "keep"), (80, "tick"))
        self.lease.acquire.assert_called_once()
        self.guard.confirm.assert_called_once()
        self.assertEqual(self.relay.switch.await_args_list, [
            call("smart", UPSTREAM), call("v4", UPSTREAM), call(None)])
        self.clash.restore.assert_called_once()
        self.assertIn("保留现有连接", self.messages)

    def test_restart_gap_does_not_go_direct_then_recovers_from_handoff(self):
        self.lease.owned.side_effect = [True, False, False, True]
        nc.current_upstream.side_effect = [UPSTREAM, None, UPSTREAM, UPSTREAM, None, None]
        self.lease.acquire.side_effect = lambda *a, **k: setattr(
            self.lease, "upstream", UPSTREAM if self.clock() == START else None)
        self.drive((0, "smart"), (1, "tick"), (3, "tick"), (4, "tick"), (5, "tick"), (9, "tick"))
        self.assertEqual([s.via for s in self.active], ["IPv6", "沿用系统代理", "直连 · IPv6 优先"])
        self.assertEqual(self.relay.switch.await_args_list, [
            call("smart", UPSTREAM), call("smart", None), call(None)])

    def test_tunnel_policy_refresh_and_no_smart_selector_changes(self):
        nc.tunnel_route.side_effect = ["v4", "unknown", "dual", "none"]
        self.drive((0, "smart"), (5, "tick"), (16, "tick"), (35, "tick"), (61, "tick"))
        self.assertEqual(nc.tunnel_route.call_count, 4)
        self.clash.apply.assert_called_once_with("smart")
        self.assertEqual(self.relay.tunnel, "none")
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])

    def test_tunnel_does_not_override_explicit_force(self):
        nc.tunnel_route.return_value = "v4"
        self.drive((0, "smart"), (1, "v6"), (2, "keep"), (120, "tick"))
        self.clash.apply.assert_called_once_with("v6")
        self.guard.confirm.assert_called_once()

    def test_manual_change_stays_manual_after_health_timer(self):
        self.clash.check.side_effect = nc.ManualSelection()
        self.drive((0, "smart"), (2, "tick"), (70, "tick"), (150, "tick"))
        self.clash.apply.assert_called_once_with("smart")
        nc.ClashLink.assert_called_once_with(UPSTREAM)
        self.assertIn("手动", self.messages)
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])

    def test_clash_unavailable_never_switches_to_direct(self):
        nc.ClashLink.side_effect = nc.ClashError("无法控制 Clash")
        self.drive((0, "smart"))
        self.assertEqual(self.active[0].mode, "smart")
        self.assertNotIn("Clash", self.messages)
        self.lease.acquire.assert_called_once_with(LISTEN, require_supported=True)
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])

    def test_generic_upstream_can_become_controllable_after_launch(self):
        nc.ClashLink.side_effect = [nc.ClashError(), self.clash]
        self.drive((0, "smart"), (20, "tick"), (31, "tick"))
        self.clash.apply.assert_called_once_with("smart")
        self.lease.acquire.assert_called_once_with(LISTEN, require_supported=True)
        self.assertEqual(self.active[-1].via, "IPv6")

    def test_temporary_control_failure_keeps_proxy_chain(self):
        self.clash.check.side_effect = [nc.ClashError(), None]
        self.drive((0, "smart"), (1, "tick"), (35, "tick"))
        self.assertEqual(self.clash.apply.call_count, 2)
        self.assertEqual(self.relay.switch.await_args_list, [call("smart", UPSTREAM), call(None)])

    def test_cleanup_continues_after_independent_restore_errors(self):
        self.clash.restore.side_effect = RuntimeError("PRIVATE")
        self.lease.restore.side_effect = OSError("PRIVATE")
        self.guard.close.side_effect = RuntimeError("PRIVATE")
        self.drive((0, "v4"))
        self.assertNotIn("PRIVATE", self.messages)
        for expected in ("原线路", "系统代理", "过滤"):
            self.assertIn(expected, self.states[-1].message)
        self.assertEqual(self.relay.switch.await_args_list[-1], call(None))
        self.relay.close.assert_awaited_once_with()

    def test_recover_previous_crash_without_starting_new_listener(self):
        self.lease.recover.return_value = True
        self.drive()
        nc.recover_selector.assert_called_once_with()
        self.assertIn("恢复", self.messages)
        self.relay.start.assert_not_awaited()
        self.lease.acquire.assert_not_called()
        nc.start_watchdog.assert_not_called()

    def test_lost_ownership_before_keep_cannot_confirm_filter(self):
        self.lease.owned.side_effect = lambda: self.clock() == START
        self.drive((0, "v6"), (1, "keep"))
        self.guard.confirm.assert_not_called()
        self.assertIn("失效", self.messages)

    def test_manual_clash_selection_before_keep_cancels_trial(self):
        self.clash.check.side_effect = nc.ClashError("手动切换")
        self.drive((0, "v4"), (1, "keep"))
        self.guard.confirm.assert_not_called()
        self.assertIn("手动切换", self.messages)
        self.lease.restore.assert_called()
        self.guard.close.assert_called()

    def test_selector_check_can_cross_confirmation_deadline(self):
        def slow_check():
            self.clock.return_value += nc.TRIAL_SECONDS

        self.clash.check.side_effect = slow_check
        self.drive((0, "v6"), (1, "keep"))
        self.guard.confirm.assert_not_called()
        self.assertIn("超时", self.messages)
        self.guard.close.assert_called()

    def test_failed_guard_confirmation_rolls_back(self):
        self.guard.confirm.side_effect = RuntimeError("确认失败")
        self.drive((0, "v4"), (1, "keep"))
        self.assertIn("确认失败", self.messages)
        self.assertEqual(len(self.active), 1)
        self.clash.restore.assert_called_once_with()
        self.lease.restore.assert_called()
        self.guard.close.assert_called()

    def test_smart_switch_releases_filter_and_reuses_upstream(self):
        calls = Mock()
        calls.attach_mock(self.guard.close, "release")
        calls.attach_mock(self.relay.switch, "switch")
        self.drive((0, "v6"), (2, "smart"), (5, "tick"))
        self.assertEqual([s.mode for s in self.active], ["v6", "smart"])
        self.assertEqual(self.active[-1].deadline, 0)
        self.assertEqual(self.relay.switch.await_args_list[:2],
                         [call("v6", UPSTREAM), call("smart", UPSTREAM)])
        self.guard.apply.assert_called_once_with("v6")
        self.guard.confirm.assert_not_called()
        self.assertLess(calls.mock_calls.index(call.release()),
                        calls.mock_calls.index(call.switch("smart", UPSTREAM)))
        self.clash.restore.assert_called_once_with()
        self.lease.acquire.assert_called_once_with(LISTEN, require_supported=True)

    def test_slow_selector_cannot_extend_guard_trial(self):
        def slow_apply(mode):
            self.clock.return_value += nc.TRIAL_SECONDS
            return True

        self.clash.apply.side_effect = slow_apply
        self.drive((0, "v6"))
        self.assertFalse(self.active)
        self.guard.confirm.assert_not_called()
        self.guard.close.assert_called()
        self.clash.restore.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
