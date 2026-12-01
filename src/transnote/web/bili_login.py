"""B 站扫码登录：生成二维码、轮询结果、提取 Cookie。

只走 B 站网页登录公开使用的两个接口，不碰账号密码：
- `qrcode/generate`：拿二维码内容和一次性 key
- `qrcode/poll`：用户扫码/确认后，响应里带登录 Cookie

Cookie 只在扫码确认后返回给本机 Web 层保存；这个模块不写文件、不读浏览器数据。
"""

from __future__ import annotations

import re
import urllib.parse

import httpx

from ..source.bili_api import UA, _is_bili_domain

_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
_SOURCE = "main-fe-header"
_TIMEOUT = 15.0

# 轮询接口的 data.code：86101 未扫码 / 86090 已扫码未确认 / 86038 已过期
_STATE_BY_CODE = {
    86101: "waiting",
    86090: "scanned",
    86038: "expired",
}

# 扫码成功后可能出现的 Cookie。只收 B 站域，避免把外站 Cookie 带进 secrets。
_LOGIN_COOKIE_NAMES = {
    "SESSDATA",
    "bili_jct",
    "DedeUserID",
    "DedeUserID__ckMd5",
    "sid",
    "buvid3",
    "buvid4",
    "buvid_fp",
    "buvid_fp_plain",
    "b_nut",
    "CURRENT_FNVAL",
    "CURRENT_QUALITY",
    "PVID",
    "rpdid",
    "LIVE_BUVID",
    "_uuid",
}


def _headers() -> dict[str, str]:
    return {
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }


def _client() -> httpx.Client:
    return httpx.Client(headers=_headers(), timeout=_TIMEOUT, follow_redirects=True)


def generate() -> dict:
    """生成登录二维码。返回 {ok, url, qrcode_key, expires_in} 或 {ok:False, detail}。"""
    try:
        with _client() as client:
            resp = client.get(_GENERATE_URL, params={"source": _SOURCE})
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        return {"ok": False, "detail": f"二维码接口请求失败：{type(e).__name__}"}

    if int(payload.get("code") or 0) != 0:
        return {"ok": False, "detail": str(payload.get("message") or "二维码接口返回错误")}

    data = payload.get("data") or {}
    url = str(data.get("url") or "")
    key = str(data.get("qrcode_key") or "")
    if not url or not key:
        return {"ok": False, "detail": "二维码接口没有返回 url / qrcode_key"}
    # 只让前端渲染 B 站域名的二维码；即使接口被劫持也不把用户带到外站。
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not _is_bili_domain(host):
        return {"ok": False, "detail": "二维码地址不是 B 站域名，已拒绝"}
    return {"ok": True, "url": url, "qrcode_key": key, "expires_in": 180}


def extract_cookies(response: httpx.Response, data_url: str = "") -> dict[str, str]:
    """从轮询响应的 Set-Cookie 和成功 URL 的 query 中提取登录 Cookie。"""
    out: dict[str, str] = {}
    for cookie in response.cookies.jar:
        if _is_bili_domain(cookie.domain) and cookie.name and cookie.value:
            out[cookie.name] = cookie.value

    if data_url:
        try:
            query = urllib.parse.urlsplit(data_url).query
        except ValueError:
            query = ""
        for name, value in urllib.parse.parse_qsl(query, keep_blank_values=False):
            if name in _LOGIN_COOKIE_NAMES and value:
                out[name] = value
    return out


def poll(qrcode_key: str) -> dict:
    """轮询一次扫码状态。

    返回 `{ok, state, detail}`，state 为 waiting/scanned/expired/success/error。
    success 时额外带 `cookies`。
    """
    key = (qrcode_key or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", key):
        return {"ok": False, "state": "error", "detail": "二维码 key 格式不正确"}

    try:
        with _client() as client:
            resp = client.get(_POLL_URL, params={"qrcode_key": key, "source": _SOURCE})
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        return {"ok": False, "state": "error", "detail": f"扫码状态请求失败：{type(e).__name__}"}

    if int(payload.get("code") or 0) != 0:
        return {
            "ok": False,
            "state": "error",
            "detail": str(payload.get("message") or "扫码接口返回错误"),
        }

    data = payload.get("data") or {}
    code = int(data.get("code") or 0)
    if code == 0:
        cookies = extract_cookies(resp, str(data.get("url") or ""))
        if not cookies.get("SESSDATA"):
            return {
                "ok": False,
                "state": "error",
                "detail": "扫码成功，但没有拿到 SESSDATA；请刷新二维码重试",
            }
        return {"ok": True, "state": "success", "cookies": cookies}

    state = _STATE_BY_CODE.get(code)
    if state:
        return {
            "ok": True,
            "state": state,
            "detail": str(data.get("message") or ""),
        }
    return {
        "ok": False,
        "state": "error",
        "detail": str(data.get("message") or f"未知扫码状态 {code}"),
    }
