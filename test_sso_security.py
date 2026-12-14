"""离线测试。所有登录和注销请求都交给模拟的 opener。"""

import base64
import io
import ssl
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import sso_core as core


FORM = '<input name="lt" value="lt-test"><input name="execution" value="e2s3">'
CALLBACK = core.SERVICE + "&ticket=ST-sample%2Bvalue%26more#ignored"


class Reply(io.BytesIO):
    def __init__(self, text="", url=core.SSO):
        super().__init__(text.encode())
        self.url = url

    def geturl(self):
        return self.url


class TestSsoSecurity(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.enterContext(patch.object(core, "_make_opener", return_value=self.opener))

    def submit(self, *replies, password="test-only"):
        self.opener.reset_mock()
        self.opener.open.side_effect = replies
        result = core.login("sample", password, ac_id=2)
        self.assertEqual(self.opener.open.call_count, len(replies))
        for reply in replies:
            if isinstance(reply, Reply):
                self.assertTrue(reply.closed)
        return result

    def test_tls_checks_chain_and_hostname(self):
        ctx = core._ssl_ctx()
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_rsa_uses_secure_nonzero_padding(self):
        # 用指数 1 直接观察测试数据的 PKCS#1 v1.5 编码。
        for value in (0, 254):
            with self.subTest(value=value), patch.object(core.secrets, "randbelow", return_value=value) as rng:
                encoded = core.rsa_encrypt(b"abc", 2**112 - 1, 1)
                self.assertEqual(base64.b64decode(encoded),
                                 b"\x00\x02" + bytes([value + 1]) * 8 + b"\x00abc")
                self.assertEqual(rng.call_count, 8)
                rng.assert_called_with(255)

    def test_login_form_and_ticket(self):
        result = self.submit(Reply(FORM), Reply(url=CALLBACK), Reply('{"code":0}'))
        self.assertEqual(result, (True, "登录成功"))
        first, submit, api = (call.args[0] for call in self.opener.open.call_args_list)
        self.assertTrue(first.full_url.startswith(core.SSO + "/tpass/login?"))
        self.assertEqual(first.full_url, submit.full_url)
        fields = parse_qs(submit.data.decode())
        self.assertTrue(fields.pop("rsa")[0])
        self.assertEqual(fields, {"lt": ["lt-test"], "execution": ["e2s3"],
                                  "ul": ["6"], "pl": ["9"], "_eventId": ["submit"]})
        parts = urlsplit(api.full_url)
        self.assertEqual((parts.hostname, parts.path), (core.PORTAL, "/v1/srun_portal_sso"))
        self.assertEqual(parse_qs(parts.query), {"ac_id": ["2"], "ticket": ["ST-sample+value&more"]})
        self.assertEqual(parse_qs(urlsplit(api.get_header("Referer")).query), {"ac_id": ["2"]})
        self.assertNotIn("ST-sample", str(api.header_items()))

    def test_verification_page_and_already_online(self):
        result = self.submit(Reply(FORM), Reply("智慧东大"), Reply(url=CALLBACK),
                             Reply('{"code":1,"message":"ip_already_online_error"}'))
        self.assertEqual(result, (True, "已经在线"))

    def test_invalid_ticket_never_reaches_api(self):
        for url in (core.SSO + "?ticket=ST-sample", core.SERVICE + "#ticket=ST-sample",
                    core.SERVICE + "&ticket=a&ticket=b", core.SERVICE + "&ticket="):
            with self.subTest(url=url):
                ok, message = self.submit(Reply(FORM), Reply("密码错误 ST-sample", url))
                self.assertFalse(ok)
                self.assertIn("密码错误", message)
                self.assertNotIn("ST-sample", message)

    def test_certificate_error_is_safe_and_stops_submission(self):
        ok, message = self.submit(URLError(ssl.SSLCertVerificationError(CALLBACK)))
        self.assertFalse(ok)
        self.assertIn("证书", message)
        self.assertNotIn("ST-sample", message)

    def test_network_errors_hide_urls_and_close_http_errors(self):
        for prefix in ([], [Reply(FORM)], [Reply(FORM), Reply("智慧东大")],
                       [Reply(FORM), Reply(url=CALLBACK)]):
            with self.subTest(stage=len(prefix)):
                stream = io.BytesIO()
                error = HTTPError(CALLBACK, 500, CALLBACK, {}, stream)
                ok, message = self.submit(*prefix, error)
                self.assertFalse(ok)
                self.assertNotIn("ST-sample", message)
                self.assertTrue(stream.closed)

    def test_invalid_and_rejected_replies_do_not_echo_content(self):
        for text in ("ST-sample", '["ST-sample"]', '{"code":false}', '{"code":1,"extra":"ST-sample"}',
                     '{"code":1,"message":"ST-sample"}'):
            with self.subTest(text=text):
                ok, message = self.submit(Reply(FORM), Reply(url=CALLBACK), Reply(text))
                self.assertFalse(ok)
                self.assertNotIn("ST-sample", message)

    def test_interrupted_response_is_closed(self):
        interrupted = Reply()
        interrupted.read = Mock(side_effect=TimeoutError(CALLBACK))
        ok, message = self.submit(Reply(FORM), interrupted)
        self.assertFalse(ok)
        self.assertIn("超时", message)
        self.assertNotIn("ST-sample", message)

    def test_long_input_is_rejected_before_post(self):
        ok, message = self.submit(Reply(FORM), password="x" * 300)
        self.assertFalse(ok)
        self.assertIn("长度", message)

    def test_logout_does_not_expose_network_exception(self):
        self.opener.open.side_effect = URLError(CALLBACK)
        with patch.object(core, "local_ip", return_value="192.0.2.1"):
            result = core.logout()
        self.assertEqual(result["error"], "request_failed")
        self.assertNotIn("ST-sample", str(result))


if __name__ == "__main__":
    unittest.main()
