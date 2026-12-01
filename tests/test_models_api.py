"""网页模型列表接口：返回当前 Key 能用的模型，且不泄露密钥。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient


def _cfg_with_key(key: str = "sk-test"):
    return SimpleNamespace(
        llm=SimpleNamespace(api_key=key, model="x", base_url="https://example.com/v1", active_preset="")
    )


def test_models_endpoint_maps_fields(monkeypatch) -> None:
    import transnote.web.app as web_app

    monkeypatch.setattr(web_app, "_cfg", _cfg_with_key)

    class Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "data": [
                    {
                        "id": "deepseek-flash",
                        "name": "DeepSeek-V4.1-Flash",
                        "input_modalities": ["text", "image"],
                        "context_window": 1048576,
                        "max_output_tokens": 393216,
                    },
                    {"id": "text-only", "name": "Text", "input_modalities": ["text"]},
                ]
            }

    monkeypatch.setattr(web_app.httpx, "get", lambda *a, **k: Resp())
    with TestClient(web_app.app) as client:
        r = client.get("/api/models")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["models"][0]["name"] == "DeepSeek-V4.1-Flash"
    assert d["models"][0]["input_modalities"] == ["text", "image"]
    assert d["models"][1]["context_window"] == 0
    assert "api_key" not in d and "sk-" not in r.text


def test_models_endpoint_maps_opencode_metadata(monkeypatch) -> None:
    """OpenCode Go 用 modalities/limit/capabilities，不能把能力标签丢成空。"""
    import transnote.web.app as web_app

    monkeypatch.setattr(web_app, "_cfg", _cfg_with_key)

    class Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "data": [
                    {
                        "id": "deepseek-v4.1-flash",
                        "name": "DeepSeek V4.1 Flash 1017",
                        "modalities": {"input": ["text", "image/jpeg"], "output": ["text"]},
                        "limit": {"context": 1000000, "output": 384000},
                        "capabilities": {
                            "tools": {"supported": True},
                            "reasoning": {"supported": True},
                        },
                    }
                ]
            }

    monkeypatch.setattr(web_app.httpx, "get", lambda *a, **k: Resp())
    with TestClient(web_app.app) as client:
        r = client.get("/api/models")
    assert r.status_code == 200
    m = r.json()["models"][0]
    assert m["input_modalities"] == ["text", "image/jpeg"]
    assert m["context_window"] == 1000000
    assert m["max_output_tokens"] == 384000
    assert m["supports_tools"] is True
    assert m["supports_reasoning"] is True


def test_models_endpoint_without_key(monkeypatch) -> None:
    import transnote.web.app as web_app

    class Cfg:
        class Llm:
            api_key = None
            model = "x"
            base_url = "https://example.com/v1"

        llm = Llm()

    monkeypatch.setattr(web_app, "_cfg", lambda: Cfg())
    with TestClient(web_app.app) as client:
        r = client.get("/api/models")
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert "API Key" in r.json()["error"]
