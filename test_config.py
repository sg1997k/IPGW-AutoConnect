import json
import os
import plistlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.json"
        location = patch.object(config, "CONFIG_PATH", str(self.path))
        location.start()
        self.addCleanup(location.stop)

    def test_roundtrip(self):
        expected = dict(config.DEFAULT, username="测试", password=" 'abc ", ac_id=2,
                        interval_minutes=8, autostart=False, minimize_to_tray=False)
        config.save(dict(expected, unused=True))
        self.assertEqual(json.loads(self.path.read_text("utf-8")), expected)
        self.assertEqual(config.load(), expected)

    def test_missing_or_corrupt_file(self):
        self.assertEqual(config.load(), config.DEFAULT)
        for content in (b"\xff", b"{", b"[]", b"null"):
            self.path.write_bytes(content)
            self.assertEqual(config.load(), config.DEFAULT)
            self.assertEqual(self.path.read_bytes(), content)

    def test_invalid_fields_keep_valid_values(self):
        for interval in (None, [], False, "bad", -1, 0, float("inf"),
                         float("nan"), config.MAX_INTERVAL_MINUTES + 1):
            with self.subTest(interval=interval):
                data = dict(username="u", password=[], interval_minutes=interval,
                            ac_id="2", minimize_to_tray=False, autostart="no")
                self.path.write_text(json.dumps(data), encoding="utf-8-sig")
                self.assertEqual(config.load(), dict(config.DEFAULT, username="u",
                                                     ac_id=2, minimize_to_tray=False))

    def test_invalid_save_preserves_previous_file(self):
        config.save(dict(username="old"))
        with self.assertRaises(TypeError):
            config.save(None)
        self.assertEqual(config.load()["username"], "old")

    def test_write_failures_leave_original_and_no_temp_file(self):
        self.path.write_bytes(b'{"username":"old"}')
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation):
                with patch.object(config.os, operation, side_effect=OSError("failed")):
                    with self.assertRaises(OSError):
                        config.save(dict(username="new"))
                self.assertEqual(self.path.read_bytes(), b'{"username":"old"}')
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_replace_only_after_complete_write(self):
        config.save(dict(username="old"))
        replace = config.os.replace

        def check_before_replace(src, dst):
            self.assertEqual(Path(src).parent, self.path.parent)
            self.assertEqual(Path(dst), self.path)
            self.assertEqual(config.load()["username"], "old")
            self.assertEqual(json.loads(Path(src).read_text("utf-8"))["username"], "new")
            replace(src, dst)

        with patch.object(config.os, "replace", side_effect=check_before_replace) as mocked:
            config.save(dict(username="new", interval_minutes="5"))
            mocked.assert_called_once()
        self.assertEqual(config.load()["interval_minutes"], 5)


class UnixTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.base = self.home / "xdg/ipgw-autoconnect"
        self.state = self.base / "update.json"
        self.account = self.base / "config.json"
        for item in (
            patch.object(config, "IS_WINDOWS", False),
            patch.object(config.sys, "platform", "linux"),
            patch.object(config.sys, "frozen", True, create=True),
            patch.object(Path, "home", return_value=self.home),
            patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home / "xdg")),
            patch.object(config, "CONFIG_PATH", str(self.account)),
            patch.object(config, "UPDATE_PATH", str(self.state)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_private_files_only_created_on_write(self):
        self.assertEqual(config._base_dir(), self.base)
        self.assertEqual(config.load(), config.DEFAULT)
        self.assertIsNone(config.update_value("LastUpdateCheck"))
        self.assertFalse(config.task_exists())
        self.assertEqual(list(self.home.iterdir()), [])
        config.save(dict(username="u", password="secret"))
        original = self.account.read_bytes()
        config.remember_update("LastUpdateCheck", 123)
        config.remember_update("NotifiedVersion", "1.2.3")
        self.assertEqual(config.update_value("LastUpdateCheck"), 123)
        self.assertEqual(config.update_value("NotifiedVersion"), "1.2.3")
        self.assertNotIn(b"secret", self.state.read_bytes())
        self.assertEqual(self.account.read_bytes(), original)
        if os.name == "posix":
            self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)
            for file in (self.account, self.state):
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_update_errors_are_nonfatal(self):
        self.base.mkdir(parents=True)
        self.state.write_bytes(b"{")
        self.assertIsNone(config.update_value("LastUpdateCheck"))
        with patch.object(config.os, "replace", side_effect=PermissionError("read only")):
            config.remember_update("LastUpdateCheck", 123)
            self.assertEqual(config.task_install(), (False, "read only"))
        self.assertFalse(config.task_exists())
        self.assertEqual(self.state.read_bytes(), b"{")
        self.assertFalse(self.account.exists())

    @patch.object(config.sys, "platform", "darwin")
    @patch.object(config.sys, "executable", "/Applications/IPGW Tray.app/Contents/MacOS/tray")
    def test_launch_agent(self):
        self.assertEqual(config._base_dir(), self.home / "Library/Application Support/IPGW-AutoConnect")
        self.assertTrue(config.task_install()[0])
        path = self.home / "Library/LaunchAgents/org.ipgw.autoconnect.plist"
        agent = plistlib.loads(path.read_bytes())
        self.assertEqual(agent["Label"], path.stem)
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual(agent["ProgramArguments"], [config.sys.executable, "--minimized"])
        self.assertTrue(config.task_exists())
        self.assertTrue(config.task_remove()[0])
        self.assertFalse(path.exists())

    @patch.object(config.sys, "executable", '/opt/校园网 100%/$A"b')
    def test_xdg_autostart(self):
        self.assertTrue(config.autostart_enable())
        path = self.home / "xdg/autostart/ipgw-autoconnect.desktop"
        entry = path.read_text(encoding="utf8")
        self.assertIn("[Desktop Entry]\nType=Application\n", entry)
        self.assertIn(r'Exec="/opt/校园网 100%%/\\$A\\"b" "--minimized"', entry)
        self.assertTrue(config.autostart_enabled())
        self.assertTrue(config.autostart_disable())
        self.assertFalse(path.exists())
        self.assertTrue(config.task_remove()[0])

    @patch.object(config.sys, "frozen", False)
    def test_source_uses_real_script_and_relative_xdg_is_ignored(self):
        with patch.dict(os.environ, XDG_CONFIG_HOME="relative"):
            self.assertEqual(config._base_dir(), self.home / ".config/ipgw-autoconnect")
            self.assertEqual(config._startup_path(), self.home / ".config/autostart/ipgw-autoconnect.desktop")
        with patch.object(config.sys, "platform", "darwin"):
            args = plistlib.loads(config._startup_data())["ProgramArguments"]
            script = Path(config.__file__).absolute().with_name("app.py")
            self.assertEqual(args, [config.sys.executable, str(script), "--minimized"])


@patch.object(config, "IS_WINDOWS", True)
class TaskTests(unittest.TestCase):
    @patch.object(config, "winreg", create=True)
    def test_update_registry(self, reg):
        reg.QueryValueEx.return_value = (42, reg.REG_QWORD)
        self.assertEqual(config.update_value("LastUpdateCheck"), 42)
        reg.OpenKey.assert_called_once_with(reg.HKEY_CURRENT_USER, r"Software\IPGW-AutoConnect")
        config.remember_update("LastUpdateCheck", 42)
        key = reg.CreateKeyEx.return_value.__enter__.return_value
        reg.SetValueEx.assert_called_once_with(key, "LastUpdateCheck", 0, reg.REG_QWORD, 42)
        config.remember_update("NotifiedVersion", "1.2.3")
        reg.SetValueEx.assert_called_with(key, "NotifiedVersion", 0, reg.REG_SZ, "1.2.3")

    @patch.object(config, "_run")
    def test_remove_uses_exit_status(self, run):
        run.return_value = (1, "denied")
        self.assertEqual(config.task_remove(), (False, "denied"))
        run.assert_called_once_with(["schtasks", "/delete", "/tn", config.TASK_NAME, "/f"])
        run.return_value = (0, "ok")
        self.assertTrue(config.task_remove()[0])

    @patch.object(config.sys, "frozen", False, create=True)
    @patch.object(config.sys, "executable", r"C:\O'Brien\python.exe")
    @patch.object(config, "BASE_DIR", r"C:\it's here")
    @patch.object(config.os.path, "exists", return_value=False)
    @patch.object(config, "_run")
    def test_install_escapes_paths_and_checks_result(self, run, exists):
        run.return_value = (0, "TASK_INSTALLED")
        self.assertTrue(config.task_install()[0])
        ps = run.call_args.args[0][-1]
        self.assertIn(r"-Execute 'C:\O''Brien\python.exe'", ps)
        script = os.path.join(r"C:\it''s here", "app.py")
        self.assertIn(f"""-Argument '"{script}" --headless'""", ps)
        self.assertIn(r"-WorkingDirectory 'C:\it''s here'", ps)
        for result in ((1, "TASK_INSTALLED"), (0, "TASK_ERROR: TASK_INSTALLED")):
            run.return_value = result
            self.assertFalse(config.task_install()[0])


if __name__ == "__main__":
    unittest.main()
