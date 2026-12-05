"""B 站公开只读接口的薄客户端。

为什么自己写而不全靠 yt-dlp：
- yt-dlp 返回的 info 里 **没有 cid**（实测 2026.10.26），而 cid 是字幕、章节、产物命名的
  唯一稳定标识。从播放地址里解析 cid 太脆。
- `x/web-interface/view` 与 `x/player/wbi/v2` 都是公开只读接口；wbi 需要
  WBI 签名（nav 取 key → mixin → w_rid），签名和未签名请求都保留兜底。

yt-dlp 只负责一件事：拿媒体流地址（那部分需要签名，交给上游维护）。
"""

from __future__ import annotations

import functools
import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import (
    RETRYABLE,
    ErrorCode,
    FatalError,
    RetryableError,
    TransNoteError,
)
from ..util.ratelimit import RateLimiter
from .subtitle import subtitle_ownership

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

# WBI 签名固定重排表；nav 返回的 img_key + sub_key 按此表取前 32 位作为 mixin key。
_WBI_MIXIN_TAB = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)
_WBI_STRIP = str.maketrans("", "", "!'()*")
_WBI_TTL_S = 600.0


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
        self._wbi_mixin = ""
        self._wbi_mixin_at = 0.0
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

    def _wbi_mixin_key(self) -> str:
        """nav 的 img/sub key → WBI mixin key；失败时返回空串走未签名兜底。"""
        now = time.monotonic()
        if self._wbi_mixin and now - self._wbi_mixin_at < _WBI_TTL_S:
            return self._wbi_mixin
        try:
            data = self.get_json("https://api.bilibili.com/x/web-interface/nav").get("data") or {}
        except TransNoteError:
            return ""
        wbi_img = data.get("wbi_img") or {}
        img = str(wbi_img.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
        sub = str(wbi_img.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
        raw = img + sub
        if len(raw) < 64:
            return ""
        mixin = "".join(raw[i] for i in _WBI_MIXIN_TAB)[:32]
        self._wbi_mixin = mixin
        self._wbi_mixin_at = now
        return mixin

    def _sign_wbi(self, params: dict[str, Any]) -> dict[str, Any]:
        signed = dict(params)
        signed["wts"] = int(time.time())
        mixin = self._wbi_mixin_key()
        if not mixin:
            return signed
        query = urllib.parse.urlencode(
            [(key, str(signed[key]).translate(_WBI_STRIP)) for key in sorted(signed)]
        )
        signed["w_rid"] = hashlib.md5(f"{query}{mixin}".encode()).hexdigest()
        return signed

    def _get_wbi_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        signed = self._sign_wbi(params)
        try:
            return self.get_json(url, signed)
        except TransNoteError as e:
            # 签名过期通常表现为 -403 / -352；清缓存后用未签名参数再试一次。
            if e.code not in (ErrorCode.FORBIDDEN, ErrorCode.RATE_LIMITED):
                raise
            self._wbi_mixin = ""
            return self.get_json(url, params)

    @staticmethod
    def _subtitle_tracks(data: dict[str, Any] | None) -> list[dict]:
        return list(((data or {}).get("subtitle") or {}).get("subtitles") or [])

    @staticmethod
    def _merge_subtitle_tracks(groups: list[list[dict]]) -> list[dict]:
        """合并多来源字幕轨：URL 优先、同 id 的无 URL 旧版本让位。"""
        ordered: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        seen_urls: set[str] = set()
        for group in groups:
            for sub in group:
                item = dict(sub)
                lan = str(item.get("lan") or "")
                track_id = str(item.get("id_str") or item.get("id") or "")
                url = str(item.get("subtitle_url") or "")
                key = (lan, track_id, url)
                if key in seen or (url and url in seen_urls):
                    continue
                seen.add(key)
                if url:
                    seen_urls.add(url)
                ordered.append(item)
        with_url = {
            (str(s.get("lan") or ""), str(s.get("id_str") or s.get("id") or ""))
            for s in ordered
            if s.get("subtitle_url") and (s.get("id_str") or s.get("id"))
        }
        return [
            s
            for s in ordered
            if s.get("subtitle_url")
            or (str(s.get("lan") or ""), str(s.get("id_str") or s.get("id") or "")) not in with_url
        ]

    def _has_usable_subtitle(
        self,
        subs: list[dict],
        aid: int | None,
        cid: int,
        prefer_lang: list[str],
    ) -> bool:
        preferred = set(prefer_lang)
        for sub in subs:
            url = str(sub.get("subtitle_url") or "")
            if not url:
                continue
            lan = str(sub.get("lan") or "")
            if preferred and lan not in preferred:
                continue
            if subtitle_ownership(url, aid, cid) != "foreign":
                return True
        return False

    def player(
        self,
        bvid: str,
        cid: int,
        prefer_lang: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """播放器信息：字幕列表 + 官方章节。

        字幕发现按可靠性分层，任一来源拿到本集可下载轨道就停止：

        1. `player/v2`：人工字幕 + 章节稳定，命中偏好人工字幕时直接返回。
        2. `player/wbi/v2`（WBI 签名）：AI 字幕的主来源；未签名版本作兜底。
        3. `dm/view`：不需要登录，也不受播放器字幕登录门控影响；wbi 空/串集时用。
        4. 仍拿不到就短退避重试，最多 3 轮。

        v2 的 AI 字幕在风控降级时会串到别的视频，因此只作为补充候选；
        是否属于本集由 `subtitle_ownership` 在选轨时按 URL 前缀校验。
        """
        params = {"bvid": bvid, "cid": cid}
        prefer = [str(x) for x in (prefer_lang or [])]

        legacy: dict[str, Any] | None = None
        last_error: TransNoteError | None = None
        try:
            legacy = self.get_json("https://api.bilibili.com/x/player/v2", params).get("data") or {}
        except TransNoteError as e:
            last_error = e
        legacy_subs = self._subtitle_tracks(legacy)

        # 人工字幕稳定得多；有章节时直接返回，省一次 wbi 请求。
        if legacy is not None:
            manual = [
                s
                for s in legacy_subs
                if s.get("subtitle_url")
                and str(s.get("lan") or "") in prefer
                and not str(s.get("lan") or "").startswith("ai")
            ]
            if manual and legacy.get("view_points"):
                return legacy

        aid = (legacy or {}).get("aid")
        wbi: dict[str, Any] | None = None
        dm: dict[str, Any] | None = None
        wbi_subs: list[dict] = []
        dm_subs: list[dict] = []
        merged_subs: list[dict] = []

        for attempt in range(3):
            try:
                wbi = self._get_wbi_json("https://api.bilibili.com/x/player/wbi/v2", params).get("data") or {}
                aid = wbi.get("aid") or aid
                wbi_subs = self._subtitle_tracks(wbi)
            except TransNoteError as e:
                last_error = e

            merged_subs = self._merge_subtitle_tracks([wbi_subs, dm_subs, legacy_subs])
            if self._has_usable_subtitle(merged_subs, aid, cid, prefer):
                break

            # wbi 为空/没有 URL 时，dm/view 是独立的匿名通道，通常仍能拿到本集字幕。
            try:
                if not aid:
                    aid = self.view(bvid).get("aid")
                if aid:
                    dm_data = (
                        self.get_json(
                            "https://api.bilibili.com/x/v2/dm/view",
                            {"aid": aid, "oid": cid, "type": 1},
                        ).get("data")
                        or {}
                    )
                    dm = dm_data
                    dm_subs = self._subtitle_tracks(dm_data)
            except TransNoteError as e:
                last_error = e

            merged_subs = self._merge_subtitle_tracks([wbi_subs, dm_subs, legacy_subs])
            if self._has_usable_subtitle(merged_subs, aid, cid, prefer):
                break
            # 没有偏好语言时，只要有本集可下载的其他语言字幕就不再重试；
            # 调用方会在候选为空时才回退 ASR。
            if self._has_usable_subtitle(merged_subs, aid, cid, []):
                break
            # 两个独立来源都明确返回“没有字幕”，大概率该视频真没有，不再空转重试。
            if wbi is not None and dm is not None and not merged_subs:
                break
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))

        if wbi is None and dm is None and legacy is None:
            if last_error is not None:
                raise last_error
            return {}

        base = wbi or dm or legacy or {}
        merged = dict(base)
        merged["aid"] = aid or base.get("aid")
        merged["subtitle"] = {**(base.get("subtitle") or {}), "subtitles": merged_subs}
        merged["view_points"] = (
            (wbi or {}).get("view_points")
            or (legacy or {}).get("view_points")
            or (dm or {}).get("view_points")
            or []
        )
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
