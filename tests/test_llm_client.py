"""LLM 客户端的失败分支：重试、降级、致命错误。

这些分支只在真实网络抖动/供应商不兼容时才会走到，靠实跑碰运气不现实，
所以用假 transport 把它们固定下来。
"""

from __future__ import annotations

import threading

import httpx
import pytest

from transnote.errors import ErrorCode, TransNoteError
from transnote.llm import client as client_mod
from transnote.llm.client import LlmClient


class FakeResponse:
    def __init__(self, status: int, payload: dict | None = None) -> None:
        self.status_code = status
        self._payload = payload or {}
        self.text = str(self._payload)
        self.request = httpx.Request("POST", "https://example.com/chat/completions")

    def json(self) -> dict:
        return self._payload


class FakeHttp:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.payloads: list[dict] = []
        self.headers: list[dict] = []

    def post(self, url, *, json=None, headers=None, **kwargs):  # noqa: A002
        self.payloads.append(json)
        self.headers.append(headers or {})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _client(script: list) -> tuple[LlmClient, FakeHttp]:
    c = LlmClient("https://example.com/v1", "deepseek-flash", "sk-test", max_retries=2)
    http = FakeHttp(script)
    c._client = lambda: http  # type: ignore[method-assign]
    return c, http


def _ok(content: str = '{"a": 1}') -> FakeResponse:
    return FakeResponse(
        200,
        {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )


def test_retries_on_429_then_succeeds(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    c, http = _client([FakeResponse(429), _ok()])
    assert c.chat_json("s", "u") == {"a": 1}
    assert len(http.payloads) == 2
    assert c.usage.retries == 1


def test_client_uses_one_http_client_per_thread():
    c = LlmClient("https://example.com/v1", "m", "k")
    clients: dict[int, object] = {}

    def worker() -> None:
        clients[threading.get_ident()] = c._client()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(x) for x in clients.values()}) == 2
    c.close()


def test_extract_json_ignores_trailing_prose():
    assert LlmClient._extract_json('前言 {"a": 1} 后记 {"b": 2}') == {"a": 1}


def test_vision_does_not_inherit_text_reasoning(tmp_path):
    img = tmp_path / "frame.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    c = LlmClient("https://example.com/v1", "m", "k", reasoning_effort="high")
    seen: dict = {}

    def fake_post(payload):
        seen.update(payload)
        return {"choices": [{"message": {"content": "画面文字"}}]}

    c._post = fake_post
    c._charge = lambda _data: None
    assert c.chat_vision("s", "u", [img]) == "画面文字"
    assert "reasoning_effort" not in seen


