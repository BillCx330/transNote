"""B 站客户端：字幕接口合并与 Cookie 登录态判断。"""

from __future__ import annotations

import pytest

from transnote.errors import ErrorCode, FatalError, RetryableError
from transnote.source.bili_api import BiliClient, parse_netscape_cookies


def test_netscape_parser_keeps_httponly_sessdata_and_filters_domains(tmp_path) -> None:
    """Chrome 导出的 SESSDATA 带 #HttpOnly_ 前缀；外站 Cookie 不能发给 B 站。"""
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1999999999\tSESSDATA\tsecret\n"
        ".bilibili.tv\tTRUE\t/\tTRUE\t1999999999\tbuvid3\tbili-tv\n"
        ".example.com\tTRUE\t/\tTRUE\t1999999999\ttracking\tnope\n"
        "evilbilibili.com\tTRUE\t/\tTRUE\t1999999999\tbad\tvalue\n",
        encoding="utf-8",
    )

    cookies = parse_netscape_cookies(path)

    assert cookies == {"SESSDATA": "secret", "buvid3": "bili-tv"}

    client = BiliClient(cookie_file=path)
    assert "SESSDATA=secret" in client._cookie_header
    assert "tracking" not in client._cookie_header


def test_rate_limit_api_code_is_retryable(monkeypatch) -> None:
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self) -> bytes:
            return b'{"code":-412,"message":"blocked"}'

    client = BiliClient()
    client.rate.acquire = lambda: None
    monkeypatch.setattr(
        "transnote.source.bili_api.urllib.request.urlopen",
        lambda *_a, **_kw: Resp(),
    )
    with pytest.raises(RetryableError) as exc:
        client.get_json("https://api.bilibili.com/x/web-interface/view")
    assert exc.value.code == ErrorCode.RATE_LIMITED
    assert exc.value.retryable


def test_player_merges_zh_and_en_subtitles(monkeypatch) -> None:
    client = BiliClient()
    calls: list[str] = []

    def fake(url: str, params=None):
        calls.append(url)
        if url.endswith("/x/player/v2"):
            return {
                "data": {
                    "subtitle": {"subtitles": [{"lan": "ai-en", "id_str": "en"}]},
                    "view_points": [{"content": "1. 开箱"}],
                }
            }
        return {
            "data": {
                "subtitle": {"subtitles": [{"lan": "ai-zh", "id_str": "zh"}]},
                "view_points": [],
            }
        }

    monkeypatch.setattr(client, "get_json", fake)
    data = client.player("BVx", 1, ["zh-CN", "ai-zh"])

    assert {s["lan"] for s in data["subtitle"]["subtitles"]} == {"ai-en", "ai-zh"}
    assert data["view_points"] == [{"content": "1. 开箱"}]
    assert len(calls) == 2


def test_player_skips_wbi_when_v2_has_manual_subtitle(monkeypatch) -> None:
    client = BiliClient()
    calls: list[str] = []

    def fake(url: str, params=None):
        calls.append(url)
        return {
            "data": {
                "subtitle": {"subtitles": [{"lan": "zh-CN", "id_str": "zh", "subtitle_url": "//x"}]},
                "view_points": [{"content": "1. 开箱"}],
            }
        }

    monkeypatch.setattr(client, "get_json", fake)
    data = client.player("BVx", 1, ["zh-CN", "ai-zh"])

    assert [s["lan"] for s in data["subtitle"]["subtitles"]] == ["zh-CN"]
    assert calls == ["https://api.bilibili.com/x/player/v2"]


def test_player_queries_wbi_for_ai_subtitle_even_with_chapters(monkeypatch) -> None:
    """v2 的 ai-zh 可能串到别的视频；有章节也不能跳过 wbi 的交叉核对。"""
    client = BiliClient()
    calls: list[str] = []

    def fake(url: str, params=None):
        calls.append(url)
        if url.endswith("/x/player/v2"):
            return {
                "data": {
                    "subtitle": {"subtitles": [{"lan": "ai-zh", "id_str": "v2", "subtitle_url": "//v2"}]},
                    "view_points": [{"content": "1. 开箱"}],
                }
            }
        return {
            "data": {
                "subtitle": {"subtitles": [{"lan": "ai-zh", "id_str": "wbi", "subtitle_url": "//wbi"}]},
                "view_points": [],
            }
        }

    monkeypatch.setattr(client, "get_json", fake)
    data = client.player("BVx", 1, ["zh-CN", "ai-zh"])

    assert [s["id_str"] for s in data["subtitle"]["subtitles"]] == ["v2", "wbi"]
    assert len(calls) == 2


def test_login_state_detects_expired_cookie(monkeypatch) -> None:
    client = BiliClient()
    client._cookie_header = "SESSDATA=expired"

    def fake(url: str, params=None):
        raise FatalError(ErrorCode.SOURCE_ERROR, "接口返回 -101: 账号未登录")

    monkeypatch.setattr(client, "get_json", fake)
    assert client.login_state() is False


def test_subtitle_body_does_not_leak_cookie_to_cdn(monkeypatch) -> None:
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self) -> bytes:
            return b'{"body":[]}'

    client = BiliClient()
    client._cookie_header = "SESSDATA=secret"
    client.rate.acquire = lambda: None
    seen: dict = {}

    def fake_urlopen(req, **_kw):
        seen["cookie"] = req.get_header("Cookie")
        return Resp()

    monkeypatch.setattr(
        "transnote.source.bili_api.urllib.request.urlopen", fake_urlopen
    )
    client.subtitle_body("https://aisubtitle.hdslb.com/bfs/subtitle/x.json")
    assert seen["cookie"] is None


def test_login_state_rechecks_after_ttl(monkeypatch) -> None:
    import transnote.source.bili_api as bili_api

    client = BiliClient()
    client._cookie_header = "SESSDATA=abc"
    calls: list[int] = []

    def fake(_url: str, _params=None):
        calls.append(1)
        return {"data": {"isLogin": len(calls) == 1}}

    times = iter([0.0, 0.0, 301.0])
    monkeypatch.setattr(bili_api.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(client, "get_json", fake)
    assert client.login_state() is True
    assert client.login_state() is True       # 5 分钟内用缓存
    assert len(calls) == 1
    assert client.login_state() is False      # 超过 TTL 重新验证
    assert len(calls) == 2


def test_login_state_without_cookie_is_false() -> None:
    assert BiliClient().login_state() is False
