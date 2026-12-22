"""离线验证路由、解析及隧道。真实套接字只在本机随机端口间传输。"""

import asyncio
import socket
import ssl
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

import net_relay as nr


V6, V4 = socket.AF_INET6, socket.AF_INET
SITE = nr.Request("mirror.example", 443, b"")
END = b"\r\n\r\n"


class TestRequest(unittest.TestCase):
    def test_http_origin_form_without_proxy_credentials(self):
        request = nr.parse_request(
            b"POST http://mirror.example:8080/a?x=1 HTTP/1.1\r\nHost: wrong.example\r\n"
            b"Proxy-Authorization: secret\r\nProxy-Connection: keep-alive\r\n"
            b"Connection: keep-alive\r\nAuthorization: origin\r\nContent-Length: 3" + END)
        self.assertEqual(request, nr.Request("mirror.example", 8080,
            b"POST /a?x=1 HTTP/1.1\r\nHost: mirror.example:8080\r\n"
            b"Authorization: origin\r\nContent-Length: 3\r\nConnection: close" + END))

    def test_ipv6_connect(self):
        request = nr.parse_request(b"CONNECT [2001:db8::1]:443 HTTP/1.1" + END)
        self.assertEqual(request, nr.Request("2001:db8::1", 443, b""))
        self.assertEqual(request.authority, b"[2001:db8::1]:443")

    def test_reject_malformed_requests(self):
        for line in (b"CONNECT a.example", b"CONNECT a.example:443/path",
                     b"CONNECT user@a.example:443", b"CONNECT a.example:65536",
                     b"GET /relative", b"GET https://a.example", b"GET http://a.example\\x"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                nr.parse_request(line + b" HTTP/1.1" + END)
        for header in (b"Content-Length: -1", b"Content-Length: 1\r\nContent-Length: 2",
                       b"Transfer-Encoding: chunked\r\nContent-Length: 3", b"X: ok\nBad: value"):
            with self.subTest(header=header), self.assertRaises(ValueError):
                nr.parse_request(b"POST http://a.example HTTP/1.1\r\n" + header + END)


class TestDNS(unittest.IsolatedAsyncioTestCase):
    async def test_no_public_lookup_for_local_names_or_other_modes(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", side_effect=socket.gaierror()), \
                patch.object(nr.v6_dns, "resolve", return_value=["2001:db8::1"]) as doh:
            for host in ("printer", "a.Local.", "db.internal", "a.lan", "a.localhost",
                         "home.arpa", "neu.edu.cn", "portal.NEU.edu.cn."):
                with self.subTest(host=host):
                    self.assertEqual(await nr.resolve(host, V6, strict=True), [])
            self.assertEqual(await nr.resolve(SITE.host, V6), [])
            self.assertEqual(await nr.resolve(SITE.host, V4, strict=True), [])
            doh.assert_not_awaited()
            self.assertEqual(await nr.resolve(SITE.host, V6, strict=True), ["2001:db8::1"])
            doh.assert_awaited_once_with(SITE.host)

    async def test_local_aaaa_first_and_native_only(self):
        rows = [(V6, 0, 0, "", (ip, 0, 0, 0)) for ip in
                ("2001:db8::1", "2001:db8::1", "::1", "::ffff:c000:203", "fe80::1",
                 "64:ff9b::c000:203", "2002:c000:203::", "2001:0::1", "ff02::1")]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=rows) as dns, \
                patch.object(nr.v6_dns, "resolve") as doh:
            self.assertEqual(await nr.resolve(SITE.host, V6, strict=True), ["2001:db8::1"])
            self.assertEqual(dns.call_args.kwargs["family"], V6)
            for literal, family in (("192.0.2.3", V6), ("2001:db8::1", V4), ("127.0.0.1", V4)):
                with self.assertRaises(ValueError):
                    await nr.resolve(literal, family, strict=True)
            self.assertEqual(dns.await_count, 1)
            doh.assert_not_awaited()

    async def test_invalid_local_aaaa_triggers_filtered_strict_fallback(self):
        rows = [(V6, 0, 0, "", ("64:ff9b::c000:203", 0, 0, 0))]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=rows), \
                patch.object(nr.v6_dns, "resolve", return_value=["::1", "2001:db8::2"]) as doh:
            self.assertEqual(await nr.resolve(SITE.host, V6, strict=True), ["2001:db8::2"])
            doh.assert_awaited_once_with(SITE.host)


