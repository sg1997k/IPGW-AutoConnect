"""离线测试。只运行无权限、替换了所有防火墙命令的 shell。"""
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

import unix_guard as guard


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.policy = guard.Guard()
        self.addCleanup(self.policy.close)

    def test_lazy_and_whitelisted(self):
        with patch.object(self.policy, "_launch") as launch:
            self.assertFalse(self.policy.alive())
            for invalid in ("smart", "v4\n", "v6; exit", None):
                with self.assertRaises(ValueError):
                    self.policy.apply(invalid)
            launch.assert_not_called()

    @patch.object(guard.sys, "platform", "linux")
    @patch.object(os, "geteuid", create=True, return_value=1000)
    @patch.object(os, "access", return_value=True)
    @patch.object(subprocess, "Popen")
    def test_reuse_and_readback(self, popen, *_):
        process = popen.return_value
        process.stdout.read.side_effect = [b"+", b"6", b"k", b"4", b"p", b"."]
        with patch.object(guard.select, "select", return_value=([1], [], [])):
            self.policy.apply("v6")
            self.policy.confirm()
            self.policy.apply("v4")
            self.assertTrue(self.policy.alive())
            self.policy.close()
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[:3], ["/usr/bin/pkexec", "--disable-internal-agent", "/bin/bash"])
        self.assertEqual(set(popen.call_args.kwargs["env"]), {"PATH", "LC_ALL"})
        self.assertEqual([c.args[0] for c in process.stdin.write.call_args_list],
                         [b"6", b"k", b"4", b"p", b"x"])
        self.assertFalse(self.policy.alive())

    @patch.object(guard.sys, "platform", "darwin")
    @patch.object(os, "geteuid", create=True, return_value=1000)
    @patch.object(guard, "_mac_pipe")
    def test_no_switch_on_auth_failure(self, pipe, *_):
        with patch.object(self.policy, "_read", return_value=b""), self.assertRaises(RuntimeError):
            self.policy.apply("v6")
        pipe.return_value.write.assert_not_called()
        self.assertFalse(self.policy.alive())

    def test_cleanup_failure_is_visible(self):
        self.policy.reader = self.policy.writer = Mock()
        self.policy.active = True
        with patch.object(self.policy, "_read", return_value=b"!"), self.assertRaises(RuntimeError):
            self.policy.close()
        self.assertFalse(self.policy.alive())


def _bash():
    if os.name == "posix":
        return "/bin/bash"
    git = shutil.which("git")
    if git:
        shell = Path(git).parent.parent / "usr/bin/sh.exe"
        if shell.is_file():
            return str(shell)


_BASH = _bash()
_MOCK_NFT = r"""
mock_nft() {
    echo "$*" >&2
    case "$*" in
        'list tables') ;;
        'list table inet '*) echo "drop drop drop" ;;
        '-f -') while IFS= read -r line; do echo "$line" >&2; done ;;
        'delete table inet '*) ;;
        *) return 1 ;;
    esac
}
nft=mock_nft
"""
_MOCK_PF = r"""
pf() {
    echo "$*" >&2
    case "$*" in
        '-sr') echo 'anchor "com.apple/*" all' ;;
        '-ss') ;;
        '-v -s Interfaces') echo en0 ;;
        '-si') if [[ -z $token ]]; then echo 'Status: Disabled'; else echo 'Status: Enabled'; fi ;;
        '-E') echo 'Token : 12345' >&2 ;;
        '-X 12345') ;;
        '-a com.apple -s Anchors') if [[ -n $owned ]]; then echo "$anchor"; fi ;;
        "-a $anchor -R -f -") read -r rule; echo "$rule" >&2 ;;
        "-a $anchor -sr") echo 'block drop quick on ! lo0 inet all' ;;
        "-a $anchor -F rules") ;;
        *) return 1 ;;
    esac
}
"""


