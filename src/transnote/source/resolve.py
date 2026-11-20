"""URL 解析与课程结构构建。

两种"合集"必须都支持，它们的结构完全不同：
- **多 P 稿件**：同一个 bvid，`pages[]` 里多个 cid，URL 用 `?p=N` 区分
- **UGC 合集**：`ugc_season.sections[].episodes[]`，每一集的 **bvid 可能不同**

把它们统一成 `Course.pages[]`，下游就不必关心来源差异。
"""

from __future__ import annotations

import re
import urllib.error
import urllib.request
from dataclasses import dataclass

from ..domain.models import Course, Page
from ..errors import ErrorCode, FatalError, RetryableError
from .bili_api import UA, BiliClient

_BV = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV = re.compile(r"av(\d+)", re.I)
_P = re.compile(r"[?&](?:p|page)=(\d+)")
_CID = re.compile(r"[?&]cid=(\d+)")


@dataclass(slots=True)
class Target:
    bvid: str | None = None
    aid: int | None = None
    page: int | None = None
    cid: int | None = None   # 播放器分享链接会带，可反查是第几集

    @property
    def key(self) -> str:
        return self.bvid or f"av{self.aid}"

    @property
    def specifies_episode(self) -> bool:
        """链接是否明确指向某一集（带 ?p= 或 ?cid=）。"""
        return self.page is not None or self.cid is not None


def expand_short_url(url: str, timeout: float = 10.0) -> str:
    """b23.tv 短链 → 真实地址。只跟随重定向，不解析页面。"""
    if "b23.tv" not in url and "bili2233" not in url:
        return url
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.geturl()
    except (urllib.error.URLError, TimeoutError) as e:
        raise RetryableError(ErrorCode.NETWORK, f"短链展开失败：{e}") from e


def parse_target(url: str) -> Target:
    url = expand_short_url(url.strip())
    t = Target()

    m = _BV.search(url)
    if m:
        t.bvid = m.group(1)
    else:
        m = _AV.search(url)
        if m:
            t.aid = int(m.group(1))

    m = _P.search(url)
    if m:
        t.page = int(m.group(1))

    m = _CID.search(url)
    if m:
        t.cid = int(m.group(1))

    if not t.bvid and not t.aid:
        raise FatalError(
            ErrorCode.CONFIG_INVALID,
            f"无法从链接里识别 BV 号：{url}\n  支持格式：bilibili.com/video/BVxxxx?p=1、BVxxxx、av123、b23.tv 短链",
        )
    return t


def _view(client: BiliClient, target: Target) -> dict:
    if target.bvid:
        return client.view(target.bvid)
    return client.get_json(
        "https://api.bilibili.com/x/web-interface/view", {"aid": target.aid}
    )["data"]


def resolve_cid_from_web(url: str) -> tuple[int | None, str | None]:
    """抓网页 `__INITIAL_STATE__` 里的 videoData，取出"当前是哪一集"。

    分享链接不带 `?p=` 时，B 站**服务端**会把分享时所在集的 cid 渲染进 HTML——
    这就是网页能自动跳到那一集的机制，与 Cookie / 观看历史无关（无痕窗口也跳）。

    实测：13 集合集的微信分享链接（URL 里无 p），HTML 的 videoData.cid
    是第 4 集的 cid、title 也是第 4 集的标题。

    返回 (cid, title)。取不到返回 (None, None)。
    """
    import httpx

    try:
        html = httpx.get(
            url,
            headers={"User-Agent": UA, "Accept-Encoding": "gzip, deflate"},
            timeout=20,
            follow_redirects=True,
        ).text
    except Exception:
        return None, None
    return cid_from_initial_state(html)


