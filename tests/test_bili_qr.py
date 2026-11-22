"""B 站扫码登录：Cookie 提取、二维码接口和落盘路径。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import transnote.web.app as web_app
from transnote.config import Config
from transnote.web import bili_login


class _FakeResp:
    def __init__(self, payload: dict, *, headers: list[tuple[str, str]] | None = None):
        self._payload = payload
        self._resp = httpx.Response(
            200,
            json=payload,
            headers=headers or [],
            request=httpx.Request("GET", "https://passport.bilibili.com/"),
        )

    def raise_for_status(self) -> None:
        self._resp.raise_for_status()

    def json(self) -> dict:
        return self._payload

    @property
    def cookies(self):
        return self._resp.cookies


class _FakeClient:
    def __init__(self, responses: list[_FakeResp]):
        self._responses = list(responses)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get(self, _url: str, params=None):
        return self._responses.pop(0)


def test_generate_rejects_non_bilibili_qr_url(monkeypatch):
    payload = {
        "code": 0,
        "data": {"url": "https://evil.example/login", "qrcode_key": "abcdefgh"},
    }
    monkeypatch.setattr(bili_login, "_client", lambda: _FakeClient([_FakeResp(payload)]))
    out = bili_login.generate()
    assert out["ok"] is False
    assert "不是 B 站域名" in out["detail"]


def test_generate_returns_key_and_url(monkeypatch):
    payload = {
        "code": 0,
        "data": {
            "url": "https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=abcdefgh",
            "qrcode_key": "abcdefgh",
        },
    }
    monkeypatch.setattr(bili_login, "_client", lambda: _FakeClient([_FakeResp(payload)]))
    out = bili_login.generate()
    assert out["ok"] is True
    assert out["qrcode_key"] == "abcdefgh"
    assert out["url"].startswith("https://account.bilibili.com/")


def test_poll_success_merges_set_cookie_and_url_cookies(monkeypatch):
    payload = {
        "code": 0,
        "data": {
            "code": 0,
            "url": (
                "https://www.bilibili.com?SESSDATA=from-url&bili_jct=jj-url"
                "&DedeUserID=42&gourl=https%3A%2F%2Fwww.bilibili.com"
            ),
        },
    }
    resp = _FakeResp(
        payload,
        headers=[
            ("set-cookie", "SESSDATA=from-header; Domain=.bilibili.com; Path=/; HttpOnly"),
            ("set-cookie", "buvid3=buvid; Domain=.bilibili.com; Path=/"),
            ("set-cookie", "TRACK=bad; Domain=.example.com; Path=/"),
        ],
    )
    monkeypatch.setattr(bili_login, "_client", lambda: _FakeClient([resp]))
    out = bili_login.poll("abcdefgh12345678")
    assert out["state"] == "success"
    assert out["cookies"]["SESSDATA"] == "from-url"       # URL 是最终登录态，优先
    assert out["cookies"]["bili_jct"] == "jj-url"
    assert out["cookies"]["DedeUserID"] == "42"
    assert out["cookies"]["buvid3"] == "buvid"
    assert "TRACK" not in out["cookies"]


def test_poll_maps_waiting_and_rejects_bad_key(monkeypatch):
    assert bili_login.poll("bad key!")["state"] == "error"
    payload = {"code": 0, "data": {"code": 86101, "message": "未扫码"}}
    monkeypatch.setattr(bili_login, "_client", lambda: _FakeClient([_FakeResp(payload)]))
    assert bili_login.poll("abcdefgh12345678")["state"] == "waiting"


def test_qr_poll_endpoint_saves_cookie_without_echoing_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    cfg = Config(
        app={"data_dir": tmp_path / "data"},
        base_dir=tmp_path,
        # 必须显式指到临时文件：默认 cookie.file 是相对 CWD 的
        # secrets/cookies.txt，测试曾因此覆盖真实登录态。
        source={"cookie": {"file": tmp_path / "secrets" / "cookies.txt"}},
    )
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        bili_login,
        "poll",
        lambda _key: {
            "ok": True,
            "state": "success",
            "cookies": {"SESSDATA": "sessdata-value", "bili_jct": "csrf"},
        },
    )
    monkeypatch.setattr(web_app, "verify_cookie", lambda _cfg: {"ok": True, "uname": "测试用户"})

    with TestClient(web_app.app) as client:
        r = client.post("/api/settings/cookie/qr/poll", json={"qrcode_key": "abcdefgh12345678"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "success"
    assert body["verify"]["uname"] == "测试用户"
    assert "cookies" not in body
    assert "sessdata-value" not in r.text

    cookie_file = Path(cfg.source.cookie.file)
    assert cookie_file.is_file()
    text = cookie_file.read_text(encoding="utf-8")
    assert "SESSDATA\tsessdata-value" in text