@unittest.skipUnless(_BASH, "需要 Bash")
class HelperTests(unittest.TestCase):
    def shell(self, backend, *, syntax=False):
        script = guard._script(backend)
        if syntax:
            return [_BASH, "-n", "-c", script]
        script = script.replace("nft=/usr/sbin/nft\n[[ -x $nft ]] || nft=/sbin/nft", _MOCK_NFT)
        script = script.replace('pf() { /sbin/pfctl "$@"; }', _MOCK_PF)
        self.assertNotIn("/sbin/", script)
        return [_BASH, "--noprofile", "--norc", "-p", "-c", script]

    def test_syntax(self):
        for backend in (guard._NFT, guard._PF):
            subprocess.run(self.shell(backend, syntax=True), check=True, timeout=10)

    def simulate(self, backend, commands, expected):
        result = subprocess.run(self.shell(backend), input=commands, capture_output=True, timeout=10)
        self.assertEqual(result.stdout, expected, result.stderr)
        return result.stderr.decode("ascii")

    def test_linux_switch_and_eof(self):
        log = self.simulate(guard._NFT, b"6kp4k", b"+6kp4k.")
        self.assertIn("input iiftype != loopback meta nfproto ipv4 drop", log)
        self.assertIn("output oiftype != loopback meta nfproto ipv6 drop", log)
        self.assertIn("forward meta nfproto ipv6 drop", log)
        self.assertEqual(log.count("create table inet ipgw_"), 1)
        self.assertEqual(log.count("delete table inet ipgw_"), 1)
        self.assertNotIn("flush ruleset", log)

    def test_mac_token_and_scoped_cleanup(self):
        log = self.simulate(guard._PF, b"6kx", b"+6k.")
        self.assertIn("block drop quick on ! lo0 inet all", log)
        self.assertRegex(log, r"-a com.apple/000\.ipgw_[0-9a-f]+ -F rules")
        self.assertIn("-X 12345", log)
        self.assertNotIn("-F states", log)

    def test_mac_already_enabled_and_default_scrub_rule(self):
        pf = _MOCK_PF.replace("Status: Disabled", "Status: Enabled").replace(
            "'-sr')", """'-sr') echo 'scrub-anchor "com.apple/*" all fragment reassemble';""")
        pf = pf.replace("lo0 inet all", "lo0 inet6 all")
        with patch(__name__ + "._MOCK_PF", pf):
            log = self.simulate(guard._PF, b"4x", b"+4.")
        self.assertIn("block drop quick on ! lo0 inet6 all", log)
        self.assertNotIn("-E", log)
        self.assertNotIn("-X", log)

    def test_no_ack_on_install_or_cleanup_failure(self):
        with patch(__name__ + "._MOCK_PF", _MOCK_PF.replace("read -r rule", "return 1")):
            log = self.simulate(guard._PF, b"6", b"+.")
        self.assertIn("-X 12345", log)
        with patch(__name__ + "._MOCK_PF", _MOCK_PF.replace("'-X 12345')", "'-X 12345') return 1")):
            self.simulate(guard._PF, b"6x", b"+6!")

    def test_mac_incompatible_refuses_without_writes(self):
        with patch(__name__ + "._MOCK_PF", _MOCK_PF.replace("'-ss')", "'-ss') echo state")):
            log = self.simulate(guard._PF, b"6", b"+.")
        for action in ("-E", "-X", "-f -", "-F"):
            self.assertNotIn(action, log)

    def test_independent_trial_timeout(self):
        with patch.object(guard, "TRIAL_SECONDS", 2):
            cmd = self.shell(guard._NFT)
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as helper:
            try:
                helper.stdin.write(b"4")
                helper.stdin.flush()
                helper.wait(timeout=8)  # 管道仍开着，但没有确认。
                self.assertEqual(helper.stdout.read(), b"+4.")
            finally:
                if helper.poll() is None:
                    helper.kill()


if __name__ == "__main__":
    unittest.main()