def cid_from_initial_state(html: str) -> tuple[int | None, str | None]:
    """从网页 HTML 的 `__INITIAL_STATE__` 里抠出当前集的 cid 与标题。"""
    i = html.find('"videoData"')
    if i < 0:
        return None, None
    chunk = html[i : i + 4000]
    m = re.search(r'"cid"\s*:\s*(\d+)', chunk)
    t = re.search(r'"title"\s*:\s*"([^"]*)"', chunk)
    return (int(m.group(1)) if m else None), (t.group(1) if t else None)


def build_course(client: BiliClient, url: str, target: Target | None = None) -> Course:
    target = target or parse_target(url)
    data = _view(client, target)
    bvid = data["bvid"]

    # 优先用 UGC 合集结构（跨 bvid 的那种）
    season = data.get("ugc_season") or {}
    sections = season.get("sections") or []
    season_eps = [ep for sec in sections for ep in (sec.get("episodes") or [])]
    multi_bvid = len({ep.get("bvid") for ep in season_eps if ep.get("bvid")}) > 1

    pages: list[Page] = []
    structure = "pages"
    cid_to_page = {int(p["cid"]): int(p["page"]) for p in (data.get("pages") or [])}

    if season_eps and multi_bvid:
        structure = "ugc_season"
        for i, ep in enumerate(season_eps, start=1):
            arc = ep.get("arc") or {}
            ep_bvid = ep.get("bvid") or bvid
            ep_cid = int(ep.get("cid") or 0)
            # 合集里若某集恰好是本稿件（bvid 相同），它可能是多 P 中的某一 P，
            # 需要把真实的 ?p= 号查出来，否则会取到第 1 P 的音轨。
            url_page = cid_to_page.get(ep_cid) if ep_bvid == bvid else None
            pages.append(
                Page(
                    cid=ep_cid,
                    page=i,
                    title=(ep.get("title") or arc.get("title") or f"第 {i} 集").strip(),
                    duration_ms=int(round((arc.get("duration") or 0) * 1000)),
                    bvid=ep_bvid,
                    url_page=url_page,
                )
            )
    else:
        for p in data.get("pages") or []:
            pages.append(
                Page(
                    cid=int(p["cid"]),
                    page=int(p["page"]),
                    title=(p.get("part") or f"P{p['page']}").strip(),
                    duration_ms=int(round((p.get("duration") or 0) * 1000)),
                    bvid=bvid,
                    url_page=int(p["page"]),
                )
            )

    if not pages:
        raise FatalError(ErrorCode.UNAVAILABLE, "该稿件没有可处理的分集")

    # 单 P 稿件的 `pages[0].part` 有时会和视频标题不一致（例如视频标题
    # 末尾是 1，分P名却写成 2）。只有一集时以视频标题为准，避免课程标题、
    # 日志、笔记文件名和用户看到的内容互相矛盾。
    if structure == "pages" and len(pages) == 1:
        only_title = str(data.get("title") or "").strip()
        if only_title:
            pages[0].title = only_title

    return Course(
        id=bvid,
        source_url=url,
        bvid=bvid,
        title=(data.get("title") or "").strip(),
        up_name=((data.get("owner") or {}).get("name") or "").strip(),
        cover_url=data.get("pic") or "",
        structure=structure,
        pages=pages,
    )


def page_url(course: Course, idx: int) -> str:
    """第 idx 集的播放地址。

    优先按 `page` 号匹配，而不是 `course.pages[idx-1]`：UGC 合集里两者的
    对应关系依赖"page 号连续从 1 开始"这个隐含假设，一旦不成立就会拿到
    相邻集的地址（表现为音频/字幕对不上）。
    """
    page = next((p for p in course.pages if p.page == idx), None)
    if page is None:
        if not 1 <= idx <= len(course.pages):
            raise FatalError(ErrorCode.CONFIG_INVALID, f"课程里没有第 {idx} 集")
        page = course.pages[idx - 1]
    bvid = page.bvid or course.bvid
    if page.url_page:
        return f"https://www.bilibili.com/video/{bvid}?p={page.url_page}"
    return f"https://www.bilibili.com/video/{bvid}"
