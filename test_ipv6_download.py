"""只模拟 DNS、套接字和 TLS，保留真实的 HTTP 解析和临时文件操作。"""

import hashlib
import io
import os
import socket
import ssl
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import call, patch

import ipv6_download as dl


URL = "https://a.example/file.iso?token=private-token#fragment"
IP = "2a00:1234::42"
ADDRESS = (IP, 443, 0, 0)
V1 = {"ETag": '"v1"', "Accept-Ranges": "bytes", "Content-Length": 6}


class TestDownload(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.target = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "file.iso"
        self.part, self.meta = dl._partial(self.target)
        self.dns = stack.enter_context(patch.object(socket, "getaddrinfo"))
        self.dns.return_value = [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ADDRESS)]
        self.socket = stack.enter_context(patch.object(socket, "socket"))
        self.raw = self.socket.return_value
        self.raw.getpeername.return_value = ADDRESS
        self.tls = stack.enter_context(patch.object(ssl.SSLContext, "wrap_socket", autospec=True))
        self.replies = []
        self.tls.return_value.makefile.side_effect = lambda mode: self.replies.pop(0)

    def reply(self, status=200, data=b"", **headers):
        lines = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
        head = f"HTTP/1.1 {status} Test\r\nConnection: close\r\n{lines}\r\n"
        stream = io.BytesIO(head.encode("ascii") + data)
        self.replies.append(stream)
        return stream

    def request(self, index=-1):
        return self.tls.return_value.sendall.call_args_list[index].args[0]

    def test_direct_ipv6_tls_on_every_hop(self):
        self.reply(302, Location="/redirect")
        self.reply(307, Location="https://b.example/file")
        self.reply(206, b"a", **{"Content-Range": "bytes 0-0/6", "Content-Length": 1, "ETag": '"v1"'})
        with patch.dict(os.environ, HTTPS_PROXY="http://proxy.example", ALL_PROXY="http://proxy.example"):
            route = dl.probe(URL)
        self.assertEqual(route, dl.Route("b.example", IP, 2, 6, True))
        self.assertNotIn("private-token", repr(route))
        for i, host in enumerate(("a.example", "a.example", "b.example")):
            self.assertEqual(self.dns.call_args_list[i],
                             call(host, 443, socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP))
            self.assertEqual(self.socket.call_args_list[i], call(socket.AF_INET6, socket.SOCK_STREAM))
            self.assertEqual(self.raw.setsockopt.call_args_list[i],
                             call(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1))
            ctx = self.tls.call_args_list[i].args[0]
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertEqual(self.tls.call_args_list[i].kwargs["server_hostname"], host)
            self.assertIn(b"Range: bytes=0-0\r\n", self.request(i))
        self.assertIn(b"GET /file.iso?token=private-token HTTP/1.1", self.request(0))
        self.assertNotIn(b"private-token", self.request())

    def test_no_ipv4_fallback_or_transition_addresses(self):
        for host in ("192.0.2.1", "[::ffff:192.0.2.1]", "[64:ff9b::1]", "[2002:c000:201::1]",
                     "[2001::1]", "[fe80::1]", "[::1]", "[fd00::1]"):
            with self.subTest(host=host), self.assertRaises(dl.DownloadError):
                dl.probe(f"https://{host}/file")
        self.dns.assert_not_called()
        for family, ip in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "::ffff:192.0.2.1")):
            self.dns.return_value = [(family, 1, 6, "", (ip, 443))]
            with self.assertRaises(dl.DownloadError):
                dl.probe(URL)
        self.dns.side_effect = socket.gaierror(URL)
        with self.assertRaises(dl.DownloadError) as raised:
            dl.probe(URL)
        self.assertNotIn("private-token", str(raised.exception))
        self.socket.assert_not_called()

    def test_recheck_connected_peer(self):
        self.raw.getpeername.return_value = ("::ffff:192.0.2.1", 443)
        with self.assertRaises(dl.DownloadError):
            dl.probe(URL)
        self.tls.assert_not_called()
        self.raw.close.assert_called()

    def test_redirect_rejects_downgrade_ipv4_and_credentials(self):
        for dest in ("http://b.example", "https://192.0.2.1", "https://user:private-token@b.example"):
            self.reply(302, Location=dest)
            with self.subTest(dest=dest), self.assertRaises(dl.DownloadError):
                dl.probe(URL)
        self.assertEqual(self.socket.call_count, 3)

    def test_certificate_failure_does_not_leak_url(self):
        self.tls.side_effect = ssl.SSLCertVerificationError(URL)
        with self.assertRaisesRegex(dl.DownloadError, "证书") as raised:
            dl.probe(URL)
        self.assertNotIn("private-token", str(raised.exception))
        self.raw.close.assert_called()

    def test_ignored_range_reads_only_one_byte(self):
        stream = self.reply(200, b"abcdef", **V1)
        with patch.object(stream, "read", wraps=stream.read) as read:
            route = dl.probe(URL)
        self.assertEqual((route.total, route.resumable), (6, False))
        read.assert_called_once_with(1)
        self.assertTrue(stream.closed)

    def test_probe_needs_valid_range_and_strong_etag_to_resume(self):
        self.reply(206, b"a", **{"Content-Range": "bytes 0-0/6", "ETag": 'W/"v1"'})
        self.assertFalse(dl.probe(URL).resumable)
        self.reply(206, b"a", **{"Content-Range": "bytes 1-1/6", "ETag": '"v1"'})
        with self.assertRaises(dl.DownloadError):
            dl.probe(URL)

    def test_bad_response_is_never_published_or_echoed(self):
        for status, headers in ((403, {}), (200, {"Content-Type": "text/html; charset=utf-8"}),
                                (200, {"Content-Encoding": "gzip"}), (200, {"Content-Length": 100}),
                                (206, {"Content-Range": "bytes 1-3/4"})):
            self.reply(status, b"private-token", **headers)
            with self.subTest(status=status, headers=headers), self.assertRaises(dl.DownloadError) as raised:
                dl.download(URL, self.target)
            self.assertNotIn("private-token", str(raised.exception))
            self.assertEqual(list(self.target.parent.iterdir()), [])

    def interrupted(self):
        self.reply(200, b"abc", **V1)
        with self.assertRaises(dl.DownloadError):
            dl.download(URL, self.target)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), b"abc")
        self.assertNotIn("private-token", self.meta.read_text(encoding="utf-8"))

    def test_resume_hashes_complete_file_and_removes_metadata(self):
        self.interrupted()
        self.reply(206, b"def", **{"Content-Range": "bytes 3-5/6", "ETag": '"v1"', "Content-Length": 3})
        digest = hashlib.sha256(b"abcdef").hexdigest()
        result = dl.download(URL, self.target, expected_sha256=digest.upper())
        self.assertIn(b"Range: bytes=3-\r\n", self.request())
        self.assertIn(b'If-Range: "v1"\r\n', self.request())
        self.assertEqual((result.sha256, result.size), (digest, 6))
        self.assertEqual(self.target.read_bytes(), b"abcdef")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_resume_rejects_changed_or_wrong_range_before_append(self):
        self.interrupted()
        for status, span, tag in ((200, None, '"v1"'), (206, "bytes 3-5/6", '"v2"'),
                                  (206, "bytes 2-5/6", '"v1"'), (206, "bytes 3-6/7", '"v1"')):
            self.reply(status, b"def", **({"Content-Range": span, "ETag": tag} if span else V1))
            with self.subTest(span=span, tag=tag), self.assertRaises(dl.DownloadError):
                dl.download(URL, self.target)
            self.assertEqual(self.part.read_bytes(), b"abc")
            self.assertFalse(self.target.exists())
        self.reply(302, Location="https://b.example/file")
        self.reply(206, b"def", **{"Content-Range": "bytes 3-5/6", "ETag": '"v1"'})
        with self.assertRaises(dl.DownloadError):
            dl.download(URL, self.target)
        self.assertEqual(self.part.read_bytes(), b"abc")

    def test_checksum_mismatch_discards_even_resumable_file(self):
        self.reply(200, b"abcdef", **V1)
        with self.assertRaisesRegex(dl.DownloadError, "SHA-256"):
            dl.download(URL, self.target, expected_sha256="0" * 64)
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_validator_only_sent_to_original_file_server(self):
        self.reply(302, Location="https://b.example/file")
        self.interrupted()
        self.assertTrue(dl.can_resume(URL, self.target))
        self.reply(302, Location="https://b.example/file")
        self.reply(206, b"def", **{"Content-Range": "bytes 3-5/6", "ETag": '"v1"'})
        dl.download(URL, self.target)
        self.assertNotIn(b"If-Range", self.request(-2))
        self.assertIn(b"If-Range", self.request())
        self.assertFalse(dl.can_resume(URL, self.target))

    def test_no_length_needs_chunk_framing_or_checksum(self):
        self.reply(200, b"abc")
        with self.assertRaisesRegex(dl.DownloadError, "SHA-256"):
            dl.download(URL, self.target)
        self.assertFalse(self.target.exists())
        self.reply(200, b"abc")
        dl.download(URL, self.target, expected_sha256=hashlib.sha256(b"abc").hexdigest())
        self.assertEqual(self.target.read_bytes(), b"abc")

    def test_cancel_before_request_and_on_first_progress(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(dl.Cancelled):
            dl.download(URL, self.target, stop=stop)
        self.dns.assert_not_called()
        stop.clear()
        self.reply(200, b"abcdef", **V1)
        with self.assertRaises(dl.Cancelled):
            dl.download(URL, self.target, stop=stop, progress=lambda _: stop.set())
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_cancel_during_last_read_or_disk_flush_prevents_publication(self):
        stop = threading.Event()
        stream = self.reply(200, b"abc")
        read = stream.read

        def cancel_at_eof(size):
            data = read(size)
            if not data:
                stop.set()
            return data

        with patch.object(stream, "read", side_effect=cancel_at_eof), self.assertRaises(dl.Cancelled):
            dl.download(URL, self.target, stop=stop)
        self.assertEqual(list(self.target.parent.iterdir()), [])
        stop.clear()
        self.reply(200, b"abcdef", **V1)
        with patch.object(os, "fsync", side_effect=lambda _: stop.set()), self.assertRaises(dl.Cancelled):
            dl.download(URL, self.target, stop=stop)
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_existing_target_before_or_during_transfer_is_preserved(self):
        self.target.write_bytes(b"original")
        with self.assertRaises(dl.DownloadError):
            dl.download(URL, self.target)
        self.dns.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"original")
        self.target.unlink()
        self.reply(200, b"abcdef", **V1)
        with self.assertRaises(dl.DownloadError):
            dl.download(URL, self.target, progress=lambda _: self.target.write_bytes(b"other"))
        self.assertEqual(self.target.read_bytes(), b"other")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_mirror_only_maps_known_public_paths(self):
        source = "https://releases.ubuntu.com/24.04/file.iso"
        self.assertEqual(dl.mirror_url(source),
                         "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/24.04/file.iso")
        for url in (URL, source + "?token=private-token", source + "#fragment",
                    source.replace("24.04", ".."), source.replace("releases", "user@releases")):
            self.assertIsNone(dl.mirror_url(url))
        self.assertEqual(dl.suggested_name(URL), "file.iso")
        self.assertEqual(dl.suggested_name("https://a.example/CON.txt"), "download.bin")


if __name__ == "__main__":
    unittest.main()
