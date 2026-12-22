"""仅监听本机的 HTTP / HTTPS CONNECT 代理。路由决策发生在发送任何应用数据之前。"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import v6_dns

MODES = ("v6", "smart", "v4")
LABELS = {"v6": "强制 IPv6", "smart": "智能选择", "v4": "强制 IPv4"}
MAX_HEADER = 64 * 1024
# 留足一次系统解析、首个地址探测超时、第二个地址握手及实际建连的时间。
V6_WAIT = 7
V4_WAIT = 7
FIRST_REPLY_WAIT = 10
LOCAL_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".lan", ".home.arpa", ".neu.edu.cn")
NAT64 = ipaddress.ip_network("64:ff9b::/96")


@dataclass(frozen=True)
class Request:
    host: str
    port: int
    header: bytes  # CONNECT 不向实际服务器发送代理头

    @property
    def authority(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}".encode("ascii")


def parse_request(head: bytes, *, upstream=False) -> Request:
    lines = head[:-4].split(b"\r\n")
    method, target, version = lines[0].decode("ascii").split(" ")
    if not re.fullmatch("[A-Z]+", method) or version not in ("HTTP/1.0", "HTTP/1.1"):
        raise ValueError
    if any(ord(c) <= 32 or ord(c) == 127 for c in target) or "\\" in target:
        raise ValueError
    tunnel = method == "CONNECT"
    url = urlsplit("//" + target if tunnel else target)
    host = url.hostname
    if (not host or url.username is not None or url.fragment or url.port == 0
            or not re.fullmatch("[A-Za-z0-9_.:-]+", host)):
        raise ValueError
    if tunnel:
        if url.path or url.query or not url.port:
            raise ValueError
        return Request(host, url.port, b"")
    if url.scheme != "http":
        raise ValueError
    path = (url.path or "/") + ("?" + url.query if url.query else "")
    if upstream:
        path = "http://" + url.netloc + path
    headers = [f"{method} {path} {version}".encode("ascii"), b"Host: " + url.netloc.encode("ascii")]
    framing = False
    for line in lines[1:]:
        name, sep, data = line.partition(b":")
        name = name.lower()
        if not sep or not re.fullmatch(rb"[!#$%&'*+.^_|\x60~a-z0-9-]+", name) or b"\n" in data or b"\r" in data:
            raise ValueError
        if name in (b"host", b"connection", b"keep-alive") or name.startswith(b"proxy-"):
            continue
        if name in (b"content-length", b"transfer-encoding"):
            if framing or (name == b"content-length" and not data.strip().isdigit()) or (
                    name == b"transfer-encoding" and data.strip().lower() != b"chunked"):
                raise ValueError
            framing = True
        headers.append(line)
    headers.append(b"Connection: close\r\n\r\n")
    return Request(host, url.port or 80, b"\r\n".join(headers))


def _address(text, family):
    ip = ipaddress.ip_address(text)
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
        raise ValueError("不转发回环或本地链接")
    if family == socket.AF_INET6:
        if ip.version != 6 or ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip in NAT64 or ip.scope_id:
            raise ValueError("非原生 IPv6 地址")
    elif family != socket.AF_INET or ip.version != 4:
        raise ValueError("非 IPv4 地址")
    return str(ip)


def _validated(ips, family):
    valid = []
    for text in dict.fromkeys(ips):
        try:
            valid.append(_address(text, family))
        except ValueError:
            pass
    return valid


async def resolve(host, family, strict=False):
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return [_address(host, family)]
    try:
        lookup = asyncio.get_running_loop().getaddrinfo(host, None, family=family, type=socket.SOCK_STREAM)
        rows = await asyncio.wait_for(lookup, 0.8 if strict and family == socket.AF_INET6 else 2.0)
        ips = _validated((row[4][0] for row in rows if row[0] == family), family)
    except (OSError, asyncio.TimeoutError):
        ips = []
    name = host.rstrip(".").lower()
    if (not ips and strict and family == socket.AF_INET6 and "." in name
            and not any(name == suffix[1:] or name.endswith(suffix) for suffix in LOCAL_SUFFIXES)):
        return _validated(await v6_dns.resolve(host), family)
    return ips


def _close(writer):
    if writer is not None:
        writer.close()


class _FirstReply:
    """串联时收到首字节前的异常仅触发线路复检，不中断慢响应或重发请求。"""

    def __init__(self, relay):
        self.relay = relay
        self.timer = None
        self.done = False

    def stop(self):
        self.done = True
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def fail(self):
        if self.timer:
            self.relay.failed_at = time.monotonic()
            self.stop()

    async def send(self, writer, data):
        # CONNECT 可能仅为浏览器预连接，等应用确实发送数据后再计时。
        if not self.done and not self.timer:
            self.timer = asyncio.get_running_loop().call_later(FIRST_REPLY_WAIT, self.fail)
        try:
            writer.write(data)
            await writer.drain()
        except OSError:
            self.fail()
            raise


class Relay:
    def __init__(self):
        self.mode = None
        self.upstream = None
        self.paused = False
        self.tunnel = "unknown"
        self.failed_at = 0.0
        self.server = None
        self.tasks = set()
        self.tls_ok = {}
        self.retry_v6 = {}
        self.tls = ssl.create_default_context()
        self.stats = {"v6": 0, "v4": 0, "original": 0}

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=MAX_HEADER)
        return self.server.sockets[0].getsockname()[1]

    async def switch(self, mode, upstream=None):
        if mode not in (*MODES, None):
            raise ValueError("未知网络模式")
        if mode and mode == self.mode and upstream == self.upstream:
            return
        if mode == self.mode == "smart" and upstream and self.upstream:
            # 已经建好的 CONNECT 仍由原上游处理。新请求才使用新端口。
            self.upstream = upstream
            self.failed_at = 0.0
            return
        self.mode = None
        pending = list(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.tls_ok.clear()
        self.retry_v6.clear()
        self.stats = dict.fromkeys(self.stats, 0)
        self.upstream = upstream
        self.failed_at = 0.0
        self.mode = mode

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        await self.switch(None)

    async def _check_tls(self, host, ip):
        # 只做独立 TLS 握手，防止 AAAA 误解析、TCP 通但 TLS 不通。
        # 真实连接上的 TLS 完全由原应用处理，不解密或重放应用请求。
        key = (host, ip)
        if self.tls_ok.get(key, 0) > time.monotonic():
            return
        _, writer = await asyncio.open_connection(ip, 443, family=socket.AF_INET6,
                                                  ssl=self.tls, server_hostname=host)
        _close(writer)
        if len(self.tls_ok) >= 1024:
            self.tls_ok.clear()
        self.tls_ok[key] = time.monotonic() + 120

    async def _direct(self, request, family):
        addresses = await resolve(request.host, family, self.mode != "smart")
        for ip in addresses[:4]:
            writer = None
            try:
                if (self.mode == "smart" and family == socket.AF_INET6 and request.port == 443
                        and ":" not in request.host):
                    await asyncio.wait_for(self._check_tls(request.host, ip), 1.6)
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(ip, request.port, family=family), 1.5)
                _address(writer.get_extra_info("peername")[0], family)
                return reader, writer
            except (ValueError, OSError, asyncio.TimeoutError):
                _close(writer)
        raise OSError("无可用地址")

    async def _original(self, request):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.upstream)
        if request.header:
            # 普通 HTTP 用 absolute-form，避免要求上游允许 CONNECT 到 80 端口。
            return reader, writer
        try:
            addr = request.authority
            writer.write(b"CONNECT " + addr + b" HTTP/1.1\r\nHost: " + addr + b"\r\n\r\n")
            await writer.drain()
            status = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0]
            if not re.fullmatch(rb"HTTP/1\.[01] 200( .*)?", status):
                raise OSError("原代理拒绝连接")
            return reader, writer
        except BaseException:
            _close(writer)
            raise

    async def connect(self, request):
        if self.paused:
            raise OSError("正在确认系统代理")
        # 串联时由控制器选择到 VPS 的地址族。目标域名留给 Clash，绝不抢先直连。
        if self.mode and self.upstream:
            try:
                return "original", await asyncio.wait_for(self._original(request), V4_WAIT)
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                self.failed_at = time.monotonic()
                raise
        if self.mode == "v6":
            return "v6", await asyncio.wait_for(self._direct(request, socket.AF_INET6), 10)
        if self.mode == "v4" or (self.mode == "smart" and self.tunnel == "v4"):
            # 检测到只有 IPv4 走隧道，避免主动尝试隧道外的 IPv6。
            return "v4", await asyncio.wait_for(self._direct(request, socket.AF_INET), V4_WAIT)
        if self.mode != "smart":
            raise OSError("未接管")

        # 只记住该目标上 IPv6 失败、IPv4 成功的结果。不会全局降级或重发请求。
        key = (request.host, request.port, self.tunnel)
        prefer_v4 = self.retry_v6.get(key, 0) > time.monotonic()
        lanes = (("v6", socket.AF_INET6, V6_WAIT), ("v4", socket.AF_INET, V4_WAIT))
        if prefer_v4:
            lanes = lanes[::-1]
        for index, (lane, family, timeout) in enumerate(lanes):
            try:
                pair = await asyncio.wait_for(self._direct(request, family), timeout)
            except (OSError, ValueError, asyncio.TimeoutError):
                if index:
                    raise
                continue
            if lane == "v6":
                self.retry_v6.pop(key, None)
            elif not prefer_v4:
                if len(self.retry_v6) >= 512:
                    self.retry_v6.clear()
                self.retry_v6[key] = time.monotonic() + 60
            return lane, pair

    async def _relay(self, reader, writer, lane=None, watch=None):
        while True:
            try:
                data = await reader.read(128 * 1024)
            except OSError:
                if watch and lane:
                    watch.fail()
                raise
            if not data:
                if watch and lane:
                    watch.fail()
                break
            if watch and not lane:
                await watch.send(writer, data)
                continue
            if watch:
                watch.stop()
                watch = None
            writer.write(data)
            await writer.drain()
            if lane:
                self.stats[lane] += len(data)
        if writer.can_write_eof():
            writer.write_eof()

    async def _tunnel(self, client, browser, remote, server, lane, watch):
        up = asyncio.create_task(self._relay(client, server, watch=watch))
        down = asyncio.create_task(self._relay(remote, browser, lane, watch))
        try:
            done, _ = await asyncio.wait((up, down), return_when=asyncio.FIRST_COMPLETED)
            if up in done and not up.exception() and down not in done:
                # 客户端只关闭了写半边时，仍允许服务端把下载发完。
                await down
        finally:
            up.cancel()
            down.cancel()
            await asyncio.gather(up, down, return_exceptions=True)

    async def _client(self, reader, writer):
        task = asyncio.current_task()
        if self.mode is None or len(self.tasks) >= 256:
            writer.close()
            return
        self.tasks.add(task)
        remote_writer = None
        watch = None
        sent = False
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
            request = parse_request(head, upstream=bool(self.upstream))
            lane, (remote, remote_writer) = await self.connect(request)
            if lane == "original":
                watch = _FirstReply(self)
            if request.header and watch:
                await watch.send(remote_writer, request.header)
            elif request.header:
                remote_writer.write(request.header)
                await remote_writer.drain()
            else:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            sent = True
            await self._tunnel(reader, writer, remote, remote_writer, lane, watch)
        except (ValueError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, ConnectionError):
            if not sent and not writer.is_closing():
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        finally:
            if watch:
                watch.stop()
            _close(remote_writer)
            _close(writer)
            self.tasks.discard(task)
