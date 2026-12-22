import os
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import vpn_policy as vp
from network_log import NetworkLog


class RouteTests(unittest.TestCase):
    def test_representative_routes(self):
        for replies, expected in [
                ([True, True, False, False], "v4"), ([True, True, None, None], "v4"),
                ([None, None, True, True], "v6"), ([True] * 4, "dual"),
                ([True, False, False, False], "split"), ([False] * 4, "none"),
                ([None] * 4, "unknown")]:
            with self.subTest(expected=expected), patch.object(vp.sys, "platform", "win32"), \
                    patch.object(vp, "_windows_lookup", return_value=Mock(side_effect=replies)):
                self.assertEqual(vp.tunnel_route(), expected)

    @unittest.skipUnless(os.name == "nt", "Windows route lookup")
    def test_windows_read_only_api(self):
        with patch.object(socket, "create_connection", side_effect=AssertionError):
            self.assertIn(vp._windows_lookup()("127.0.0.1"), [False, None])

    def test_tunnel_markers(self):
        for name in ("utun9", "tun12", "wg0", "TAP-Windows Adapter V9", "WireGuard Tunnel",
                     "Wintun Userspace Tunnel", "OpenVPN", "tailscale0", "ppp1"):
            self.assertRegex(name, vp._TUNNEL)
        for name in ("Ethernet", "Wi-Fi", "en0", "Hyper-V Virtual Ethernet", "VirtualBox Host-Only"):
            self.assertNotRegex(name, vp._TUNNEL)

    @patch.object(vp.shutil, "which", return_value="/sbin/ip")
    @patch.object(vp.subprocess, "run")
    def test_unix_kernel_results(self, run, which):
        for platform, reply, expected in [
                ("darwin", "   interface: utun3\n", True), ("darwin", "interface: en0\n", False),
                ("linux", "example dev wg0 table 5000 src source", True),
                ("linux", "example via gateway dev eth0", False), ("linux", "", None)]:
            with patch.object(vp.sys, "platform", platform):
                run.return_value = Mock(returncode=0, stdout=reply)
                self.assertIs(vp._unix_lookup()("2001:db8::1"), expected)
                self.assertIn("get", run.call_args.args[0])
                self.assertLess(run.call_args.kwargs["timeout"], 1)
        with patch.object(vp.sys, "platform", "linux"):
            run.side_effect = subprocess.TimeoutExpired("ip", 1)
            self.assertEqual(vp.tunnel_route(), "unknown")
            which.return_value = None
            self.assertEqual(vp.tunnel_route(), "unknown")

    def test_log_whitelist_deduplication_and_size(self):
        with tempfile.TemporaryDirectory() as folder:
            log = NetworkLog(folder)
            for _ in range(3):
                log(模式="smart", 策略="chain", 事件="start", URL="PRIVATE", 隧道="PRIVATE")
            log(模式="smart", 认证="unknown", 网关="timeout")
            data = log.path.read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE", data)
            self.assertEqual(len(data.splitlines()), 2)
            if os.name == "posix":
                self.assertEqual(log.path.stat().st_mode & 0o077, 0)
            log.path.write_bytes(bytes(256 * 1024))
            log(模式="v6", 事件="keep")
            self.assertTrue(log.path.with_suffix(".log.1").exists())
            self.assertLess(log.path.stat().st_size, 256)
