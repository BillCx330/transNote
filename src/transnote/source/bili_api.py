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
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import (
    RETRYABLE, ErrorCode, FatalError, RetryableError, TransNoteError,
)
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
    -101: ErrorCode.AUTH_REQUIRED,
    -412: ErrorCode.RATE_LIMITED,
    -352: ErrorCode.RATE_LIMITED,
}


_BILI_COOKIE_DOMAINS = ("bilibili.com", "bilibili.tv", "b23.tv")


def _is_bili_domain(domain: str) -> bool:
    """只接受 B 站域及其子域，避免把外站 Cookie 一并发给 B 站。

    用标签边界而不是 `"bilibili" in domain`：后者会让
    `evilbilibili.com` 这种域混进来。
    """
    d = (domain or "").strip().lower().lstrip(".")
    return any(d == root or d.endswith("." + root) for root in _BILI_COOKIE_DOMAINS)


def parse_netscape_cookies(path: Path) -> dict[str, str]:
    """解析浏览器导出的 cookies.txt（Netscape 格式）。

    `#HttpOnly_` 是格式的一部分，不是注释：Chrome/Edge 导出带 HttpOnly 的
    Cookie（B 站的 SESSDATA 正是）时会写成 `#HttpOnly_.bilibili.com\t...`。
    以前按 `#` 开头整行跳过，手工 cookies.txt 就永远拿不到登录态。
    """
    cookies: dict[str, str] = {}
    if not path.is_file():
        return cookies
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            # 手工编辑的 cookies.txt 偶尔用空格分隔；Cookie 值里通常没有空格。
            parts = line.split()
        if len(parts) < 7:
            continue
        domain, name, value = parts[0].strip(), parts[5].strip(), parts[6].strip()
        if not name or not _is_bili_domain(domain):
            continue
        cookies[name] = value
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
        self._login_state: bool | None = None
        self._login_checked_at = 0.0
        if self.cookie_file and self.cookie_file.is_file():
            mtime = self.cookie_file.stat().st_mtime
            cookies = _cached_cookies(str(self.cookie_file), mtime)
            self._cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())

    @property
    def has_cookie(self) -> bool:
        return bool(self._cookie_header)

    def login_state(self) -> bool | None:
        """True=已登录，False=无 Cookie 或已失效，None=暂时无法判断。"""
        if not self.has_cookie:
            return False
        now = time.monotonic()
        if self._login_state is not None and now - self._login_checked_at < 300:
            return self._login_state
        try:
            payload = self.get_json("https://api.bilibili.com/x/web-interface/nav")
        except TransNoteError as e:
            text = f"{e.message} {e}"
            if "-101" in text or "未登录" in text:
                self._login_state = False
                self._login_checked_at = now
                return False
            return None
        data = payload.get("data") or {}
        self._login_state = bool(data.get("isLogin"))
        self._login_checked_at = now
        return self._login_state

    def _headers(self, *, with_cookie: bool = True) -> dict[str, str]:
        h = {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
            # AI 字幕接口会根据语言头返回 ai-zh 或 ai-en；默认要中文。
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if with_cookie and self._cookie_header:
            h["Cookie"] = self._cookie_header
        return h

    def get_json(
        self, url: str, params: dict[str, Any] | None = None, *, with_cookie: bool = True
    ) -> dict[str, Any]:
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        self.rate.acquire()
        req = urllib.request.Request(url, headers=self._headers(with_cookie=with_cookie))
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
                # -412/-352 是限流，必须可重试；-101 是登录失效，交给上层提示。
                error_cls = RetryableError if mapped in RETRYABLE else FatalError
                raise error_cls(mapped, f"{msg}（接口码 {code}）")
            raise FatalError(ErrorCode.SOURCE_ERROR, f"接口返回 {code}: {msg}")
        return payload

    # ---------- 具体接口 ----------

    def view(self, bvid: str) -> dict[str, Any]:
        """稿件详情：aid / pages(含 cid) / ugc_season / 标题作者封面。"""
        return self.get_json("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})["data"]

    def player(
        self,
        bvid: str,
        cid: int,
        prefer_lang: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """播放器信息：字幕列表 + 官方章节。

        两个播放器接口返回的 AI 字幕语言可能不一样（实测同一个视频，
        `player/v2` 给 ai-zh，而 `player/wbi/v2` 只给 ai-en）。先请求 v2；
        已有偏好语言字幕就直接用，否则再合并 wbi 的结果，避免多打一次接口。
        """
        params = {"bvid": bvid, "cid": cid}
        first: dict[str, Any] | None = None
        last_error: TransNoteError | None = None
        try:
            first = self.get_json("https://api.bilibili.com/x/player/v2", params).get("data") or {}
        except TransNoteError as e:
            last_error = e
        if first is not None:
            subs = (first.get("subtitle") or {}).get("subtitles") or []
            has_preferred = bool(
                prefer_lang
                and any(s.get("lan") in prefer_lang and s.get("subtitle_url") for s in subs)
            )
            # v2 的 AI 字幕偶尔会串到别的视频（实测 P46：102 句无关内容），
            # wbi 才是本集。只要偏好语言里有 AI 字幕，就必须再查一次 wbi；
            # 人工字幕稳定得多，有章节时可以直接用。
            preferred_ai = any(
                s.get("lan") in prefer_lang
                and str(s.get("lan") or "").startswith("ai")
                and s.get("subtitle_url")
                for s in subs
            )
            if has_preferred and first.get("view_points") and not preferred_ai:
                return first

        try:
            second = self.get_json(
                "https://api.bilibili.com/x/player/wbi/v2", params
            ).get("data") or {}
        except TransNoteError as e:
            if first is not None:
                return first
            raise e from last_error

        if first is None:
            return second

        merged = dict(first)
        subtitles: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for sub in (
            (first.get("subtitle") or {}).get("subtitles") or []
        ) + ((second.get("subtitle") or {}).get("subtitles") or []):
            key = (
                str(sub.get("lan") or ""),
                str(sub.get("id_str") or sub.get("subtitle_url") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            subtitles.append(sub)
        merged["subtitle"] = {**(merged.get("subtitle") or {}), "subtitles": subtitles}
        if not merged.get("view_points") and second.get("view_points"):
            merged["view_points"] = second["view_points"]
        return merged

    def subtitle_body(self, subtitle_url: str) -> dict[str, Any]:
        """字幕正文。URL 里的 auth_key 约 7 分钟过期，拿到后必须立刻下载。

        字幕 CDN 是另一套域，auth_key 已经在 URL 里；不要把 B 站 Cookie
        跟着发过去，避免登录态泄露给第三方 CDN。
        """
        if subtitle_url.startswith("//"):
            subtitle_url = "https:" + subtitle_url
        return self.get_json(subtitle_url, with_cookie=False)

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
