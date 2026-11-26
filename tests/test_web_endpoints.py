"""Web 端点：成功路径 + 非法输入。"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from transnote.config import Config


def _cfg(tmp_path):
    return Config(
        app={"data_dir": tmp_path},
        base_dir=tmp_path,
        render={"export_dir": tmp_path / "notes"},
        llm={
            "active_preset": "opencode",
            "presets": {
                "opencode": {
                    "label": "OpenCode Go",
                    "base_url": "https://opencode.example/v1",
                    "model": "deepseek-v4.1-flash",
                    "vision_model": "deepseek-v4.1-flash",
                    "api_key_file": str(tmp_path / "keys" / "opencode.txt"),
                    "timeout_s": 300,
                },
                "deepseek": {
                    "label": "DeepSeek",
                    "base_url": "https://api.deepseek.com/v1",
                    "model": "deepseek-flash",
                    "vision_model": "deepseek-flash",
                    "api_key_file": str(tmp_path / "keys" / "deepseek.txt"),
                    "timeout_s": 120,
                },
            },
        },
    )


def test_spa_shell_and_retired_legacy_route(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    with TestClient(web_app.app) as client:
        shell = client.get("/courses/BVunknown")
        assert shell.status_code == 200
        assert "transNote" in shell.text
        legacy = client.get("/legacy")
        assert legacy.status_code == 200
        assert legacy.text == client.get("/").text
        missing_api = client.get("/api/not-a-real-endpoint")
        assert missing_api.status_code == 404


def test_note_audit_returns_issue_details_and_evidence(tmp_path, monkeypatch):
    import json
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    ep_dir = cfg.data_dir / "courses" / "BVaudit" / "episodes" / "p001"
    ep_dir.mkdir(parents=True)
    (ep_dir / "note.md").write_text(
        '---\nfabrication_issues: 1\n---\n\n## 内容\n\n正文。\n',
        encoding="utf-8",
    )
    (ep_dir / "summary.json").write_text(
        json.dumps(
            {
                "usage": {
                    "quality_score": 87,
                    "review_rounds": 2,
                    "quality": {
                        "hard_warnings": [],
                    },
                    "review": {
                        "final_issues": [
                            {"type": "编造", "detail": "虚构了原文没有的 API", "round": 2},
                            {"type": "事实错误", "detail": "快捷键行为写错", "round": 2},
                            {"type": "准确性", "detail": "把推测写成定论", "round": 2},
                            {"type": "压缩", "detail": "延伸讲解被压缩", "round": 1},
                        ]
                    },
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with TestClient(web_app.app) as client:
        out = client.get("/api/note/audit", params={"course_id": "BVaudit", "idx": 1}).json()
    assert out["fabrication_count"] == 2
    assert {x["type"] for x in out["fabrication"]} == {"编造", "事实错误"}
    assert "unsupported_evidence" not in out
    assert {x["type"] for x in out["issues"]} == {"编造", "事实错误", "准确性", "压缩"}


def test_note_audit_unknown_note_is_404(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    with TestClient(web_app.app) as client:
        assert client.get("/api/note/audit", params={"course_id": "BVnone", "idx": 1}).status_code == 404


def test_meta_reports_asr_environment(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)

    with TestClient(web_app.app) as client:
        payload = client.get("/api/meta").json()
    asr = payload["asr"]
    assert [m["name"] for m in asr["models"]] == ["tiny", "base", "small", "medium", "large-v3"]
    assert all({"downloaded", "download_mb"} <= set(m) for m in asr["models"])
    assert {"ok", "detail"} <= set(asr["cuda"])
    assert asr["cache_dir"]
    assert "general" in {p["key"] for p in payload["course_profiles"]}
    assert payload["defaults"]["vision_concurrency"] == cfg.frames.vision_concurrency


def test_processing_settings_save_and_reset(tmp_path, monkeypatch):
    """网页全局默认值写到 data/web_settings.yaml，并可通过 DELETE 恢复。"""
    import transnote.web.app as web_app

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f'app: {{data_dir: "{tmp_path.as_posix()}"}}\n'
        "frames: {max_per_episode: 20}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(web_app, "config_path", lambda: cfg_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: Config.load(cfg_path))

    with TestClient(web_app.app) as client:
        r = client.post(
            "/api/settings/processing",
            json={
                "frames_max": 45,
                "vision_concurrency": 4,
                "rate_min_interval_ms": 2500,
                "glossary": "Copilot, PyCharm",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["processing"]["frames_max"] == 45
        assert r.json()["processing"]["glossary"] == "Copilot, PyCharm"
        saved = (tmp_path / "web_settings.yaml").read_text(encoding="utf-8")
        assert "max_per_episode: 45" in saved
        assert "min_interval_ms: 2500" in saved
        assert "initial_prompt: Copilot, PyCharm" in saved
        got = client.get("/api/settings").json()["processing"]
        assert got["frames_max"] == 45
        assert got["overridden"] is True

        bad = client.post("/api/settings/processing", json={"vision_concurrency": 9})
        assert bad.status_code == 422

        reset = client.delete("/api/settings/processing")
        assert reset.status_code == 200
        assert not (tmp_path / "web_settings.yaml").exists()
        assert client.get("/api/settings").json()["processing"]["frames_max"] == 20


def test_doctor_endpoint_reports_checks(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        web_app,
        "_doctor_checks",
        lambda _cfg: [
            {"name": "ffmpeg", "status": "ok", "detail": "ffmpeg"},
            {"name": "Cookie", "status": "warn", "detail": "未配置"},
        ],
    )
    with TestClient(web_app.app) as client:
        out = client.get("/api/doctor").json()
    assert out["ok"] is True
    assert {c["name"] for c in out["checks"]} == {"ffmpeg", "Cookie"}


def test_settings_llm_key_is_saved_per_preset(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    monkeypatch.setattr(web_app, "verify_llm", lambda *_a, **_k: {"ok": True, "detail": "ok"})

    with TestClient(web_app.app) as client:
        r = client.post(
            "/api/settings/llm",
            json={"api_key": "oc_sk_test_1234567890", "preset": "opencode"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"]["preset"] == "opencode"
        assert (tmp_path / "keys" / "opencode.txt").read_text(encoding="utf-8") == "oc_sk_test_1234567890"
        assert not (tmp_path / "keys" / "deepseek.txt").exists()

        s = client.get("/api/settings").json()
        assert {x["preset"] for x in s["llm_presets"]} == {"opencode", "deepseek"}

        bad = client.post(
            "/api/settings/llm",
            json={"api_key": "oc_sk_test_1234567890", "preset": "nope"},
        )
        assert bad.status_code == 400


def test_subtitle_upload_accepts_srt_and_rejects_bad_extension(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)

    with TestClient(web_app.app) as client:
        good = client.post(
            "/api/subtitle",
            json={"name": "note.srt", "text": "1\n00:00:00,000 --> 00:00:01,000\nhi\n"},
        )
        assert good.status_code == 200, good.text
        assert good.json()["path"].startswith(str(tmp_path))

        bad = client.post("/api/subtitle", json={"name": "x.exe", "text": "x"})
        assert bad.status_code == 400


def test_retry_rejects_bad_course_profile(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)

    with TestClient(web_app.app) as client:
        r = client.post(
            "/api/retry",
            json={"course_id": "BVx", "course_profile": "bad"},
        )
        assert r.status_code == 400
        r2 = client.post(
            "/api/retry",
            json={"course_id": "BVx", "glossary_mode": "bad"},
        )
        assert r2.status_code == 400


def test_export_rejects_path_like_course_id(tmp_path, monkeypatch):
    import transnote.web.app as web_app

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)

    with TestClient(web_app.app) as client:
        r = client.get("/api/export/docx", params={"course_id": "../../secrets"})
        assert r.status_code == 400


def test_export_docx_builds_a_file(tmp_path, monkeypatch):
    import transnote.web.app as web_app
    from transnote.render.markdown import course_folder_name

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        web_app,
        "course_status",
        lambda _cfg: [{"course_id": "BVx", "title": "测试课", "source_url": "u"}],
    )
    folder = course_folder_name("测试课", "BVx")
    note = tmp_path / "notes" / folder / "001-第一讲.md"
    note.parent.mkdir(parents=True)
    note.write_text("# 第一讲\n\n这是正文。\n", encoding="utf-8")

    with TestClient(web_app.app) as client:
        r = client.get("/api/export/docx", params={"course_id": "BVx"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument"
        )
        assert (tmp_path / "exports" / f"{folder}.docx").is_file()


def test_export_docx_with_idx_only_includes_that_episode(tmp_path, monkeypatch):
    import transnote.web.app as web_app
    from transnote.render.markdown import course_folder_name

    pytest.importorskip("docx")
    from docx import Document

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        web_app,
        "course_status",
        lambda _cfg: [{"course_id": "BVx", "title": "测试课", "source_url": "u"}],
    )
    folder = course_folder_name("测试课", "BVx")
    base = tmp_path / "notes" / folder
    base.mkdir(parents=True)
    (base / "001-第一讲.md").write_text("# 第一讲\n\n第一讲正文。\n", encoding="utf-8")
    (base / "002-第二讲.md").write_text("# 第二讲\n\n第二讲正文。\n", encoding="utf-8")
    (base / "200-第二百讲.md").write_text("# 第二百讲\n\n第二百讲正文。\n", encoding="utf-8")
    (base / "1000-第一千讲.md").write_text("# 第一千讲\n\n第一千讲正文。\n", encoding="utf-8")
    stale = base / "002-旧标题.md"
    stale.write_text("# 旧标题\n\n旧内容。\n", encoding="utf-8")
    os.utime(stale, (1, 1))

    with TestClient(web_app.app) as client:
        r = client.get("/api/export/docx", params={"course_id": "BVx", "idx": 2})
        assert r.status_code == 200, r.text
        out = tmp_path / "exports" / f"{folder}-p002.docx"
        assert out.is_file()
        text = "\n".join(p.text for p in Document(out).paragraphs)
        assert "第二讲正文" in text
        assert "第一讲正文" not in text
        assert "旧内容" not in text

        missing = client.get("/api/export/docx", params={"course_id": "BVx", "idx": 99})
        assert missing.status_code == 404

        whole = client.get("/api/export/docx", params={"course_id": "BVx"})
        assert whole.status_code == 200, whole.text
        whole_out = tmp_path / "exports" / f"{folder}.docx"
        whole_text = "\n".join(p.text for p in Document(whole_out).paragraphs)
        assert "第二讲正文" in whole_text
        assert "旧内容" not in whole_text
        # 千集课程必须按整数排序，1000 不能排在 200 前面。
        assert whole_text.index("第二百讲正文") < whole_text.index("第一千讲正文")
