"""强制 IPv6 模式的备用 AAAA 查询。直接连接 AliDNS，只发送域名。"""

import asyncio
import http.client
import ipaddress
import json
import re
import socket
import ssl
from functools import lru_cache


_SERVER = "dns.alidns.com"
_ENDPOINT = ("2400:3200::1", 443, 0, 0)
_TIMEOUT = 4
_MAX_BODY = 65536
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


def _query(name: str) -> bytes:
    request = (
        f"GET /resolve?name={name}&type=AAAA HTTP/1.1\r\n"
        f"Host: {_SERVER}\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
    )
    context = _tls_context()
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as raw:
        raw.settimeout(_TIMEOUT)
        raw.connect(_ENDPOINT)
        with context.wrap_socket(raw, server_hostname=_SERVER) as tls:
            tls.sendall(request.encode("ascii"))
            with http.client.HTTPResponse(tls) as response:
                response.begin()
                if response.status != 200:
                    raise OSError("AliDNS 查询失败")
                body = response.read(_MAX_BODY + 1)
                if len(body) > _MAX_BODY or response.length:
                    raise OSError("AliDNS 响应过大或不完整")
                return body


def _addresses(body: bytes) -> list[str]:
    result = json.loads(body)
    if not isinstance(result, dict) or result.get("Status") != 0 or result.get("TC"):
        return []
    answers = result.get("Answer")
    if not isinstance(answers, list):
        return []
    addresses = {}
    for record in answers:
        if not isinstance(record, dict) or record.get("type") != 28:
            continue
        data = record.get("data")
        if not isinstance(data, str) or "%" in data:
            continue
        try:
            ip = ipaddress.IPv6Address(data)
        except ValueError:
            continue
        if ip.ipv4_mapped or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast:
            continue
        addresses[str(ip)] = None
    return list(addresses)


async def resolve(host: str) -> list[str]:
    """只接受域名。没有 AAAA 记录时返回空列表，传输失败时抛出 OSError。"""
    try:
        name = host.encode("idna").decode("ascii").lower().removesuffix(".")
        labels = name.split(".")
        if len(name) > 253 or len(labels) < 2 or labels[-1].isdigit():
            return []
        if not all(_LABEL.fullmatch(label) for label in labels):
            return []
        body = await asyncio.wait_for(asyncio.to_thread(_query, name), _TIMEOUT)
        return _addresses(body)
    except (ValueError, RecursionError, http.client.HTTPException, asyncio.TimeoutError):
        raise OSError("AliDNS 查询超时或数据无效") from None
