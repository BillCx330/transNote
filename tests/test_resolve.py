"""课程结构解析测试：多 P 与 UGC 合集这两种完全不同的结构。"""

from __future__ import annotations

from transnote.source.resolve import Target, build_course, page_url, parse_target


class FakeClient:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    def view(self, bvid: str) -> dict:  # noqa: ARG002
        self.calls += 1
        return self.payload

    def get_json(self, url: str, params: dict | None = None) -> dict:  # noqa: ARG002
        return {"code": 0, "data": self.payload}


def _base(**over) -> dict:
    d = {
        "bvid": "BVmain",
        "title": "课程标题",
        "owner": {"name": "某 UP"},
        "pic": "http://cover",
        "pages": [],
    }
    d.update(over)
    return d


def test_share_link_without_episode_param():
    """微信/APP 分享链接不带 ?p=，不能误判成某一集。"""
    u = (
        "https://www.bilibili.com/video/BV1c2421P7g8/?buvid=XX&from_spmid=united.player-video-detail"
        "&share_from=ugc&share_source=WEIXIN&timestamp=1794635247&unique_k=makiWwM"
    )
    t = parse_target(u)
    assert t.bvid == "BV1c2421P7g8"
    assert t.page is None and t.cid is None
    assert not t.specifies_episode


def test_page_param_variants():
    assert parse_target("https://www.bilibili.com/video/BV1c2421P7g8?p=46").page == 46
    assert parse_target("https://www.bilibili.com/video/BV1c2421P7g8?buvid=a&page=7&x=1").page == 7


def test_cid_param_parsed():
    t = parse_target("https://www.bilibili.com/video/BV1c2421P7g8?cid=1455345288&share_source=WEIXIN")
    assert t.cid == 1455345288
    assert t.page is None
    assert t.specifies_episode


def test_cid_from_initial_state():
    """网页服务端渲染的 __INITIAL_STATE__ 里含当前集 cid（分享链接也能解析）。"""
    from transnote.source.resolve import cid_from_initial_state

    html = (
        '<html><script>window.__INITIAL_STATE__ = {"videoData":{"bvid":"BV1c2421P7g8",'
        '"aid":1254,"videos":1,"title":"矩阵\u5165\u95e8","pic":"x",'
        '"pages":[{"cid":1480507257,"page":1,"part":"矩阵入门"}]},'
        '"videoDataStatus":{}};window.__NEXT_DATA__=1;</script></html>'
    )
    cid, title = cid_from_initial_state(html)
    assert cid == 1480507257
    assert "矩阵" in title


def test_cid_from_initial_state_missing():
    from transnote.source.resolve import cid_from_initial_state

    assert cid_from_initial_state("<html><body>壳</body></html>") == (None, None)


def test_parse_target_variants():
    assert parse_target("https://www.bilibili.com/video/BV1xx411c7mD?p=3").page == 3
    t = parse_target("BV1xx411c7mD")
    assert t.bvid == "BV1xx411c7mD" and t.page is None
    assert parse_target("https://www.bilibili.com/video/av12345").aid == 12345


def test_multi_page_structure():
    payload = _base(
        pages=[
            {"cid": 11, "page": 1, "part": "第一讲", "duration": 600},
            {"cid": 22, "page": 2, "part": "第二讲", "duration": 900},
        ]
    )
    course = build_course(FakeClient(payload), "https://x", Target(bvid="BVmain"))
    assert course.structure == "pages"
    assert [p.cid for p in course.pages] == [11, 22]
    assert [p.url_page for p in course.pages] == [1, 2]
    assert page_url(course, 2) == "https://www.bilibili.com/video/BVmain?p=2"


def test_ugc_season_with_different_bvids():
    payload = _base(
        pages=[{"cid": 11, "page": 1, "part": "主稿件", "duration": 600}],
        ugc_season={
            "sections": [
                {
                    "episodes": [
                        {"bvid": "BVa", "cid": 101, "title": "第 1 集", "arc": {"duration": 700}},
                        {"bvid": "BVb", "cid": 202, "title": "第 2 集", "arc": {"duration": 800}},
                    ]
                }
            ]
        },
    )
    course = build_course(FakeClient(payload), "https://x", Target(bvid="BVmain"))
    assert course.structure == "ugc_season"
    assert [p.bvid for p in course.pages] == ["BVa", "BVb"]
    # 每集是独立稿件，不能带 ?p=
    assert all(p.url_page is None for p in course.pages)
    assert page_url(course, 1) == "https://www.bilibili.com/video/BVa"


def test_ugc_season_episode_pointing_back_to_multi_page():
    """合集里某一集恰好是本稿件（多 P 中的一 P），必须把真实 ?p= 号查出来。

    否则会拿第 1 P 的音轨去对应第 3 P 的字幕，时间轴全错。
    """
    payload = _base(
        pages=[
            {"cid": 11, "page": 1, "part": "P1", "duration": 600},
            {"cid": 33, "page": 3, "part": "P3", "duration": 600},
        ],
        ugc_season={
            "sections": [
                {
                    "episodes": [
                        {"bvid": "BVa", "cid": 101, "title": "别家的", "arc": {"duration": 700}},
                        {"bvid": "BVmain", "cid": 33, "title": "本稿件的 P3", "arc": {"duration": 600}},
                    ]
                }
            ]
        },
    )
    course = build_course(FakeClient(payload), "https://x", Target(bvid="BVmain"))
    assert course.pages[1].bvid == "BVmain"
    assert course.pages[1].url_page == 3
    assert page_url(course, 2) == "https://www.bilibili.com/video/BVmain?p=3"
