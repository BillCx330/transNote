"""yt-dlp 适配器：只负责取媒体流地址。

元数据、字幕、章节都走 bili_api（更稳，且能拿到 cid）。
这里保留 yt-dlp 的唯一理由是：播放地址需要 WBI 签名与风控处理，交给上游维护
比自己实现明智——接口一变，升级依赖即可，不用改我们的代码。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..errors import ErrorCode, FatalError, RetryableError
from .bili_api import UA


class _SilentLogger:
    def debug(self, msg: str) -> None: ...
    def info(self, msg: str) -> None: ...
    def warning(self, msg: str) -> None: ...
    def error(self, msg: str) -> None: ...


@dataclass
class Streams:
    audio_url: str
    video_url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    duration_ms: int = 0
    audio_candidates: list[str] = field(default_factory=list)
    """按可靠性排序的音频直链。mcdn（PCDN）节点经常慢或中途断流，
    upos 官方源通常几秒拉完，所以优先 upos，同类里再挑码率高的。"""


def _host_rank(url: str) -> int:
    host = urlparse(url).netloc
    if "upos" in host:
        return 0        # 官方源，最稳
    if "mcdn" in host:
        return 1        # PCDN，可能慢或断流
    return 2


def _audio_order(formats: list[dict[str, Any]]) -> list[str]:
    audios = [
        f for f in formats
        if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none") and f.get("url")
    ]
    audios.sort(key=lambda f: (_host_rank(f["url"]), -(f.get("abr") or 0)))
    return [f["url"] for f in audios]


def _pick_video(formats: list[dict[str, Any]]) -> dict | None:
    videos = [
        f for f in formats
        if f.get("vcodec") not in (None, "none") and f.get("url") and (f.get("height") or 0) <= 1080
    ]
    return max(videos, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), default=None)


def get_streams(page_url: str, cookie_file: Path | None = None) -> Streams:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "noplaylist": True,
        "writesubtitles": False,   # 字幕走 bili_api，避免多余请求
        "logger": _SilentLogger(),
        "socket_timeout": 20,
        "retries": 2,
    }
    if cookie_file and cookie_file.is_file():
        opts["cookiefile"] = str(cookie_file)

    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(page_url, download=False)
    except DownloadError as e:
        msg = str(e)
        low = msg.lower()
        if any(k in low for k in ("登录", "login", "cookie", "sessdata", "会员")):
            raise FatalError(
                ErrorCode.AUTH_REQUIRED, f"取流被拒，疑似登录态失效：{msg[:160]}"
            ) from e
        raise RetryableError(ErrorCode.SOURCE_ERROR, f"取流失败：{msg[:200]}") from e

    if not info:
        raise RetryableError(ErrorCode.SOURCE_ERROR, "取流失败：无返回")

    # 多 P 且未指定 p 时可能返回 playlist，这里只取第一个（调用方总会带 ?p=N）
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise FatalError(ErrorCode.UNAVAILABLE, "该合集为空")
        info = entries[0]

    formats = info.get("formats") or []
    candidates = _audio_order(formats)
    if not candidates:
        raise FatalError(ErrorCode.SOURCE_ERROR, "未找到可用的音频流")
    video = _pick_video(formats)

    headers = dict(info.get("http_headers") or {})
    headers.setdefault("User-Agent", UA)
    headers.setdefault("Referer", "https://www.bilibili.com/")

    return Streams(
        audio_url=candidates[0],
        video_url=video["url"] if video else None,
        headers=headers,
        duration_ms=int(round((info.get("duration") or 0) * 1000)),
        audio_candidates=candidates,
    )
