import json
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


class TaskTests(unittest.TestCase):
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
        self.assertIn(r"""-Argument '"C:\it''s here\app.py" --headless'""", ps)
        self.assertIn(r"-WorkingDirectory 'C:\it''s here'", ps)
        for result in ((1, "TASK_INSTALLED"), (0, "TASK_ERROR: TASK_INSTALLED")):
            run.return_value = result
            self.assertFalse(config.task_install()[0])


if __name__ == "__main__":
    unittest.main()
