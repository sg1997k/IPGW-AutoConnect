"""只读识别 Clash Verge 当前配置中的本机控制接口及明确成对的节点。"""

from collections import Counter
from dataclasses import dataclass, field
import ipaddress
import os
from pathlib import Path
import re
import stat
import sys

import yaml


@dataclass(frozen=True, repr=False)
class Profile:
    pipe: str
    group: str
    _pairs: dict[str, tuple[str, str]] = field(default_factory=dict)

    def pair(self, current: str) -> dict[str, str]:
        pair = self._pairs.get(current)
        return {"v6": pair[0], "v4": pair[1]} if pair else {}


def _family(node):
    server = node.get("server")
    if not isinstance(server, str) or not server.strip():
        return None
    try:
        version = ipaddress.ip_address(server.strip())
    except ValueError:
        # 域名无需在这里做 DNS 查询。仅接受强制指定的协议族。
        forced = node.get("ip-version")
        if isinstance(forced, str):
            return {"ipv4": 4, "ipv6": 6}.get(forced.lower())
        return None
    if version.version == 6 and version.ipv4_mapped is not None:
        return None
    return version.version


def _pairs(nodes, members):
    if not isinstance(nodes, list) or not isinstance(members, list):
        return {}
    counts = Counter(name for name in members if isinstance(name, str))
    candidates = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        name = node.get("name")
        if not isinstance(name, str) or counts[name] != 1:
            continue
        if name in candidates:
            candidates[name] = None  # 重名时不依赖 YAML 顺序消歧
            continue
        protocol = node.get("type")
        candidates[name] = None
        if not isinstance(protocol, str) or not protocol.strip():
            continue
        if len(name) > 1 and name[-1] in "46" and _family(node) == int(name[-1]):
            candidates[name] = protocol.lower()

    result = {}
    for name, protocol in candidates.items():
        if protocol and name.endswith("6") and name[:-1].strip():
            other = name[:-1] + "4"
            if candidates.get(other) == protocol:
                result[name] = result[other] = (name, other)
    return result


def local_socket(path):
    # 允许用户进程及 Verge 后台服务创建的控制套接字。拒绝抽象地址、链接和其他用户。
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
            or ".." in path.split("/") or any(ord(c) < 32 for c in path)
            or len(os.fsencode(path)) > (103 if sys.platform == "darwin" else 107)):
        return False
    try:
        info = os.lstat(path)
        return stat.S_ISSOCK(info.st_mode) and info.st_uid in (0, os.getuid())
    except OSError:
        return False


def _parse(data, port):
    if not isinstance(data, dict) or str(data.get("mode")).lower() != "rule":
        return None
    if type(data.get("mixed-port")) is not int or data["mixed-port"] != port:
        return None
    if sys.platform == "win32":
        pipe = data.get("external-controller-pipe")
        if (not isinstance(pipe, str) or len(pipe) > 256
                or not re.fullmatch(r"\\\\\.\\pipe\\[A-Za-z0-9_{}.-]+", pipe, re.ASCII | re.I)):
            return None
    else:
        pipe = data.get("external-controller-unix")
        if not local_socket(pipe):
            return None
    rules = data.get("rules")
    groups = data.get("proxy-groups")
    if not isinstance(rules, list) or not isinstance(groups, list):
        return None
    matches = []
    for rule in rules:
        if isinstance(rule, str):
            key, sep, value = rule.partition(",")
            if key.strip().upper() == "MATCH":
                if not sep or not value.strip() or "," in value:
                    return None
                matches.append(value.strip())
    if len(matches) != 1:
        return None
    name = matches[0]
    selected = [g for g in groups if isinstance(g, dict) and g.get("name") == name]
    if len(selected) != 1 or selected[0].get("type") != "select":
        return None
    pairs = _pairs(data.get("proxies"), selected[0].get("proxies"))
    return Profile(pipe, name, pairs)


def profile(port: int) -> Profile | None:
    """只匹配当前端口。配置不适用、正在重写或读取失败时不接管。"""
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA", ""))
        if not root.is_absolute():
            return None
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", ""))
        if not root.is_absolute():
            root = Path.home() / ".local/share"
    path = root / "io.github.clash-verge-rev.clash-verge-rev/clash-verge.yaml"
    try:
        if sys.platform != "win32":
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or info.st_mode & 0o022 or info.st_size > 16 * 1024 * 1024):
                return None
        with path.open(encoding="utf-8-sig") as stream:
            return _parse(yaml.safe_load(stream), port)
    except (OSError, yaml.YAMLError, TypeError, ValueError, OverflowError, RecursionError):
        # YAML 异常可能包含原文件片段，禁止写入日志或传入 UI。
        return None