def test_retry_after_does_not_overwrite_request_headers(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    limited = FakeResponse(429)
    limited.headers = {"Retry-After": "1", "Server": "upstream"}
    c, http = _client([limited, _ok()])
    assert c.chat_json("s", "u") == {"a": 1}
    assert http.headers[1]["Authorization"] == "Bearer sk-test"
    assert http.headers[1]["Content-Type"] == "application/json"
    assert "Server" not in http.headers[1]


def test_chat_tools_retries_truncated_output(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    truncated = FakeResponse(
        200,
        {
            "choices": [{"message": {"content": '{"a":'}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )
    c, http = _client([truncated, _ok()])
    reply = c.chat_tools([{"role": "user", "content": "x"}], [], max_tokens=100)
    assert len(http.payloads) == 2
    assert http.payloads[1]["max_tokens"] == 200
    assert reply.message.get("content") == '{"a": 1}'


def test_chat_vision_reasoning_is_independent(tmp_path):
    """视觉默认不跟随文本思考开关；只有显式 vision_reasoning_effort 才下发。"""
    img = tmp_path / "x.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")

    def run(**kwargs) -> dict:
        client = LlmClient("https://example.com/v1", "deepseek-flash", "sk-test", **kwargs)
        seen: dict = {}

        def fake_post(payload: dict) -> dict:
            seen.update(payload)
            return {"choices": [{"message": {"content": "42"}}]}

        client._post = fake_post  # type: ignore[method-assign]
        assert client.chat_vision("sys", "图里是什么", [img]) == "42"
        return seen

    assert "reasoning_effort" not in run()
    assert "reasoning_effort" not in run(reasoning_effort="high")
    assert run(vision_reasoning_effort="low")["reasoning_effort"] == "low"


def test_retries_on_timeout_then_succeeds(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    c, http = _client([httpx.ReadTimeout("slow"), _ok()])
    assert c.chat_json("s", "u") == {"a": 1}
    assert len(http.payloads) == 2


def test_all_timeouts_become_llm_failed(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    c, _ = _client([httpx.ReadTimeout("a"), httpx.ReadTimeout("b"), httpx.ReadTimeout("c")])
    with pytest.raises(TransNoteError) as exc:
        c.chat_json("s", "u")
    assert exc.value.code == ErrorCode.LLM_FAILED


def test_drops_response_format_when_provider_rejects_it(monkeypatch):
    """有的兼容端点不认 response_format：去掉重试一次，而不是整集失败。"""
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    c, http = _client([FakeResponse(400), _ok()])
    assert c.chat_json("s", "u") == {"a": 1}
    assert "response_format" in http.payloads[0]
    assert "response_format" not in http.payloads[1]


def test_remembers_unsupported_response_format(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)
    c, http = _client([FakeResponse(400), _ok(), _ok()])
    assert c.chat_json("s", "u") == {"a": 1}
    assert c.chat_json("s", "u") == {"a": 1}
    # 第一次请求 + 去掉字段重试 + 第二次请求；第二次不再先失败一次。
    assert "response_format" not in http.payloads[2]


def test_retries_dirty_json_200_response(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)

    class Dirty(FakeResponse):
        def json(self):
            raise ValueError("not json")

    c, http = _client([Dirty(200), _ok()])
    assert c.chat_json("s", "u") == {"a": 1}
    assert len(http.payloads) == 2


def test_other_400_is_fatal_with_body():
    """去掉 response_format 后仍然 400：报错并带上服务端原文。"""
    c, http = _client([FakeResponse(400), FakeResponse(400, {"error": "bad model"})])
    with pytest.raises(TransNoteError) as exc:
        c.chat_json("s", "u")
    assert exc.value.code == ErrorCode.LLM_FAILED
    assert "bad model" in str(exc.value)
    assert len(http.payloads) == 2


def test_chat_tools_converts_tool_rejection():
    from transnote.llm.client import ToolsUnsupported

    c, _ = _client([FakeResponse(400, {"error": "tools is not supported"})])
    with pytest.raises(ToolsUnsupported):
        c.chat_tools([{"role": "user", "content": "hi"}], [{"type": "function"}])


def test_sends_opencode_session_and_user_agent():
    """OpenCode Go 不带 x-opencode-session 会 400，且要求非通用 UA。"""
    c, http = _client([_ok()])
    c.chat_json("s", "u")
    headers = http.headers[0]
    assert headers["x-opencode-session"].startswith("transnote-")
    assert headers["User-Agent"].startswith("transNote/")


def test_accepts_explicit_session_id():
    c = LlmClient(
        "https://example.com/v1",
        "deepseek-flash",
        "sk-test",
        session_id="transnote-BV1x-p001",
    )
    http = FakeHttp([_ok()])
    c._client = lambda: http  # type: ignore[method-assign]
    c.chat_json("s", "u")
    assert http.headers[0]["x-opencode-session"] == "transnote-BV1x-p001"


def test_total_timeout_aborts_a_hung_request():
    """服务端慢速心跳会重置 read timeout；总时长看门狗必须能关闭连接。"""
    import threading
    import time

    class HungHttp:
        def __init__(self) -> None:
            self.closed = threading.Event()

        def post(self, *_a, **_kw):
            self.closed.wait(2)
            raise RuntimeError("client closed")

        def close(self) -> None:
            self.closed.set()

    c = LlmClient(
        "https://example.com/v1",
        "deepseek-flash",
        "sk-test",
        timeout_s=0.1,
        max_retries=0,
    )
    c._http_local.client = HungHttp()  # type: ignore[assignment]
    started = time.monotonic()
    with pytest.raises(TransNoteError) as exc:
        c.chat_json("s", "u")
    assert exc.value.code == ErrorCode.LLM_FAILED
    assert time.monotonic() - started < 1.5
