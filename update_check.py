"""只读取 GitHub 公开稳定版元数据，不下载或执行发布附件。"""

from dataclasses import dataclass
from datetime import date
from http.client import HTTPException
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


_REPO = "sg1997k/IPGW-AutoConnect"
_API = f"https://api.github.com/repos/{_REPO}/releases/latest"
_PAGE = f"https://github.com/{_REPO}/releases/tag/"
_LIMIT = 512 * 1024
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}"
_INVALID = "GitHub 返回的发布信息无效。"


class UpdateError(Exception):
    """可直接展示给用户的检查失败原因。"""


@dataclass(frozen=True)
class Release:
    version: str
    url: str

    def is_newer(self, current: str) -> bool:
        if not re.fullmatch(rf"v?{_NUMBER}\.{_NUMBER}(?:\.{_NUMBER})?", current):
            raise UpdateError("无法识别当前程序版本。")
        local = current.removeprefix("v").split(".")
        if len(local) == 2:
            local.append("0")
        return tuple(map(int, self.version.split("."))) > tuple(map(int, local))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _parse_release(data: object) -> Release:
    if not isinstance(data, dict):
        raise UpdateError(_INVALID)
    if data.get("draft") is not False or data.get("prerelease") is not False:
        raise UpdateError("未找到正式发布的稳定版本。")

    tag = data.get("tag_name")
    name = data.get("name")
    if not isinstance(tag, str) or (name is not None and not isinstance(name, str)):
        raise UpdateError(_INVALID)

    # 现有工作流按日期打标签，产品版本来自发布标题。
    title = re.fullmatch(rf"(?:IPGW-AutoConnect )?v?({_VERSION})", name or "")
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:\.[0-9]+)?", tag):
        try:
            date.fromisoformat(tag[:10])
        except ValueError as exc:
            raise UpdateError(_INVALID) from exc
        if not title:
            raise UpdateError(_INVALID)
        version = title[1]
    elif re.fullmatch(rf"v?{_VERSION}", tag):
        version = tag.removeprefix("v")
        if name and (not title or title[1] != version):
            raise UpdateError(_INVALID)
    else:
        raise UpdateError(_INVALID)
    return Release(version, _PAGE + tag)


def fetch_latest() -> Release:
    request = Request(_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "IPGW-AutoConnect",
    })
    try:
        with build_opener(_NoRedirect()).open(request, timeout=8) as response:
            payload = response.read(_LIMIT + 1)
        if len(payload) > _LIMIT:
            raise UpdateError("GitHub 返回的发布信息过大。")
        return _parse_release(json.loads(payload.decode("utf-8")))
    except HTTPError as exc:
        exc.close()
        if exc.code in (403, 429):
            raise UpdateError("GitHub 限制了访问，请稍后再试。") from exc
        if exc.code == 404:
            raise UpdateError("GitHub 上未找到正式发布的版本。") from exc
        raise UpdateError(f"访问 GitHub 失败（HTTP {exc.code}）。") from exc
    except (OSError, HTTPException) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, TimeoutError):
            raise UpdateError("连接 GitHub 超时，请稍后再试。") from exc
        raise UpdateError("无法连接 GitHub，请检查网络或代理设置。") from exc
    except (ValueError, RecursionError) as exc:
        raise UpdateError(_INVALID) from exc
