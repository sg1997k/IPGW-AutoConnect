"""离线模拟 IPv6 和 TLS，使用真实 HTTP、JSON 解析器。"""

import io
import json
import socket
import ssl
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import v6_dns


class TestV6DNS(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        network = stack.enter_context(patch.object(v6_dns, "socket", spec=socket))
        network.AF_INET6 = socket.AF_INET6
        network.SOCK_STREAM = socket.SOCK_STREAM
        self.lookup = network.getaddrinfo
        self.socket = network.socket
        self.raw = self.socket.return_value.__enter__.return_value
        stack.enter_context(patch.object(ssl.SSLContext, "load_default_certs"))
        self.addCleanup(v6_dns._tls_context.cache_clear)
        self.wrap = stack.enter_context(patch.object(ssl.SSLContext, "wrap_socket", autospec=True))
        self.tls = self.wrap.return_value.__enter__.return_value

    def reply(self, body, status=200, headers=""):
        header = f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n{headers}\r\n"
        self.tls.makefile.return_value = io.BytesIO(header.encode() + body)

    async def test_direct_tls_aaaa_only(self):
        records = [{"type": 5, "data": "other.example."}, {"type": 1, "data": "192.0.2.1"}]
        values = ["2402:F000::1", "2402:f000::1", "2001:db8::2", None, 1, "bad",
                  "192.0.2.1", "::ffff:192.0.2.1", "::ffff:c000:201", "::", "::1",
                  "fe80::1", "ff02::1", "2402:f000::2%1"]
        records.extend({"type": 28, "data": value} for value in values)
        self.reply(json.dumps({"Status": 0, "Answer": records}).encode())
        self.assertEqual(await v6_dns.resolve("Mirror.Example."), ["2402:f000::1", "2001:db8::2"])
        self.lookup.assert_not_called()
        self.socket.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM)
        self.raw.connect.assert_called_once_with(("2400:3200::1", 443, 0, 0))
        context, raw = self.wrap.call_args.args
        self.assertIs(raw, self.raw)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.wrap.call_args.kwargs["server_hostname"], "dns.alidns.com")
        self.tls.sendall.assert_called_once_with(
            b"GET /resolve?name=mirror.example&type=AAAA HTTP/1.1\r\n"
            b"Host: dns.alidns.com\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
        )

    async def test_bad_input_never_sent(self):
        for host in ("localhost", "192.0.2.1", "::1", "x.example?token=123", "https://x.example",
                     "a@b.example", "x.example\r\nCookie: secret"):
            self.assertEqual(await v6_dns.resolve(host), [])
        self.socket.assert_not_called()

    async def test_no_answer(self):
        for data in ({"Status": 0}, {"Status": 3}, {"Status": 0, "Answer": None},
                     {"Status": 0, "TC": True, "Answer": [{"type": 28, "data": "2402:f000::1"}]}):
            self.reply(json.dumps(data).encode())
            self.assertEqual(await v6_dns.resolve("test.example"), [])

    async def test_no_redirect(self):
        self.reply(b"", 302, "Location: http://other.example\r\n")
        with self.assertRaises(OSError):
            await v6_dns.resolve("test.example")
        self.raw.connect.assert_called_once()
        self.tls.sendall.assert_called_once()

    async def test_invalid_or_oversized_body(self):
        for body in (b"not JSON", b"{}" + b" " * v6_dns._MAX_BODY):
            self.reply(body)
            with self.assertRaises(OSError):
                await v6_dns.resolve("test.example")

    async def test_timeout(self):
        self.raw.connect.side_effect = socket.timeout()
        with self.assertRaises(OSError):
            await v6_dns.resolve("test.example")
        self.tls.sendall.assert_not_called()
