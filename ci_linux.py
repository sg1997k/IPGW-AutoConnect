"""Integration checks run only on an isolated GitHub-hosted Linux runner."""
import os
import subprocess
import tempfile
from unittest.mock import patch

import config
import unix_guard
import unix_proxy


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_OS") != "Linux":
        raise SystemExit("Requires a Linux CI runner")
    # A private GSettings keyfile instead of any logged-in session's dconf database.
    with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, HOME=tmp, XDG_CONFIG_HOME=tmp, XDG_CURRENT_DESKTOP="GNOME",
            GSETTINGS_BACKEND="keyfile", DBUS_SESSION_BUS_ADDRESS="disabled:"), \
            patch.object(config, "BASE_DIR", tmp):
        lease = unix_proxy.ProxyLease()
        before = unix_proxy._read("gnome")
        try:
            lease.acquire(47325, require_supported=True)
            assert lease.owned() and lease.upstream is None
        finally:
            lease.restore()
        assert unix_proxy._read("gnome") == before
        print("GNOME settings restored")
    # Generate the actual initial rules by capturing stdin. Never apply a firewall change.
    capture = r'''
capture_nft() {
    if [[ $1 == -f ]]; then cat >&3; return 1; fi
}
nft=capture_nft
id=ci
owned=
install_filter 3>&1
'''
    for mode in ("4", "6"):
        source = f"cmd={mode}\nid=ci\n" + unix_guard._NFT + capture
        rules = subprocess.run(["/bin/bash", "-c", source], capture_output=True).stdout
        if not rules.startswith(b"create table inet ipgw_ci") or rules.count(b"drop") != 3:
            raise RuntimeError("Missing nftables rules")
        subprocess.run(["sudo", "-n", "/usr/sbin/nft", "--check", "--file", "-"],
                       input=rules, check=True)
        print("nftables rules accepted for IPv" + mode)


if __name__ == "__main__":
    main()
