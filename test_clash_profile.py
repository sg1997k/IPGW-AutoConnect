"""仅用人工数据模拟 Clash Verge 文件，不访问用户配置或控制接口。"""

import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import yaml

import clash_profile as cp


class ProfileTests(unittest.TestCase):
    def setUp(self):
        platform = patch.object(cp.sys, "platform", "win32")
        platform.start()
        self.addCleanup(platform.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"APPDATA": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(temp.name) / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"
        self.path.parent.mkdir()
        self.pipe = r"\\.\pipe\fake-controller"
        self.nodes = [
            {"name": "alpha4", "type": "ssh", "server": "192.0.2.1"},
            {"name": "alpha6", "type": "ssh", "server": "2001:db8::1"},
            {"name": "beta-4", "type": "hysteria2", "server": "192.0.2.2"},
            {"name": "beta-6", "type": "hysteria2", "server": "2001:db8::2"},
        ]
        self.group = {"name": "候选", "type": "select",
                      "proxies": [n["name"] for n in self.nodes] + ["DIRECT"]}
        self.data = {"mixed-port": 8901, "external-controller-pipe": self.pipe,
                     "mode": "rule", "rules": ["GEOIP,CN,DIRECT", "MATCH,候选"],
                     "proxy-groups": [self.group], "proxies": self.nodes}

    def load(self, port=8901):
        self.path.write_text(yaml.safe_dump(self.data), encoding="utf-8-sig")
        return cp.profile(port)

    def test_match_current_in_either_direction(self):
        profile = self.load()
        self.assertEqual(profile.pipe, self.pipe)
        self.assertEqual(profile.group, self.group["name"])
        for prefix in ("alpha", "beta-"):
            pair = {"v4": prefix + "4", "v6": prefix + "6"}
            for name in pair.values():
                self.assertEqual(profile.pair(name), pair)
        self.assertEqual(profile.pair("DIRECT"), {})
        self.assertEqual(profile.pair("other"), {})
        self.assertNotIn(self.pipe, repr(profile))
        self.assertNotIn("alpha", repr(profile))
        profile.pair("alpha4").clear()
        self.assertEqual(len(profile.pair("alpha4")), 2)

    def test_port_mode_and_local_pipe_are_required(self):
        for port in (0, 8902, "8901", True, 70000):
            self.assertIsNone(self.load(port))
        for key, value in (("mode", "global"), ("mixed-port", "8901"),
                           ("external-controller-pipe", r"\\other\pipe\test"),
                           ("external-controller-pipe", r"\\.\pipe\test\extra"),
                           ("external-controller-pipe", "http://example.invalid"),
                           ("external-controller-pipe", None)):
            with patch.dict(self.data, {key: value}):
                self.assertIsNone(self.load())

    def test_requires_unambiguous_fallback_group(self):
        for rules in ([], ["MATCH,missing"], ["MATCH,候选", "MATCH,候选"],
                      ["MATCH,候选,other"], "MATCH,候选"):
            with patch.dict(self.data, {"rules": rules}):
                self.assertIsNone(self.load())
        self.group["type"] = "url-test"
        self.assertIsNone(self.load())
        self.group["type"] = "select"
        self.data["proxy-groups"].append(dict(self.group))
        self.assertIsNone(self.load())

    def test_no_pair_when_names_type_or_address_disagree(self):
        for change in ({"type": "hysteria2"}, {"server": "192.0.2.100"},
                       {"server": "::ffff:192.0.2.3"}, {"server": "example.invalid"},
                       {"server": None}, {"type": None}):
            with patch.dict(self.nodes[1], change):
                self.assertEqual(self.load().pair("alpha4"), {})
        self.nodes[1]["name"] = "other6"
        self.group["proxies"][1] = "other6"
        self.assertEqual(self.load().pair("alpha4"), {})

    def test_no_cross_group_matching_or_duplicate(self):
        self.group["proxies"].remove("alpha6")
        self.assertEqual(self.load().pair("alpha4"), {})
        self.group["proxies"].extend(["alpha6", "alpha6"])
        self.assertEqual(self.load().pair("alpha4"), {})
        self.group["proxies"].pop()
        self.nodes.append(dict(self.nodes[1]))
        profile = self.load()
        self.assertEqual(profile.pair("alpha4"), {})
        self.assertEqual(len(profile.pair("beta-6")), 2)

    def test_literal_address_precedes_explicit_domain_family(self):
        self.nodes[1]["ip-version"] = "ipv4"
        self.assertTrue(self.load().pair("alpha6"))
        self.nodes[1]["server"] = "example.invalid"
        self.assertFalse(self.load().pair("alpha6"))
        self.nodes[1]["ip-version"] = "ipv6"
        self.assertTrue(self.load().pair("alpha6"))

    def test_unix_profile_paths_and_socket(self):
        home = self.path.parents[1]
        suffix = self.path.relative_to(home)
        endpoint = "/tmp/verge/verge-mihomo.sock"
        self.data["external-controller-unix"] = endpoint
        info = Mock(st_mode=stat.S_IFREG | 0o600, st_size=2048, st_uid=42)
        sock = Mock(st_mode=stat.S_IFSOCK | 0o770, st_uid=0)
        for platform, xdg, root in (("darwin", "", home / "Library/Application Support"),
                                    ("linux", "relative", home / ".local/share"),
                                    ("linux", str(home / "xdg"), home / "xdg")):
            self.path = root / suffix
            self.path.parent.mkdir(parents=True)
            with patch.object(cp.sys, "platform", platform), \
                    patch.object(Path, "home", return_value=home), \
                    patch.dict(os.environ, XDG_DATA_HOME=xdg), \
                    patch.object(cp.os, "getuid", return_value=42, create=True), \
                    patch.object(Path, "lstat", return_value=info), \
                    patch.object(cp.os, "lstat", return_value=sock):
                self.assertEqual(self.load().pipe, endpoint)
                with patch.object(info, "st_mode", stat.S_IFREG | 0o666):
                    self.assertIsNone(self.load())
                with patch.dict(self.data, {"external-controller-unix": None}):
                    self.assertIsNone(self.load())

    @patch.object(cp.sys, "platform", "linux")
    @patch.object(cp.os, "getuid", return_value=42, create=True)
    def test_unix_endpoint_rejects_nonlocal_or_untrusted(self, uid):
        path = "/tmp/controller.sock"
        info = Mock(st_mode=stat.S_IFSOCK | 0o700, st_uid=42)
        with patch.object(cp.os, "lstat", return_value=info) as check:
            for value in [None, 42, "http://example.com", "//other/path", "relative",
                          "/tmp/../bad", "/tmp/\0bad", "/" + "长" * 40]:
                self.assertFalse(cp.local_socket(value))
            check.assert_not_called()
            self.assertTrue(cp.local_socket(path))
            info.st_uid = 1001
            self.assertFalse(cp.local_socket(path))
            info.st_uid = 42
            for mode in (stat.S_IFLNK, stat.S_IFREG, stat.S_IFIFO):
                info.st_mode = mode
                self.assertFalse(cp.local_socket(path))

    def test_invalid_or_unavailable_config_is_ignored(self):
        self.assertIsNone(cp.profile(8901))
        for raw in (b"[]", b"!!python/object:unknown {}", b"\xff", b"foo: [broken"):
            self.path.write_bytes(raw)
            self.assertIsNone(cp.profile(8901))
            self.assertEqual(self.path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
