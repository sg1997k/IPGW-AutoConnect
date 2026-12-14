"""用户指定的 HTTPS 文件直链。独立 IPv6 套接字，不修改系统、代理或认证网络栈。"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

BLOCK = 256 * 1024
MAX_REDIRECTS = 8
GLOBAL = ipaddress.IPv6Network("2000::/3")


class DownloadError(Exception):
    """可直接展示给用户的提示，不包含原始 URL、查询串和响应正文。"""


class Cancelled(DownloadError):
    pass


@dataclass(frozen=True)
class Route:
    host: str
    peer: str
    hops: int
    total: int | None
    resumable: bool


@dataclass(frozen=True)
class Progress:
    route: Route
    done: int
    speed: float = 0


@dataclass(frozen=True)
class Result:
    route: Route
    size: int
    sha256: str


def _check_stop(stop):
    if stop is not None and stop.is_set():
        raise Cancelled("下载已停止")


def _check_ip(value):
    try:
        ip = ipaddress.IPv6Address(value)
    except ValueError:
        raise DownloadError("检测到非 IPv6 连接，已停止") from None
    # 拒绝映射地址、常用 NAT64 前缀、链路本地地址及已知过渡机制。
    if ip not in GLOBAL or not ip.is_global or ip.sixtofour or ip.teredo or ip.scope_id:
        raise DownloadError("仅允许公网 IPv6 地址，已停止连接")


def _parts(url):
    if not isinstance(url, str) or any(c in url for c in "\r\n\t\\"):
        raise DownloadError("链接格式无效")
    try:
        parts = urlsplit(url.strip())
        if parts.scheme != "https" or not parts.hostname:
            raise DownloadError("请使用完整的 HTTPS 文件直链")
        if parts.username is not None or parts.port == 0:
            raise DownloadError("链接含账号信息或端口无效")
        host = parts.hostname.encode("idna").decode("ascii")
        if ":" in host:
            _check_ip(host)
        elif not re.fullmatch(r"[A-Za-z0-9._-]+", host):
            raise DownloadError("域名无效")
        else:
            try:
                socket.inet_aton(host)
            except OSError:
                pass
            else:
                raise DownloadError("这是 IPv4 地址，已停止连接")
        return parts
    except (ValueError, UnicodeError):
        raise DownloadError("请检查域名和端口") from None


def suggested_name(url):
    name = unquote(_parts(url).path.split("/")[-1])
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]', "_", name)
    name = name.strip(" .")
    if not name or PureWindowsPath(name).is_reserved() or len(name) > 180:
        return "download.bin"
    return name


def mirror_url(url):
    """仅映射已知公开目录。不转发参数、片段、签名或用户信息。"""
    try:
        parts = _parts(url)
    except DownloadError:
        return None
    if parts.port or parts.query or parts.fragment or not re.fullmatch(r"/[\w.+/-]+", parts.path):
        return None
    if ".." in parts.path.split("/") or parts.path.endswith("/"):
        return None
    mappings = (
        ("releases.ubuntu.com", "/", "/ubuntu-releases/"),
        ("archive.ubuntu.com", "/ubuntu/", "/ubuntu/"),
        ("deb.debian.org", "/debian/", "/debian/"),
        ("repo.anaconda.com", "/miniconda/", "/anaconda/miniconda/"),
        ("repo.anaconda.com", "/archive/", "/anaconda/archive/"),
    )
    for host, prefix, root in mappings:
        if parts.hostname == host and parts.path.startswith(prefix):
            return "https://mirrors.tuna.tsinghua.edu.cn" + root + parts.path[len(prefix):]
    return None


class _IPv6HTTPS(http.client.HTTPSConnection):
    """不用 create_connection，确保 DNS、TCP 和 TLS 每一跳都限定 IPv6。"""

    def connect(self):
        try:
            addresses = socket.getaddrinfo(self.host, self.port, socket.AF_INET6,
                                           socket.SOCK_STREAM, socket.IPPROTO_TCP)
        except socket.gaierror:
            raise DownloadError(f"{self.host} 未解析到 IPv6 地址，未转用 IPv4") from None
        for family, _, _, _, address in addresses[:4]:
            _check_stop(self.stop)
            if family != socket.AF_INET6:
                raise DownloadError("域名返回了非 IPv6 地址")
            _check_ip(address[0])
            raw = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            try:
                raw.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                raw.settimeout(6)
                raw.connect(address)
                self.peer = raw.getpeername()[0]
                _check_ip(self.peer)
                raw.settimeout(self.timeout)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except ssl.SSLCertVerificationError:
                raise DownloadError(f"{self.host} 的 HTTPS 证书验证失败") from None
            except OSError:
                continue
            finally:
                raw.close()  # TLS 成功时原套接字已交给 SSLSocket
        raise DownloadError(f"无法通过 IPv6 直连 {self.host}，请检查校园网或更换镜像")


def _request_path(parts):
    safe = "/%:@!$&'()*+,;=-._~"
    path = quote(parts.path or "/", safe=safe)
    query = quote(parts.query, safe=safe + "?")
    return urlunsplit(("", "", path, query, ""))


@contextmanager
def _response(url, headers, stop, endpoint=None):
    ctx = ssl.create_default_context()
    for hop in range(MAX_REDIRECTS + 1):
        _check_stop(stop)
        parts = _parts(url)
        host = parts.hostname.encode("idna").decode("ascii")
        conn = _IPv6HTTPS(host, parts.port or 443, timeout=15, context=ctx)
        conn.stop = stop
        try:
            # 续传的文件标识只发给上次实际提供文件的地址。
            send_headers = headers if endpoint is None or endpoint == _key(url) else {}
            conn.request("GET", _request_path(parts), headers={
                "User-Agent": "IPGW-AutoConnect/1.2", "Accept-Encoding": "identity",
                "Connection": "close", **send_headers,
            })
            with conn.getresponse() as reply:
                if reply.status in (301, 302, 303, 307, 308):
                    location = reply.getheader("Location")
                    if not location:
                        raise DownloadError("服务器跳转缺少地址")
                    url = urljoin(url, location)
                    continue
                if reply.status not in (200, 206):
                    raise DownloadError(f"{host} 返回 HTTP {reply.status}，请检查文件链接是否有效")
                if reply.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise DownloadError("服务器未返回原始文件，已停止")
                mime = reply.getheader("Content-Type", "").split(";")[0].strip().lower()
                if mime in ("text/html", "application/xhtml+xml"):
                    raise DownloadError("链接返回了网页，请复制实际文件的下载链接")
                yield reply, host, conn.peer, hop, url
                return
        finally:
            conn.close()
    raise DownloadError("链接跳转过多，已停止")


@contextmanager
def _readable_errors():
    try:
        yield
    except (TimeoutError, ConnectionError, http.client.HTTPException):
        raise DownloadError("连接中断或超时，请重试") from None
    except PermissionError:
        raise DownloadError("没有写入权限或文件正被占用，请更换保存位置") from None
    except FileExistsError:
        raise DownloadError("目标或临时文件已存在，请换一个文件名") from None
    except OSError as exc:
        if exc.errno == 28:
            raise DownloadError("磁盘剩余空间不足") from None
        raise DownloadError("网络或文件读写出错，请检查连接和保存位置") from None
    except (ValueError, OverflowError):
        raise DownloadError("链接或服务器响应格式无效") from None


def _length(reply, start=None, probe=False):
    raw = reply.getheader("Content-Length")
    if raw is not None and (not re.fullmatch(r"[0-9]{1,19}", raw) or reply.chunked):
        raise DownloadError("服务器返回的文件长度无效")
    length = int(raw) if raw is not None else None
    if reply.status == 200:
        if start is not None or reply.getheader("Content-Range"):
            raise DownloadError("服务器不支持续传或文件已变化，请换新文件名重新下载")
        return length
    if start is None:
        raise DownloadError("服务器只返回了部分文件")
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", reply.getheader("Content-Range", ""))
    if match:
        first, last, total = map(int, match.groups())
        if (first == start and first <= last < total and last == (0 if probe else total - 1)
                and length in (None, last - first + 1)):
            return total
    raise DownloadError("服务器返回的文件范围不符，已停止")


def _etag(reply):
    value = reply.getheader("ETag", "")
    return value if re.fullmatch(r'"[!#-~]{1,512}"', value) else None


def probe(url, stop=None):
    """实际发起仅请求首字节的 GET。服务器忽略 Range 时也不会读取整个文件。"""
    with _readable_errors(), _response(url, {"Range": "bytes=0-0"}, stop) as item:
        reply, host, peer, hop, _ = item
        total = _length(reply, 0 if reply.status == 206 else None, probe=True)
        _check_stop(stop)
        if total != 0 and not reply.read(1):
            raise DownloadError("服务器未返回文件数据")
        return Route(host, peer, hop, total, reply.status == 206 and bool(_etag(reply)))


def _key(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _partial(path):
    return Path(str(path) + ".ipgw.part"), Path(str(path) + ".ipgw.json")


def _resume_info(part, meta, url):
    if not part.exists() and not meta.exists():
        return None
    if (part.is_file() and meta.is_file() and not part.is_symlink() and not meta.is_symlink()
            and meta.stat().st_size < 4096 and part.stat().st_nlink == 1):
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
            if (info["source"] == _key(url) and re.fullmatch("[a-f0-9]{64}", info["endpoint"])
                    and re.fullmatch(r'"[!#-~]{1,512}"', info["etag"])
                    and type(info["total"]) is int
                    and 0 < part.stat().st_size < info["total"]):
                return info
        except (ValueError, KeyError, TypeError):
            pass
    raise DownloadError("临时文件与链接不匹配，请选择新的文件名")


def can_resume(url, target):
    try:
        return not target.exists() and bool(_resume_info(*_partial(target), url))
    except (OSError, DownloadError):
        return False


def _publish(part, target):
    # 不覆盖同名文件，即使它在下载过程中才出现。
    if os.name == "nt":
        try:
            with open(str(part) + ":Zone.Identifier", "w", encoding="ascii") as stream:
                stream.write("[ZoneTransfer]\nZoneId=3\n")
        except OSError:
            pass  # 部分移动磁盘不支持 NTFS 数据流
        os.rename(part, target)
    else:
        os.link(part, target)
        part.unlink()


def download(url, target, *, stop=None, progress=None, expected_sha256=""):
    """仅在长度和可选摘要校验通过后发布文件。可续传的任务保留进度。"""
    target = Path(target)
    if expected_sha256 and not re.fullmatch("[a-fA-F0-9]{64}", expected_sha256):
        raise DownloadError("SHA-256 应为 64 位十六进制数")
    with _readable_errors():
        _parts(url)
        if target.exists() or target.is_symlink():
            raise DownloadError("同名文件已存在，请选择新的文件名")
        part, meta = _partial(target)
        info = _resume_info(part, meta, url)
        start = part.stat().st_size if info else 0
        headers = {"Range": f"bytes={start}-", "If-Range": info["etag"]} if info else {}
        digest = hashlib.sha256()
        if info:
            with part.open("rb") as src:
                while chunk := src.read(BLOCK):
                    _check_stop(stop)
                    digest.update(chunk)
        with _response(url, headers, stop, info["endpoint"] if info else None) as item:
            reply, host, peer, hops, effective = item
            total = _length(reply, start if info else None)
            etag = _etag(reply)
            saved = {"source": _key(url), "endpoint": _key(effective), "etag": etag, "total": total}
            if info and info != saved:
                raise DownloadError("下载源或文件已变化，请换新文件名重新下载")
            resumable = bool(etag and total and (info or reply.getheader("Accept-Ranges") == "bytes"))
            route = Route(host, peer, hops, total, resumable)
            done = start
            invalid = False
            created_meta = False
            output = part.open("ab" if info else "xb")
            try:
                with output:
                    if resumable and not info:
                        with meta.open("x", encoding="utf-8") as state:
                            created_meta = True
                            json.dump(saved, state)
                    if output.tell() != start:
                        raise DownloadError("临时文件已变动，请重新下载")
                    began = last = time.monotonic()
                    if progress:
                        progress(Progress(route, done))
                    while True:
                        _check_stop(stop)
                        chunk = reply.read(BLOCK)
                        if not chunk:
                            break
                        _check_stop(stop)
                        if total is not None and done + len(chunk) > total:
                            invalid = True
                            raise DownloadError("收到的数据超出文件大小")
                        output.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if progress and now - last >= 0.2:
                            progress(Progress(route, done, (done - start) / (now - began)))
                            last = now
                    _check_stop(stop)
                    if total is None and not reply.chunked and not expected_sha256:
                        raise DownloadError("服务器未提供完整性信息，请填写文件的 SHA-256 后重试")
                    if total is not None and done != total:
                        raise DownloadError("文件未完整接收，请重试")
                    if expected_sha256 and digest.hexdigest() != expected_sha256.lower():
                        invalid = True
                        raise DownloadError("SHA-256 不匹配，已丢弃文件")
                    output.flush()
                    os.fsync(output.fileno())
                _check_stop(stop)
                _publish(part, target)
            except BaseException:
                if invalid or not resumable or done == 0 or done == total:
                    part.unlink(missing_ok=True)
                    if info or created_meta:
                        meta.unlink(missing_ok=True)
                raise
            if info or created_meta:
                try:
                    meta.unlink(missing_ok=True)
                except OSError:
                    pass  # 文件已成功发布
            return Result(route, done, digest.hexdigest())
