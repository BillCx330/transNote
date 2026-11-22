"""B 站客户端：字幕接口合并与 Cookie 登录态判断。"""

from __future__ import annotations

from transnote.errors import ErrorCode, FatalError
from transnote.source.bili_api import BiliClient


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


def test_player_skips_wbi_when_v2_has_preferred_language(monkeypatch) -> None:
    client = BiliClient()
    calls: list[str] = []

    def fake(url: str, params=None):
        calls.append(url)
        return {
            "data": {
                "subtitle": {"subtitles": [{"lan": "ai-zh", "id_str": "zh", "subtitle_url": "//x"}]},
                "view_points": [{"content": "1. 开箱"}],
            }
        }

    monkeypatch.setattr(client, "get_json", fake)
    data = client.player("BVx", 1, ["zh-CN", "ai-zh"])

    assert [s["lan"] for s in data["subtitle"]["subtitles"]] == ["ai-zh"]
    assert calls == ["https://api.bilibili.com/x/player/v2"]


def test_login_state_detects_expired_cookie(monkeypatch) -> None:
    client = BiliClient()
    client._cookie_header = "SESSDATA=expired"

    def fake(url: str, params=None):
        raise FatalError(ErrorCode.SOURCE_ERROR, "接口返回 -101: 账号未登录")

    monkeypatch.setattr(client, "get_json", fake)
    assert client.login_state() is False


def test_login_state_without_cookie_is_false() -> None:
    assert BiliClient().login_state() is False
