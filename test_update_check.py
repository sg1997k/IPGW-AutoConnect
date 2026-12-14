"""离线验证更新检查，不向 GitHub 发送请求。"""

import json
import unittest
from dataclasses import FrozenInstanceError
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import update_check as uc


class UpdateTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(uc, "build_opener")
        opener = patcher.start()
        self.addCleanup(patcher.stop)
        self.open = opener.return_value.open
        self.read = self.open.return_value.__enter__.return_value.read

    def fetch(self, **changes):
        data = dict(name="IPGW-AutoConnect 1.2.0", tag_name="2026-12-14.1",
                    draft=False, prerelease=False, html_url="https://example.org/")
        data.update(changes)
        self.read.return_value = json.dumps(data).encode()
        return uc.fetch_latest()

    def test_request_and_trusted_page(self):
        release = self.fetch()
        request, = self.open.call_args.args
        self.assertEqual(request.full_url,
                         "https://api.github.com/repos/sg1997k/IPGW-AutoConnect/releases/latest")
        self.assertEqual(self.open.call_args.kwargs, {"timeout": 8})
        self.assertEqual(set(dict(request.header_items())), {"Accept", "User-agent"})
        self.assertEqual(release.version, "1.2.0")
        self.assertEqual(release.url,
                         "https://github.com/sg1997k/IPGW-AutoConnect/releases/tag/2026-12-14.1")
        with self.assertRaises(FrozenInstanceError):
            release.url = "other"

    def test_numeric_order(self):
        release = self.fetch(name="IPGW-AutoConnect 1.3.0", tag_name="2026-12-14")
        for current in ("1.3", "1.3.0", "1.10", "2.0"):
            self.assertFalse(release.is_newer(current))
        self.assertTrue(release.is_newer("1.2.12"))
        self.assertTrue(self.fetch(name=None, tag_name="v1.10.0").is_newer("1.3"))
        with self.assertRaises(uc.UpdateError):
            release.is_newer("unknown")

    def test_invalid_or_unstable(self):
        for changes in (dict(draft=True), dict(prerelease=True), dict(draft=0),
                        dict(name="IPGW-AutoConnect 1.2.0-beta"), dict(name=None),
                        dict(tag_name="v1.2.1"), dict(tag_name="v1.2.0-rc1"),
                        dict(tag_name="2026-02-30"), dict(tag_name="../../other"),
                        dict(tag_name="2026-12-14?redirect=evil"), dict(tag_name=[])):
            with self.subTest(changes=changes), self.assertRaises(uc.UpdateError):
                self.fetch(**changes)

    def test_malformed_or_large(self):
        for payload in (b"[]", b"{}", b"invalid", b"\xff", b" " * (uc._LIMIT + 1)):
            self.read.return_value = payload
            with self.assertRaises(uc.UpdateError):
                uc.fetch_latest()
            self.read.assert_called_with(uc._LIMIT + 1)

    def test_network_errors(self):
        for error, message in ((TimeoutError(), "超时"), (URLError(TimeoutError()), "超时"),
                               (URLError("private"), "无法连接"),
                               (HTTPError("url", 429, "private", {}, None), "限制"),
                               (HTTPError("url", 503, "private", {}, None), "503")):
            self.open.side_effect = error
            with self.assertRaisesRegex(uc.UpdateError, message) as raised:
                uc.fetch_latest()
            self.assertNotIn("private", str(raised.exception))
