"""只查询系统会选用的出口，不发探测包，不收集进程、网卡清单或公网 IP。"""
import ctypes as ct
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path


# 分别采样不同前缀，兼容用多条路由接管公网的隧道。
# 选普通公网目的地址，避开 VPN 常单独接管的公共 DNS 地址。
_V4 = ("23.1.1.1", "151.101.1.69")
_V6 = ("2606:4700::6810:1", "2a04:4e42::645")
_TUNNEL = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:u?tun|tap|wg|ppp|ipsec|tailscale|tunl|vpn)(?:\d|[-_. ]|$)"
    r"|wireguard|wintun|openvpn|anyconnect|fortinet|forti(?:ssl|client)|globalprotect|"
    r"\b(?:ikev2|l2tp|sstp|pptp)\b|"
    r"tailscale|zerotier|mihomo|clash|sing[- ]?box|protonvpn|nordlynx|mullvad|warp\b")


def _windows_lookup():
    # IP_ADAPTER_ADDRESSES 的公共前缀，后续字段由系统维护。
    class Adapter(ct.Structure):
        pass

    u32 = ct.c_uint32
    Adapter._fields_ = [
        ("length", u32), ("index", u32), ("next", ct.POINTER(Adapter)),
        ("unused", ct.c_void_p * 6),  # AdapterName 到 DnsSuffix
        ("description", ct.c_wchar_p), ("name", ct.c_wchar_p),
        ("physical", ct.c_ubyte * 8), ("size", u32), ("flags", u32), ("mtu", u32),
        ("kind", u32), ("status", u32), ("index6", u32),
    ]
    lib = ct.WinDLL("iphlpapi")
    get = lib.GetAdaptersAddresses
    get.argtypes = (u32, u32, ct.c_void_p, ct.c_void_p, ct.POINTER(u32))
    get.restype = u32
    best = lib.GetBestInterfaceEx
    best.argtypes = (ct.c_void_p, ct.POINTER(u32))
    best.restype = u32
    size = u32(16384)
    for _ in range(3):
        buf = ct.create_string_buffer(size.value)
        error = get(0, 0x0F, None, buf, ct.byref(size))
        if error != 111:  # ERROR_BUFFER_OVERFLOW
            break
    if error:
        raise OSError
    interfaces = {}
    ptr = ct.cast(buf, ct.POINTER(Adapter))
    while ptr:
        row = ptr.contents
        if row.length >= ct.sizeof(Adapter) and row.status == 1:  # IfOperStatusUp
            tunnel = row.kind == 131 or bool(_TUNNEL.search(f"{row.description} {row.name}"))
            if row.index:
                interfaces[socket.AF_INET, row.index] = tunnel
            if row.index6:
                interfaces[socket.AF_INET6, row.index6] = tunnel
        ptr = row.next

    def lookup(ip):
        ipv6 = ":" in ip
        family = socket.AF_INET6 if ipv6 else socket.AF_INET
        address = socket.inet_pton(family, ip)
        dst = ct.create_string_buffer(struct.pack("=H", family) + bytes(6 if ipv6 else 2)
                                      + address + bytes(4 if ipv6 else 8))
        index = u32()
        if not best(dst, ct.byref(index)):
            return interfaces.get((family, index.value))
        return None

    return lookup


def _unix_run(args, timeout):
    env = dict(os.environ, LC_ALL="C")
    if getattr(sys, "frozen", False):
        env.pop("LD_LIBRARY_PATH", None)
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    return subprocess.run(args, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=timeout, encoding="utf-8", errors="replace")


def _ip_tool():
    tool = shutil.which("ip", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if not tool:
        raise OSError
    return tool


def _unix_lookup(*, timeout=0.5):
    mac = sys.platform == "darwin"
    tool = "/sbin/route" if mac else _ip_tool()

    def lookup(ip):
        args = (["-n", "get", "-inet6" if ":" in ip else "-inet", ip] if mac else
                ["-6" if ":" in ip else "-4", "route", "get", ip])
        result = _unix_run([tool, *args], timeout)
        pattern = r"(?m)^\s*interface:\s*(\S+)" if mac else r"\bdev\s+(\S+)"
        match = re.search(pattern, result.stdout)
        if result.returncode or not match:
            return None
        name = match[1]
        if _TUNNEL.search(name):
            return True
        return not mac and "/" not in name and (Path("/sys/class/net") / name / "tun_flags").exists()

    return lookup


def tunnel_route():
    """只将两个代表性目的地都走隧道的地址族视为广泛接管。"""
    try:
        lookup = _windows_lookup() if sys.platform == "win32" else _unix_lookup()
        v4 = [lookup(ip) for ip in _V4]
        v6 = [lookup(ip) for ip in _V6]
    except (OSError, subprocess.SubprocessError, AttributeError, ct.ArgumentError):
        return "unknown"
    if all(v4) and all(v6):
        return "dual"
    if all(v4) and not any(v6):
        return "v4"
    if all(v6) and not any(v4):
        return "v6"
    if any(v4 + v6):
        return "split"
    return "none" if False in v4 + v6 else "unknown"
