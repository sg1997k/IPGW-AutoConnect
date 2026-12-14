"""模拟 Unix 命令、进程锁及崩溃。测试不访问桌面设置。"""
import ast
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import unix_proxy as proxy


PORT = 49001
WIFI = "00000000-0000-0000-0000-000000000001"
LAN = "00000000-0000-0000-0000-000000000002"


class ProxyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.platform = SimpleNamespace(platform="linux", executable="/test/python")
        self.enterContext(patch.object(proxy.config, "BASE_DIR", tmp.name))
        self.enterContext(patch.object(proxy, "sys", self.platform))
        self.enterContext(patch.dict(os.environ, XDG_CURRENT_DESKTOP="ubuntu:GNOME"))
        self.enterContext(patch.dict(sys.modules, fcntl=SimpleNamespace(
            LOCK_EX=2, LOCK_NB=4, flock=self.flock)))
        self.enterContext(patch.object(subprocess, "run", side_effect=self.run_command))
        self.lease = proxy.ProxyLease()
        self.addCleanup(self.crash)
        self.writes = []
        self.busy = False
        self.fail = None
        self.linux = {("", "mode"): "none", ("http", "use-authentication"): False,
                      ("http", "host"): "", ("http", "port"): 8080,
                      ("https", "host"): "", ("https", "port"): 0,
                      ("socks", "host"): "", ("ftp", "host"): ""}
        self.primary = WIFI
        self.names = {WIFI: "校园 Wi-Fi", LAN: "USB LAN"}
        self.mac = {"webproxy": ["", 0, False], "securewebproxy": ["", 0, False],
                    "socksfirewallproxy": ["", 0, False]}
        self.auto = self.pac = self.auth = False

    def flock(self, fd, flags):
        if self.busy or self.lease._handle:
            raise BlockingIOError

    def crash(self):
        if self.lease._handle:
            self.lease._handle.close()
        self.lease = proxy.ProxyLease()

    def run_command(self, args, *, input, env, **kwargs):
        self.assertTrue(kwargs["check"])
        self.assertGreater(kwargs["timeout"], 0)
        self.assertNotIn("shell", kwargs)
        if getattr(self.platform, "frozen", False):
            self.assertEqual(env.get("LD_LIBRARY_PATH"), env.get("LD_LIBRARY_PATH_ORIG"))
        if args[0] == "gsettings":
            _, action, schema, key, *values = args
            self.assertNotIn("password", key)
            proto = schema.removeprefix("org.gnome.system.proxy").lstrip(".")
            if action == "set":
                self.record(args)
                self.linux[proto, key] = ast.literal_eval(values[0])
                out = ""
            else:
                self.assertEqual(action, "get")
                value = self.linux[proto, key]
                out = str(value).lower() if isinstance(value, bool) else repr(value)
        elif args[0] == "/usr/sbin/scutil":
            if "Global/IPv4" in input:
                out = f"  PrimaryService : {self.primary}"
            else:
                uuid = input.strip().split("/")[-1]
                out = f"  UserDefinedName : {self.names[uuid]}"
        else:
            self.assertEqual(args[0], "/usr/sbin/networksetup")
            _, option, name, *values = args
            self.assertEqual(name, self.names[WIFI])
            if option == "-getproxyautodiscovery":
                out = "Auto Proxy Discovery: " + ("On" if self.auto else "Off")
            elif option == "-getautoproxyurl":
                out = "URL: (null)\nEnabled: " + ("Yes" if self.pac else "No")
            elif option.startswith("-get"):
                host, port, enabled = self.mac[option[4:]]
                out = (f"Enabled: {'Yes' if enabled else 'No'}\nServer: {host}\nPort: {port}\n"
                       f"Authenticated Proxy Enabled: {int(self.auth)}")
            else:
                self.record(args)
                key = option[4:]
                if key.endswith("state"):
                    self.mac[key[:-5]][2] = values[0] == "on"
                else:
                    self.mac[key] = [values[0], int(values[1]), True]
                out = ""
        return subprocess.CompletedProcess(args, 0, out + "\n")

    def record(self, args):
        self.assertTrue(proxy._path().exists())
        self.writes.append(args)
        if self.fail == len(self.writes):
            raise subprocess.CalledProcessError(1, ["SECRET"])

    def test_linux_round_trip(self):
        self.platform.frozen = True
        self.enterContext(patch.dict(os.environ, LD_LIBRARY_PATH="bundled",
                                     LD_LIBRARY_PATH_ORIG="/system"))
        original = self.linux.copy()
        self.assertIsNone(proxy.current_upstream())
        self.assertTrue(self.lease.acquire(PORT, require_supported=True))
        self.assertEqual(self.linux["", "mode"], "manual")
        self.assertTrue(self.lease.owned())
        self.assertIsNone(proxy.current_upstream())
        self.assertTrue(self.lease.acquire(PORT))
        self.assertFalse(proxy.ProxyLease().recover())
        with self.assertRaises(RuntimeError):
            proxy.ProxyLease().acquire(PORT + 1)
        self.assertTrue(self.lease.restore())
        self.assertFalse(self.lease.restore())
        self.assertEqual(self.linux, original)
        self.assertFalse(proxy._path().exists())

    def test_linux_crash_and_port_validation(self):
        self.linux["", "mode"] = "manual"
        for proto in ("http", "https"):
            self.linux[proto, "host"], self.linux[proto, "port"] = "localhost", 7897
        original = self.linux.copy()
        for port in (False, 0, -1, 65536, "123", 7897):
            with self.assertRaises((RuntimeError, ValueError)):
                self.lease.acquire(port)
        self.assertFalse(self.writes)
        self.assertEqual(proxy.current_upstream(), 7897)
        self.lease.acquire(PORT)
        self.assertEqual(self.lease.upstream, 7897)
        self.assertEqual(proxy.current_upstream(), 7897)
        self.crash()
        self.assertFalse(self.lease.recover(PORT + 1))
        self.assertTrue(self.lease.recover(PORT))
        self.assertEqual(self.linux, original)
        self.assertFalse(self.lease.recover())

    def test_linux_respects_other_settings(self):
        original = self.linux.copy()
        for changes in [{("", "mode"): "auto"}, {("http", "use-authentication"): True},
                        {("socks", "host"): "localhost"},
                        {("", "mode"): "manual", ("http", "host"): "remote.example"},
                        {("", "mode"): "manual", ("http", "host"): "localhost"}]:
            self.linux = original | changes
            self.assertIsNone(proxy.current_upstream())
            with self.assertRaises(RuntimeError):
                self.lease.acquire(PORT)
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP="KDE"), self.assertRaises(RuntimeError):
            self.lease.acquire(PORT)
        self.assertFalse(self.writes)

    def test_linux_preserves_external_port(self):
        self.lease.acquire(PORT)
        self.linux["http", "port"] = 3128
        self.linux["https", "port"] = 3128
        changed = self.linux.copy()
        self.assertFalse(self.lease.owned())
        self.assertFalse(self.lease.restore())
        self.assertEqual(self.linux, changed)

    def test_failed_write_is_rolled_back(self):
        original = self.linux.copy()
        for step in range(1, 6):
            self.fail = len(self.writes) + step
            with self.assertRaises(RuntimeError) as error:
                self.lease.acquire(PORT)
            self.assertNotIn("SECRET", str(error.exception))
            self.assertEqual(self.linux, original)
            self.assertFalse(proxy._path().exists())

    def test_mac_restore_by_original_service_id(self):
        self.platform.platform = "darwin"
        original = deepcopy(self.mac)
        self.assertTrue(self.lease.acquire(PORT))
        self.assertEqual(self.mac["webproxy"], ["127.0.0.1", PORT, True])
        self.assertTrue(self.lease.owned())
        self.primary = LAN
        self.names[WIFI] = "改名后"
        self.assertFalse(self.lease.owned())
        self.crash()
        self.assertTrue(self.lease.recover(PORT))
        self.assertEqual(self.mac, original)

    def test_mac_existing_local_upstream_and_user_change(self):
        self.platform.platform = "darwin"
        self.mac["webproxy"] = ["localhost", 7897, True]
        self.mac["securewebproxy"] = ["127.0.0.1", 7897, True]
        self.assertEqual(proxy.current_upstream(), 7897)
        self.lease.acquire(PORT)
        self.assertEqual(proxy.current_upstream(), 7897)
        self.mac["webproxy"] = ["elsewhere", 3128, True]
        self.assertFalse(self.lease.restore())
        self.assertEqual(self.mac["webproxy"], ["elsewhere", 3128, True])
        self.assertEqual(self.mac["securewebproxy"], ["127.0.0.1", 7897, True])

    def test_mac_unsupported(self):
        self.platform.platform = "darwin"
        for flag in ("pac", "auto", "auth"):
            with patch.object(self, flag, True), self.assertRaises(RuntimeError):
                self.lease.acquire(PORT)
        for server in (["remote", 3128, True], ["localhost", 3128, True]):
            self.mac["webproxy"] = server
            with self.assertRaises(RuntimeError):
                self.lease.acquire(PORT)
        self.assertFalse(self.writes)

    def test_mac_failed_second_write(self):
        self.platform.platform = "darwin"
        original = deepcopy(self.mac)
        self.fail = 2
        with self.assertRaises(RuntimeError):
            self.lease.acquire(PORT)
        self.assertEqual(self.mac, original)
        self.assertFalse(proxy._path().exists())

    def test_mac_user_reenabled_old_server(self):
        self.platform.platform = "darwin"
        self.mac["webproxy"] = ["localhost", 3128, False]
        self.lease.acquire(PORT)
        self.mac["webproxy"] = ["localhost", 3128, True]
        self.crash()
        self.assertFalse(self.lease.recover())
        self.assertEqual(self.mac["webproxy"], ["localhost", 3128, True])
        self.assertEqual(self.mac["securewebproxy"], ["", 0, False])

    def test_partial_restore_continues_and_can_retry(self):
        self.platform.platform = "darwin"
        original = deepcopy(self.mac)
        self.lease.acquire(PORT)
        self.fail = len(self.writes) + 2  # 恢复地址后，关闭开关失败。
        with self.assertRaises(RuntimeError):
            self.lease.restore()
        self.assertEqual(self.mac["securewebproxy"], original["securewebproxy"])
        self.assertTrue(proxy._path().exists())
        self.crash()
        self.lease.recover()
        self.assertEqual(self.mac, original)
        self.assertFalse(proxy._path().exists())

    def test_settings_change_before_activation(self):
        save = proxy._save

        def change(*args):
            save(*args)
            self.linux["", "mode"] = "auto"

        with patch.object(proxy, "_save", change), self.assertRaises(RuntimeError):
            self.lease.acquire(PORT)
        self.assertFalse(self.writes)
        self.assertFalse(proxy._path().exists())

    def test_corrupt_record(self):
        for raw in ("SECRET", json.dumps(["gnome", PORT, {"mode": "SECRET"}, False])):
            proxy._path().write_text(raw, encoding="utf-8")
            with self.assertRaises(RuntimeError) as error:
                self.lease.recover()
            self.assertNotIn("SECRET", str(error.exception))
        self.assertFalse(self.writes)

    def test_watchdog(self):
        for frozen in (False, True):
            self.platform.frozen = frozen
            with patch.object(subprocess, "Popen") as launch:
                self.assertIs(proxy.start_watchdog(PORT), launch.return_value)
                args = launch.call_args.args[0]
                self.assertEqual(args[-3:], ["--proxy-watch", str(os.getpid()), str(PORT)])
                self.assertEqual(args[0], self.platform.executable)
                if not frozen:
                    self.assertEqual(Path(args[1]).name, "app.py")
                self.assertTrue(launch.call_args.kwargs["start_new_session"])
        clash = Mock()
        with patch.dict(sys.modules, clash_link=clash), patch.object(os, "kill",
                side_effect=[None, ProcessLookupError]) as probe, patch.object(proxy.time, "sleep"):
            self.lease.acquire(PORT)
            self.crash()
            proxy.watchdog_main("1234", str(PORT))
            probe.assert_called_with(1234, 0)
            clash.recover_selector.assert_called_once_with()
            self.assertEqual(self.linux["", "mode"], "none")


if __name__ == "__main__":
    unittest.main()
