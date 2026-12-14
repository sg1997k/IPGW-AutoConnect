"""Mock WFP by default. The opt-in Windows staging test never commits."""

import ctypes as C
from ipaddress import IPv6Address
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import family_filter as wfp


def _stage_and_abort(mode):
    rules = list(wfp._rules(mode))
    guard = wfp.FamilyFilter()
    try:
        api, handle = guard._api, guard._handle
        wfp._check(api.FwpmTransactionBegin0(handle, 0), "开始验证事务")
        try:
            # Expose only add operations after Begin succeeds. The staging
            # routine cannot commit, abort early or delete existing objects.
            add_only = SimpleNamespace(FwpmSubLayerAdd0=api.FwpmSubLayerAdd0,
                                       FwpmFilterAdd0=api.FwpmFilterAdd0)
            return wfp._stage(add_only, handle, mode, rules, ())
        finally:
            wfp._check(api.FwpmTransactionAbort0(handle), "回滚验证事务")
    finally:
        guard.close()


@unittest.skipUnless(sys.platform == "win32" and os.getenv("IPGW_TEST_WFP_STAGING") == "1",
                     "opt-in Windows BFE staging test")
class TestWfpStaging(unittest.TestCase):
    def test_bfe_accepts_rules_without_activation(self):
        for mode in ("v6", "v4"):
            with self.subTest(mode=mode):
                self.assertEqual(len(set(_stage_and_abort(mode))), 6)


