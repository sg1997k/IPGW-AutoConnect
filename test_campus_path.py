"""物理出口查询测试只读本机路由表，其余依赖均使用模拟数据。"""
import ctypes as ct
import os
import socket
import struct
import threading
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, call, patch

import campus_path as cp


class RouteTests(unittest.TestCase):
    def test_affected_only_for_tunnel_or_fake_ip(self):
        for fields, fake, expected in [([True], False, True), ([False, True, True], False, True),
                                       ([False, True, False], False, False),
                                       ([None, None], True, True), ([False, False], False, False)]:
            lookup = Mock(side_effect=fields)
            with patch.object(cp.sys, "platform", "win32"), \
                    patch.object(cp.vpn_policy, "_windows_lookup", return_value=lookup), \
                    patch.object(cp, "_fake_dns", return_value=fake) as dns:
                self.assertEqual(cp._affected(cp.time.monotonic() + 1), expected)
                self.assertEqual(lookup.call_args_list[0], call("202.118.1.87"))
                self.assertEqual(dns.called, fake or not expected)

    def test_fake_range_and_rate_limit(self):
        for address, expected in [("198.18.0.2", True), ("198.19.255.254", True),
                                  ("198.20.0.1", False), ("10.0.0.1", False), (cp._IP, False)]:
            with patch.object(cp, "_next_dns", 0), patch.object(cp.socket, "getaddrinfo",
                    return_value=[(0, 0, 0, "", (address, 80))]) as lookup:
                self.assertIs(cp._fake_dns(cp.time.monotonic() + 2), expected)
                if not expected:
                    self.assertFalse(cp._fake_dns(cp.time.monotonic() + 2))
                lookup.assert_called_once_with(cp._HOST, 80, socket.AF_INET, socket.SOCK_STREAM)

    def test_dns_timeout_never_queues_second_lookup(self):
        release = threading.Event()
        lock = threading.Lock()

        def stall(*args):
            release.wait(2)
            raise OSError("PRIVATE")

        with patch.object(cp, "_next_dns", 0), patch.object(cp, "_dns_busy", lock), \
                patch.object(cp.socket, "getaddrinfo", side_effect=stall) as lookup:
            try:
                self.assertFalse(cp._fake_dns(cp.time.monotonic() + 0.04))
                self.assertFalse(cp._fake_dns(cp.time.monotonic() + 2))
                self.assertTrue(lock.locked())
            finally:
                release.set()
                self.assertTrue(lock.acquire(timeout=2))
                lock.release()
            lookup.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows IP Helper")
    def test_native_lookup_never_connects(self):
        with patch.object(socket, "socket", side_effect=AssertionError):
            device = cp._windows_device()
            self.assertTrue(device is None or device > 0)

    def test_windows_selects_hardware_by_cost(self):
        # 路由 1 是虚拟接口、2 已掉线、3 和 4 是可用的物理接口。
        rows = b"".join(struct.pack("=14I", 0, 0, 0, 1, index, 4, 0, 0, 0, cost, 0, 0, 0, 0)
                        for index, cost in [(1, 1), (2, 3), (3, 20), (4, 10)])
        table = struct.pack("=I", 4) + rows

        def read(buf, size, order):
            if buf is None:
                size._obj.value = len(table)
                return 122
            buf.raw = table
            return 0

        def get(ptr):
            row = ptr._obj
            row.kind = 6
            row.status = 2 if row.index == 2 else 1
            row.flags = 0 if row.index == 1 else 1
            return 0

        with patch.object(ct, "WinDLL", create=True) as dll:
            dll.return_value.GetIpForwardTable.side_effect = read
            dll.return_value.GetIfEntry2.side_effect = get
            self.assertEqual(cp._windows_device(), 4)
            dll.return_value.GetIfEntry2.side_effect = None
            dll.return_value.GetIfEntry2.return_value = 1
            self.assertIsNone(cp._windows_device())

    def test_unix_default_routes(self):
        with patch.object(cp.vpn_policy, "_unix_run") as run, patch.object(cp.sys, "platform", "darwin"), \
                patch.object(cp.socket, "if_nametoindex", return_value=4) as index:
            run.return_value = Mock(returncode=0, stdout=(
                "default 1.2.3.4 UGSc utun3\ndefault 1.2.3.4 UGScg en5\n"))
            self.assertEqual(cp._unix_device(cp.time.monotonic() + 2), 4)
            index.assert_called_once_with("en5")
        with patch.object(cp.vpn_policy, "_unix_run") as run, patch.object(cp.sys, "platform", "linux"), \
                patch.object(cp.vpn_policy, "_ip_tool", return_value="/sbin/ip"), \
                patch.object(cp.Path, "exists", side_effect=lambda p: "eth0" in p.parts, autospec=True), \
                patch.object(cp.Path, "read_text", return_value="up"):
            run.return_value = Mock(returncode=0, stdout=(
                "default via 1.2.3.4 dev tun0\ndefault via 1.2.3.4 dev eth0\n"))
            self.assertEqual(cp._unix_device(cp.time.monotonic() + 2), "eth0")
            run.return_value.stdout = "default via 1.2.3.4 dev eth0 linkdown\n"
            self.assertIsNone(cp._unix_device(cp.time.monotonic() + 2))


class RequestTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.affected = stack.enter_context(patch.object(cp, "_affected", return_value=True))
        self.device = stack.enter_context(patch.object(cp, "_windows_device", return_value=7))
        self.factory = stack.enter_context(patch.object(cp.socket, "socket"))
        self.sock = self.factory.return_value.__enter__.return_value
        stack.enter_context(patch.object(cp.sys, "platform", "win32"))
        stack.enter_context(patch.object(cp.socket, "getaddrinfo", side_effect=AssertionError))

    def test_bound_single_request_no_cookies_or_redirects(self):
        self.sock.recv.side_effect = [b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\ncb(", b"{})", b""]
        self.assertEqual(cp.fetch_status(), "cb({})")
        self.factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt.assert_called_once_with(socket.IPPROTO_IP, 31, b"\0\0\0\7")
        self.sock.connect.assert_called_once_with(("202.118.1.87", 80))
        self.sock.sendall.assert_called_once()
        request = self.sock.sendall.call_args.args[0]
        self.assertRegex(request, rb"^GET /cgi-bin/rad_user_info\?callback=cb&_=\d+ HTTP/1.0\r\n"
                                  rb"Host: ipgw\.neu\.edu\.cn\r\nConnection: close\r\n\r\n$")
        ops = [c[0] for c in self.sock.method_calls if c[0] != "settimeout"]
        self.assertEqual(ops, ["setsockopt", "connect", "sendall", "recv", "recv", "recv"])

    def test_unix_binding(self):
        with patch.object(cp.sys, "platform", "darwin"):
            cp._bind(self.sock, 8)
            self.sock.setsockopt.assert_called_with(socket.IPPROTO_IP, 25, 8)
        with patch.object(cp.sys, "platform", "linux"), patch.object(socket, "SO_BINDTODEVICE", 25, create=True):
            cp._bind(self.sock, "eth1")
            self.sock.setsockopt.assert_called_with(socket.SOL_SOCKET, 25, b"eth1\0")

    def test_blocked_binding_and_missing_route_do_not_connect(self):
        self.affected.return_value = False
        self.assertIsNone(cp.fetch_status())
        self.device.assert_not_called()
        self.affected.return_value = True
        self.device.return_value = None
        self.assertIsNone(cp.fetch_status())
        self.factory.assert_not_called()
        self.device.return_value = 9
        self.sock.setsockopt.side_effect = PermissionError
        self.assertIsNone(cp.fetch_status())
        self.sock.connect.assert_not_called()

    def test_redirect_invalid_oversize_or_slow_response(self):
        for response in [b"HTTP/1.1 302 Found\r\nLocation: http://example.net\r\n\r\n",
                         b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n{}", b"invalid", b"x" * 65537]:
            self.sock.recv.side_effect = [response, b""]
            self.assertIsNone(cp.fetch_status())
        self.assertEqual(self.sock.connect.call_count, 4)
        self.sock.recv.side_effect = [b"HTTP/1.1 200 OK\r\n", b"x"]
        with patch.object(cp.time, "monotonic", side_effect=[100, 100, 100.1, 101, 103]):
            self.assertIsNone(cp.fetch_status())
        self.assertEqual(self.sock.recv.call_count, 8)