class TestRelay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.object(ssl, "create_default_context"):
            self.relay = nr.Relay()
        self.addAsyncCleanup(self.relay.close)

    async def test_strict_modes_never_fallback(self):
        for mode, family in (("v6", V6), ("v4", V4)):
            await self.relay.switch(mode)
            with patch.object(self.relay, "_original") as original, \
                    patch.object(nr, "resolve", return_value=[]) as lookup:
                with self.assertRaises(OSError):
                    await self.relay.connect(SITE)
                original.assert_not_awaited()
                lookup.assert_awaited_once_with(SITE.host, family, True)

    async def test_strict_modes_check_actual_peer(self):
        for mode, family, ip, other in (("v6", V6, "2001:db8::1", "192.0.2.3"),
                                        ("v4", V4, "192.0.2.3", "2001:db8::1")):
            await self.relay.switch(mode)
            writer = Mock()
            writer.get_extra_info.side_effect = [(ip, 443), (other, 443)]
            request = nr.Request(ip, 443, b"")
            with patch.object(asyncio, "open_connection", return_value=(None, writer)) as dial:
                self.assertEqual(await self.relay.connect(request), (mode, (None, writer)))
                dial.assert_awaited_once_with(ip, 443, family=family)
                with self.assertRaises(OSError):
                    await self.relay.connect(request)
                writer.close.assert_called_once()

    async def test_tunnel_controls_only_new_smart_direct_connections(self):
        await self.relay.switch("smart")
        for policy, family in [("v4", V4), ("dual", V6), ("split", V6), ("v6", V6), ("none", V6)]:
            self.relay.tunnel = policy
            with patch.object(self.relay, "_direct", return_value="ok") as dial:
                await self.relay.connect(SITE)
                dial.assert_awaited_once_with(SITE, family)
        self.relay.tunnel = "v4"
        with patch.object(self.relay, "_direct", side_effect=OSError) as dial:
            with self.assertRaises(OSError):
                await self.relay.connect(SITE)
            dial.assert_awaited_once_with(SITE, V4)
        await self.relay.switch("v6")
        with patch.object(self.relay, "_direct", return_value="ok") as dial:
            await self.relay.connect(SITE)
            dial.assert_awaited_once_with(SITE, V6)

    async def test_smart_direct_ipv6_success_no_ipv4(self):
        await self.relay.switch("smart")
        ip = "2001:db8::1"
        writer = Mock()
        writer.get_extra_info.return_value = (ip, 443, 0, 0)
        with patch.object(nr, "resolve", return_value=[ip]) as lookup, \
                patch.object(asyncio, "open_connection", side_effect=[(None, Mock()), (None, writer)]) as dial:
            self.assertEqual(await self.relay.connect(SITE), ("v6", (None, writer)))
            lookup.assert_awaited_once_with(SITE.host, V6, False)
            self.assertEqual(dial.await_args_list, [
                call(ip, 443, family=V6, ssl=self.relay.tls, server_hostname=SITE.host),
                call(ip, 443, family=V6)])

    async def test_smart_retries_next_ipv6_after_bad_tls(self):
        await self.relay.switch("smart")
        ips = ["2001:db8::1", "2001:db8::2"]
        writer = Mock()
        writer.get_extra_info.return_value = (ips[1], 443, 0, 0)
        with patch.object(nr, "resolve", return_value=ips) as lookup, \
                patch.object(self.relay, "_check_tls", side_effect=[ssl.SSLError(), None]) as tls, \
                patch.object(asyncio, "open_connection", return_value=(None, writer)) as dial:
            self.assertEqual(await self.relay.connect(SITE), ("v6", (None, writer)))
            self.assertEqual(tls.await_args_list, [call(SITE.host, ip) for ip in ips])
            dial.assert_awaited_once_with(ips[1], 443, family=V6)
            lookup.assert_awaited_once_with(SITE.host, V6, False)

    async def test_smart_ipv4_only_after_ipv6_failed_or_cancelled(self):
        await self.relay.switch("smart")
        for hang in (False, True):
            self.relay.retry_v6.clear()
            events = []

            async def direct(request, family):
                events.append(family)
                if family == V6:
                    try:
                        if hang:
                            await asyncio.Event().wait()
                        raise OSError
                    finally:
                        events.append("done")
                return "ipv4"

            with patch.object(nr, "V6_WAIT", 0.03), patch.object(self.relay, "_direct", direct):
                self.assertEqual(await self.relay.connect(SITE), ("v4", "ipv4"))
                self.assertEqual(events, [V6, "done", V4])

    async def test_smart_negative_cache_is_local_and_expires(self):
        await self.relay.switch("smart")
        other = nr.Request("other.example", 443, b"")
        with patch.object(self.relay, "_direct", side_effect=[OSError(), "v4", "v4", "v6", "v6",
                                                              OSError(), "v4", OSError(), "v6"]) as dial:
            for request in (SITE, SITE, other):
                await self.relay.connect(request)
            self.assertEqual(dial.await_args_list, [call(SITE, V6), call(SITE, V4),
                                                    call(SITE, V4), call(other, V6)])
            self.relay.retry_v6[SITE.host, 443, "unknown"] = 0
            self.assertEqual(await self.relay.connect(SITE), ("v6", "v6"))
            self.assertEqual(await self.relay.connect(SITE), ("v4", "v4"))
            self.assertEqual(await self.relay.connect(SITE), ("v6", "v6"))
            self.assertEqual(dial.await_args_list[-2:], [call(SITE, V4), call(SITE, V6)])
            self.assertFalse(self.relay.retry_v6)

    async def test_original_is_the_only_route_in_every_mode(self):
        for mode in ("v6", "smart", "v4"):
            await self.relay.switch(mode, 7897)
            for status in (200, 407, None):
                reader = asyncio.StreamReader()
                writer = Mock(drain=AsyncMock())
                if status:
                    reader.feed_data(f"HTTP/1.1 {status} Test".encode() + END)
                with self.subTest(mode=mode, status=status), \
                        patch.object(self.relay, "_direct") as direct, \
                        patch.object(nr, "resolve") as dns, \
                        patch.object(asyncio, "open_connection", return_value=(reader, writer)) as dial:
                    if status is None:
                        dial.side_effect = ConnectionRefusedError
                    if status == 200:
                        self.assertEqual(await self.relay.connect(SITE), ("original", (reader, writer)))
                    else:
                        with self.assertRaises(OSError):
                            await self.relay.connect(SITE)
                        if status == 407:
                            writer.close.assert_called_once()
                    dial.assert_awaited_once_with("127.0.0.1", 7897)
                    if status:
                        writer.write.assert_called_once_with(
                            b"CONNECT mirror.example:443 HTTP/1.1\r\nHost: mirror.example:443" + END)
                    direct.assert_not_awaited()
                    dns.assert_not_awaited()

    async def test_upstream_timeout_returns_502_without_replaying_http(self):
        await self.relay.switch("smart", 7897)
        reader = asyncio.StreamReader()
        reader.feed_data(b"POST http://mirror.example/ HTTP/1.1\r\nContent-Length: 3" + END + b"abc")
        browser = Mock(is_closing=Mock(return_value=False))
        with patch.object(self.relay, "_original", side_effect=asyncio.TimeoutError) as original, \
                patch.object(self.relay, "_direct", side_effect=OSError) as direct:
            await self.relay._client(reader, browser)
            original.assert_awaited_once()
            direct.assert_not_awaited()
            browser.write.assert_called_once()
            self.assertTrue(browser.write.call_args.args[0].startswith(b"HTTP/1.1 502 "))
            browser.close.assert_called_once()

    async def test_http_upstream_absolute_form_body_once_and_no_connect(self):
        await self.relay.switch("smart", 7897)
        client, remote = asyncio.StreamReader(), asyncio.StreamReader()
        client.feed_data(b"POST http://mirror.example/a?q=1 HTTP/1.1\r\nHost: wrong.example\r\n"
                         b"Proxy-Authorization: secret\r\nContent-Length: 3" + END + b"abc")
        client.feed_eof()
        browser, server = Mock(drain=AsyncMock()), Mock(drain=AsyncMock())

        def reply():
            remote.feed_data(b"HTTP/1.1 204 OK" + END)
            remote.feed_eof()

        server.write_eof.side_effect = reply
        with patch.object(asyncio, "open_connection", return_value=(remote, server)) as dial, \
                patch.object(nr, "resolve") as dns:
            await asyncio.wait_for(self.relay._client(client, browser), 1)
            dial.assert_awaited_once_with("127.0.0.1", 7897)
            dns.assert_not_awaited()
        self.assertEqual(server.write.call_args_list, [
            call(b"POST http://mirror.example/a?q=1 HTTP/1.1\r\nHost: mirror.example\r\n"
                 b"Content-Length: 3\r\nConnection: close" + END), call(b"abc")])
        browser.write.assert_called_once_with(b"HTTP/1.1 204 OK" + END)
        self.assertEqual(self.relay.failed_at, 0)

    async def test_reset_before_first_reply_signals_without_replay(self):
        await self.relay.switch("smart", 7897)
        client, remote = asyncio.StreamReader(), asyncio.StreamReader()
        client.feed_data(b"CONNECT mirror.example:443 HTTP/1.1" + END + b"hello")
        remote.feed_data(b"HTTP/1.1 200 OK" + END)
        browser, server = Mock(drain=AsyncMock()), Mock(drain=AsyncMock())

        def reset(data):
            if data == b"hello":
                remote.set_exception(ConnectionResetError())

        server.write.side_effect = reset
        with patch.object(asyncio, "open_connection", return_value=(remote, server)) as dial:
            await asyncio.wait_for(self.relay._client(client, browser), 1)
            dial.assert_awaited_once_with("127.0.0.1", 7897)
        self.assertEqual(server.write.call_count, 2)
        self.assertGreater(self.relay.failed_at, 0)

    async def test_first_byte_timer_skips_idle_connect_and_preserves_slow_download(self):
        await self.relay.switch("smart", 7897)
        client, remote = asyncio.StreamReader(), asyncio.StreamReader()
        client.feed_data(b"CONNECT mirror.example:443 HTTP/1.1" + END)
        remote.feed_data(b"HTTP/1.1 200 OK" + END)
        browser, server = Mock(drain=AsyncMock()), Mock(drain=AsyncMock())
        ready, sent = asyncio.Event(), asyncio.Event()
        browser.write.side_effect = lambda data: ready.set()
        server.write.side_effect = lambda data: sent.set() if data == b"hello" else None

        async def exchange():
            loop = asyncio.get_running_loop()
            with patch.object(loop, "call_later", wraps=loop.call_later) as timer:
                task = asyncio.create_task(self.relay._client(client, browser))
                await ready.wait()
                ready.clear()
                self.assertFalse(any(c.args[0] == nr.FIRST_REPLY_WAIT for c in timer.call_args_list))
                timer.reset_mock()
                client.feed_data(b"hello")
                await sent.wait()
                timer.assert_called_once()
                delay, expire = timer.call_args.args
                self.assertEqual(delay, nr.FIRST_REPLY_WAIT)
                expire()
                self.assertGreater(self.relay.failed_at, 0)
                remote.feed_data(b"first")
                await ready.wait()
                self.assertFalse(task.done())
                remote.feed_data(b"last")
                remote.feed_eof()
                await task

        with patch.object(asyncio, "open_connection", return_value=(remote, server)):
            await asyncio.wait_for(exchange(), 1)
        self.assertEqual(browser.write.call_args_list[1:], [call(b"first"), call(b"last")])

    async def test_connect_to_original_and_switch_closes_both_ends(self):
        peers = asyncio.Queue()
        server = await asyncio.start_server(lambda r, w: peers.put_nowait((r, w)), "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        await self.relay.switch("smart", server.sockets[0].getsockname()[1])
        port = await self.relay.start()
        client, browser = await asyncio.open_connection("127.0.0.1", port)
        self.addCleanup(browser.close)
        with patch.object(self.relay, "_direct", side_effect=OSError) as direct:
            browser.write(b"CONNECT mirror.example:443 HTTP/1.1\r\nProxy-Authorization: secret" + END + b"hello")
            remote, peer = await asyncio.wait_for(peers.get(), 2)
            self.addCleanup(peer.close)
            direct.assert_not_awaited()
            self.assertEqual(await asyncio.wait_for(remote.readuntil(END), 2),
                             b"CONNECT mirror.example:443 HTTP/1.1\r\nHost: mirror.example:443" + END)
            peer.write(b"HTTP/1.1 200 OK" + END)
            self.assertIn(b" 200 ", await asyncio.wait_for(client.readuntil(END), 2))
            self.assertEqual(await asyncio.wait_for(remote.readexactly(5), 2), b"hello")
            payload = bytes(range(256)) * 1024
            peer.write(payload)
            self.assertEqual(await asyncio.wait_for(client.readexactly(len(payload)), 2), payload)
            self.assertEqual(self.relay.stats["original"], len(payload))
            for upstream in [self.relay.upstream, 60111, 60112]:
                await self.relay.switch("smart", upstream)
                peer.write(b"ping")
                self.assertEqual(await asyncio.wait_for(client.readexactly(4), 2), b"ping")
                browser.write(b"pong")
                self.assertEqual(await asyncio.wait_for(remote.readexactly(4), 2), b"pong")
            with patch.object(self.relay, "_original", return_value="new") as original:
                self.assertEqual(await self.relay.connect(SITE), ("original", "new"))
                original.assert_awaited_once()
                self.assertEqual(self.relay.upstream, 60112)
            direct.assert_not_awaited()
            await asyncio.wait_for(self.relay.switch("v6"), 2)
            self.assertEqual(await asyncio.wait_for(client.read(), 2), b"")
            self.assertEqual(await asyncio.wait_for(remote.read(), 2), b"")
            self.assertFalse(self.relay.tasks)
            self.assertFalse(any(self.relay.stats.values()))


if __name__ == "__main__":
    unittest.main()
