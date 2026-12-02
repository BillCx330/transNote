"""首次启动向导：状态读写、meta 标记和坏文件容错。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from transnote.config import Config


def _cfg(tmp_path):
    return Config(app={"data_dir": tmp_path}, base_dir=tmp_path)


def test_onboarding_roundtrip_and_meta(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    with TestClient(web_app.app) as client:
        first = client.get("/api/onboarding")
        assert first.status_code == 200
        body = first.json()
        assert body["done"] is False
        assert body["doctor"]["checks"]
        assert body["presets"]
        assert client.get("/api/meta").json()["onboarding_done"] is False

        done = client.post("/api/onboarding/complete").json()
        assert done["done"] is True
        assert done["completed_at"]
        assert (tmp_path / "onboarding.json").is_file()
        assert client.get("/api/meta").json()["onboarding_done"] is True

        again = client.post("/api/onboarding/complete").json()
        assert again["completed_at"] == done["completed_at"]

        reset = client.delete("/api/onboarding").json()
        assert reset["done"] is False
        assert client.get("/api/meta").json()["onboarding_done"] is False


def test_onboarding_corrupt_state_is_not_fatal(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    (tmp_path / "onboarding.json").write_text("{not json", encoding="utf-8")
    with TestClient(web_app.app) as client:
        body = client.get("/api/onboarding").json()
        assert body["done"] is False
        assert client.get("/api/meta").json()["onboarding_done"] is False
