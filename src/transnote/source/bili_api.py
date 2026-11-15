"""B 站公开只读接口的薄客户端。

为什么自己写而不全靠 yt-dlp：
- yt-dlp 返回的 info 里 **没有 cid**（实测 2026.10.26），而 cid 是字幕、章节、产物命名的
  唯一稳定标识。从播放地址里解析 cid 太脆。
- `x/web-interface/view` 与 `x/player/wbi/v2` 都是公开只读接口，**无需签名**（已实测），
  一个请求就能拿到 pages/cid/章节/字幕列表，比解析 yt-dlp 的内部结构稳得多。

yt-dlp 只负责一件事：拿媒体流地址（那部分需要签名，交给上游维护）。
"""

from __future__ import annotations

import functools
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import ErrorCode, FatalError, RetryableError, TransNoteError
from ..util.ratelimit import RateLimiter

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 接口返回码 → 错误码。只列确定含义的，其余归到 SOURCE_ERROR。
_CODE_MAP: dict[int, ErrorCode] = {
    -404: ErrorCode.UNAVAILABLE,
    62002: ErrorCode.UNAVAILABLE,
    62004: ErrorCode.UNAVAILABLE,
    87008: ErrorCode.PAID_CONTENT,
    -403: ErrorCode.FORBIDDEN,
    -412: ErrorCode.RATE_LIMITED,
    -352: ErrorCode.RATE_LIMITED,
}


def parse_netscape_cookies(path: Path) -> dict[str, str]:
    """解析浏览器导出的 cookies.txt（Netscape 格式）。"""
    cookies: dict[str, str] = {}
    if not path.is_file():
        return cookies
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            cookies[parts[5]] = parts[6]
    return cookies


@functools.lru_cache(maxsize=8)
def _cached_cookies(path_str: str, mtime: float) -> dict[str, str]:
    # mtime 参与缓存键：用户重新导出 cookie 后能立即生效
    return parse_netscape_cookies(Path(path_str))


@dataclass
class BiliClient:
    cookie_file: Path | None = None
    timeout: float = 15.0
    rate: RateLimiter | None = None

    def __post_init__(self) -> None:
        self.rate = self.rate or RateLimiter()
        self._cookie_header = ""
        if self.cookie_file and self.cookie_file.is_file():
            mtime = self.cookie_file.stat().st_mtime
            cookies = _cached_cookies(str(self.cookie_file), mtime)
            self._cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())

    @property
    def has_cookie(self) -> bool:
        return bool(self._cookie_header)

    def _headers(self) -> dict[str, str]:
        h = {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
        }
        if self._cookie_header:
            h["Cookie"] = self._cookie_header
        return h

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        self.rate.acquire()
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            if e.code in (412, 429):
                raise RetryableError(ErrorCode.RATE_LIMITED, f"HTTP {e.code}") from e
            raise RetryableError(ErrorCode.NETWORK, f"HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            raise RetryableError(ErrorCode.NETWORK, f"{type(e).__name__}: {e}") from e

        code = payload.get("code")
        if code not in (0, None):
            mapped = _CODE_MAP.get(int(code))
            msg = payload.get("message") or ""
            if mapped:
                raise FatalError(mapped, f"{msg}（接口码 {code}）")
            raise FatalError(ErrorCode.SOURCE_ERROR, f"接口返回 {code}: {msg}")
        return payload

    # ---------- 具体接口 ----------

    def view(self, bvid: str) -> dict[str, Any]:
        """稿件详情：aid / pages(含 cid) / ugc_season / 标题作者封面。"""
        return self.get_json("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})["data"]

    def player(self, bvid: str, cid: int) -> dict[str, Any]:
        """播放器信息：字幕列表 + 官方章节(view_points)。未登录时字幕为空。"""
        return self.get_json(
            "https://api.bilibili.com/x/player/wbi/v2", {"bvid": bvid, "cid": cid}
        )["data"]

    def subtitle_body(self, subtitle_url: str) -> dict[str, Any]:
        """字幕正文。URL 里的 auth_key 约 7 分钟过期，拿到后必须立刻下载。"""
        if subtitle_url.startswith("//"):
            subtitle_url = "https:" + subtitle_url
        return self.get_json(subtitle_url)

    def history_for_bvid(self, bvid: str) -> dict | None:
        """找这个 bvid 的最近一次观看记录，返回它当时停在哪一集（cid）。

        B 站网页打开合集链接时"自动跳到你上次看的那集"，靠的就是这个。
        没有 Cookie 时返回 None——我们读不到浏览器本地的历史。
        """
        if not self.has_cookie:
            return None
        try:
            data = self.get_json("https://api.bilibili.com/x/v2/history", {"ps": 50})
        except TransNoteError:
            return None
        items = data.get("data") or data.get("list") or (data.get("data") or {}).get("list") or []
        if isinstance(items, dict):
            items = items.get("list") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            if (item.get("bvid") or "") != bvid:
                continue
            return {
                "cid": item.get("cid"),
                "progress": item.get("progress"),
                "title": item.get("title"),
                "videos": item.get("videos"),
            }
        return None

    def diagnose(self, bvid: str) -> ErrorCode | None:
        """失败归因：只用公开接口读 code，不做任何权限尝试。"""
        try:
            self.view(bvid)
            return None
        except FatalError as e:
            return e.code
        except RetryableError:
            return ErrorCode.NETWORK
