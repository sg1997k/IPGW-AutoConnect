"""仅在隧道或虚拟 DNS 可能干扰时，尝试从物理网卡读取一次校园网状态。"""
import ctypes as ct
import http.client
import io
import ipaddress
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time

import vpn_policy

# 不使用可能被改写的解析结果作为连接目标。若校方迁移地址，常规查询仍按 DNS 工作。
_HOST = "ipgw.neu.edu.cn"
_IP = "202.118.1.87"
_FAKE = ipaddress.ip_network("198.18.0.0/15")
_LIMIT = 64 * 1024
_dns_busy = threading.Lock()
_next_dns = 0.0


def _left(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _fake_dns(deadline):
    """系统解析可能无视套接字超时。最多保留一个查询，失败或正常地址时限频。"""
    wait = min(0.2, _left(deadline))
    if time.monotonic() < _next_dns or not _dns_busy.acquire(False):
        return False
    fake = False

    def resolve():
        global _next_dns
        nonlocal fake
        try:
            rows = socket.getaddrinfo(_HOST, 80, socket.AF_INET, socket.SOCK_STREAM)
            fake = any(ipaddress.ip_address(row[4][0]) in _FAKE for row in rows)
        except (OSError, ValueError):
            pass
        finally:
            if not fake:
                _next_dns = time.monotonic() + 15
            _dns_busy.release()

    thread = threading.Thread(target=resolve, daemon=True, name="IPGW DNS")
    try:
        thread.start()
    except RuntimeError:
        _dns_busy.release()
        return False
    thread.join(wait)
    return fake


def _affected(deadline):
    lookup = (vpn_policy._windows_lookup() if sys.platform == "win32" else
              vpn_policy._unix_lookup(timeout=min(0.2, _left(deadline) / 4)))
    return lookup(_IP) or all(lookup(ip) for ip in vpn_policy._V4) or _fake_dns(deadline)


def _windows_device():
    """依据 IPv4 默认路由开销和系统硬件标记选择已连接的有线或无线网卡。"""
    u32 = ct.c_uint32

    class Interface(ct.Structure):
        # MIB_IF_ROW2 的固定布局。只使用索引、类型、硬件标记和连接状态。
        _fields_ = [
            ("luid", ct.c_uint64), ("index", u32), ("guid", ct.c_byte * 16),
            ("names", ct.c_wchar * 514), ("length", u32), ("addresses", ct.c_byte * 64),
            ("mtu", u32), ("kind", u32), ("tunnel", u32), ("media", u32 * 4),
            ("flags", ct.c_ubyte), ("status", u32), ("unused", ct.c_uint64 * 32),
        ]

    api = ct.WinDLL("iphlpapi")
    table = api.GetIpForwardTable
    table.argtypes = (ct.c_void_p, ct.POINTER(u32), ct.c_int)
    table.restype = u32
    get = api.GetIfEntry2
    get.argtypes = (ct.POINTER(Interface),)
    get.restype = u32
    size = u32()
    if table(None, ct.byref(size), 0) != 122 or not 4 <= size.value <= 8 * 1024 * 1024:
        return None
    buf = ct.create_string_buffer(size.value)
    if table(buf, ct.byref(size), 0):
        return None
    # MIB_IPFORWARDTABLE = DWORD 行数 + MIB_IPFORWARDROW 数组，每行 14 个 DWORD。
    count, = struct.unpack_from("=I", buf)
    candidates = []
    for i in range(count):
        dest, mask, _, via, index, kind, _, _, _, metric, *_ = struct.unpack_from("=14I", buf, 4 + i * 56)
        if dest or mask or not via or not index or kind != 4:
            continue
        row = Interface(index=index)
        if (not get(ct.byref(row)) and row.status == 1 and row.kind in (6, 71)
                and not row.tunnel and row.flags & 3 == 1):
            candidates.append((metric, index))
    return min(candidates)[1] if candidates else None


def _unix_device(deadline):
    mac = sys.platform == "darwin"
    cmd = (["/usr/sbin/netstat", "-rn", "-f", "inet"] if mac else
           [vpn_policy._ip_tool(), "-4", "route", "show", "default"])
    result = vpn_policy._unix_run(cmd, min(0.3, _left(deadline)))
    if result.returncode:
        return None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] != "default":
            continue
        if mac:
            if "U" in parts[2] and "G" in parts[2] and re.fullmatch(r"en\d+", parts[3]):
                return socket.if_nametoindex(parts[3])
        elif "dev" in parts[:-1] and "linkdown" not in parts:
            name = parts[parts.index("dev") + 1]
            if re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,14}", name):
                path = Path("/sys/class/net") / name
                if (path / "device").exists() and (path / "operstate").read_text().strip() == "up":
                    return name
    return None


def _bind(sock, device):
    # 必须在 connect 前成功绑定。既不修改系统设置，也不在权限失败时降级为普通套接字。
    if sys.platform == "win32":
        sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_UNICAST_IF", 31), struct.pack("!I", device))
    elif sys.platform == "darwin":
        sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), device)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode("ascii") + b"\0")


class _Reply:
    def __init__(self, data):
        self.data = data

    def makefile(self, mode):
        return io.BytesIO(self.data)


def fetch_status(*, timeout: float = 2.0) -> str | None:
    """备用通道只发固定、无 Cookie 的 HTTP 状态查询。账号、登录和注销不经过这里。"""
    if not 0 < timeout <= 10 or sys.platform not in ("win32", "darwin", "linux"):
        return None
    deadline = time.monotonic() + timeout
    try:
        if not _affected(deadline):
            return None
        device = _windows_device() if sys.platform == "win32" else _unix_device(deadline)
        if not device:
            return None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            _bind(sock, device)
            sock.settimeout(_left(deadline))
            sock.connect((_IP, 80))
            stamp = int(time.time() * 1000)
            sock.settimeout(_left(deadline))
            sock.sendall((f"GET /cgi-bin/rad_user_info?callback=cb&_={stamp} HTTP/1.0\r\n"
                          f"Host: {_HOST}\r\nConnection: close\r\n\r\n").encode("ascii"))
            # 在内存中解析，避免慢速分块或超长响应拖住监控线程。
            data = bytearray()
            while len(data) <= _LIMIT:
                sock.settimeout(_left(deadline))
                part = sock.recv(4096)
                if not part:
                    break
                data.extend(part)
            else:
                return None
        with http.client.HTTPResponse(_Reply(data)) as reply:
            reply.begin()
            if reply.status == 200:
                return reply.read().decode("utf-8")
    except (OSError, ValueError, AttributeError, struct.error, ct.ArgumentError, subprocess.SubprocessError,
            http.client.HTTPException, OverflowError):
        pass
    return None