class TestFamilyFilter(unittest.TestCase):
    @unittest.skipUnless(C.sizeof(C.c_void_p) == 8, "Windows x64 ABI")
    def test_sdk_layout(self):
        for struct, size, offsets in [
            (wfp._Guid, 16, [0, 4]),
            (wfp._Session, 72, [0, 16, 32, 36, 40, 48, 56, 64]),
            (wfp._SubLayer, 72, [0, 16, 32, 40, 48, 64]),
            (wfp._Value, 16, [0, 8]),
            (wfp._Range, 32, [0, 16]),
            (wfp._Condition, 40, [0, 16, 24]),
            (wfp._Action, 20, [0, 4]),
            (wfp._Filter, 200, [0, 16, 32, 40, 48, 64, 80, 96, 112, 120, 128, 152, 168, 176, 184]),
        ]:
            with self.subTest(struct=struct):
                self.assertEqual(C.sizeof(struct), size)
                self.assertEqual([getattr(struct, k).offset for k, _ in struct._fields_], offsets)
        self.assertEqual(bytes(wfp._FLAGS).hex(), "3be22c6367515c4386d7e903684aa80c")

    def setUp(self):
        self.api = Mock()
        for name in ("EngineClose", "SubLayerAdd", "TransactionBegin", "TransactionAbort",
                     "TransactionCommit", "FilterDeleteById"):
            getattr(self.api, "Fwpm" + name + "0").return_value = 0
        self.api.FwpmEngineOpen0.side_effect = self._open
        self.api.FwpmFilterAdd0.side_effect = self._add
        self.rules = []
        mock = patch.object(wfp, "_api", return_value=self.api)
        mock.start()
        self.addCleanup(mock.stop)

    def _open(self, server, auth, identity, session, handle):
        self.assertEqual((server, auth, identity), (None, 10, None))
        self.assertEqual(session._obj.flags, 1)  # FWPM_SESSION_FLAG_DYNAMIC
        handle._obj.value = 987
        return 0

    def _add(self, handle, ptr, sd, ident):
        rule = ptr._obj
        self.assertEqual(handle.value, 987)
        self.assertEqual((rule.flags, rule.action.type), (0, 0x1001))
        self.assertEqual(bytes(rule.sublayer), bytes(wfp._SUBLAYER))
        cond = rule.conditions[0]
        self.assertEqual(bytes(cond.key), bytes(wfp._FLAGS))
        self.assertEqual((cond.match, cond.value.type, cond.value.data.uint32), (8, 3, 1))
        self.assertIn(rule.count, (1, 2))
        interval = None
        if rule.count == 2:
            remote = rule.conditions[1]
            self.assertEqual(bytes(remote.key), bytes(wfp._REMOTE_ADDRESS))
            self.assertEqual((remote.match, remote.value.type), (5, 0x102))
            bounds = remote.value.data.interval.contents
            self.assertEqual((bounds.low.type, bounds.high.type), (11, 11))
            interval = tuple(IPv6Address(bytes(v.data.address.contents))
                             for v in (bounds.low, bounds.high))
        self.rules.append((bytes(rule.layer), interval))
        ident._obj.value = 2**40 + len(self.rules)
        return 0

    def test_block_both_directions_and_handle_dual_stack(self):
        guard = wfp.FamilyFilter()
        guard.apply("v6")
        mapped = IPv6Address("::ffff:0:0"), IPv6Address("::ffff:ffff:ffff")
        expected = [(bytes(k), None) for k in wfp._PACKET4 + wfp._ALE4]
        expected += [(bytes(k), mapped) for k in wfp._ALE6]
        self.assertCountEqual(self.rules, expected)
        guard.apply("v4")
        expected = [(bytes(k), None) for k in wfp._PACKET6]
        for interval in [(IPv6Address(0), mapped[0] - 1), (mapped[1] + 1, IPv6Address(2**128 - 1))]:
            expected += [(bytes(k), interval) for k in wfp._ALE6]
        self.assertCountEqual(self.rules[6:], expected)
        self.api.FwpmEngineOpen0.assert_called_once()
        self.api.FwpmSubLayerAdd0.assert_called_once()
        self.assertEqual(self.api.FwpmTransactionCommit0.call_count, 2)
        self.assertEqual([args[1] for args, _ in self.api.FwpmFilterDeleteById0.call_args_list],
                         [2**40 + i for i in range(1, 7)])
        self.api.FwpmTransactionAbort0.assert_not_called()
        guard.close()
        guard.close()
        self.api.FwpmEngineClose0.assert_called_once()
        with self.assertRaises(RuntimeError):
            guard.apply("v6")

    def test_failed_commit_keeps_previously_committed_ids(self):
        guard = wfp.FamilyFilter()
        guard.apply("v4")
        self.api.FwpmTransactionCommit0.side_effect = [0x80320001, 0]
        with self.assertRaisesRegex(OSError, "80320001"):
            guard.apply("v6")
        self.api.FwpmTransactionAbort0.assert_called_once()
        guard.apply("v6")
        deleted = self.api.FwpmFilterDeleteById0.call_args_list
        self.assertEqual(deleted[:6], deleted[6:])
        guard.close()

    def test_invalid_mode_or_failed_add_never_commits(self):
        guard = wfp.FamilyFilter()
        with self.assertRaises(ValueError):
            guard.apply("auto")
        self.api.FwpmTransactionBegin0.assert_not_called()
        self.api.FwpmFilterAdd0.side_effect = [0, 5]
        with self.assertRaisesRegex(OSError, "00000005"):
            guard.apply("v4")
        self.api.FwpmTransactionAbort0.assert_called_once()
        self.api.FwpmTransactionCommit0.assert_not_called()
        guard.close()

    def test_staging_aborts_even_on_partial_failure(self):
        self.assertEqual(len(set(_stage_and_abort("v6"))), 6)
        self.api.FwpmFilterAdd0.side_effect = [0, 5]
        with self.assertRaisesRegex(OSError, "00000005"):
            _stage_and_abort("v4")
        self.assertEqual(self.api.FwpmTransactionAbort0.call_count, 2)
        self.assertEqual(self.api.FwpmEngineClose0.call_count, 2)
        self.api.FwpmTransactionCommit0.assert_not_called()

    def test_staging_never_adds_outside_transaction(self):
        self.api.FwpmTransactionBegin0.return_value = 5
        with self.assertRaisesRegex(OSError, "00000005"):
            _stage_and_abort("v4")
        self.api.FwpmSubLayerAdd0.assert_not_called()
        self.api.FwpmFilterAdd0.assert_not_called()
        self.api.FwpmTransactionCommit0.assert_not_called()
        self.api.FwpmEngineClose0.assert_called_once()


if __name__ == "__main__":
    unittest.main()
