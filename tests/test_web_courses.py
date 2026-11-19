"""课程库 / 删除接口：搜索、分页、删除范围与运行中保护。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from transnote.config import Config
from transnote.domain.models import Course, Episode, Page
from transnote.render.markdown import course_folder_name, note_basename
from transnote.store.artifacts import ArtifactStore
from transnote.store.db import Database


def _setup(tmp_path):
    cfg = Config(
        app={"data_dir": tmp_path / "data"},
        base_dir=tmp_path,
        render={"export_dir": tmp_path / "notes"},
    )
    db = Database(cfg.data_dir / "transnote.db")
    course = Course(
        id="BVtest",
        source_url="https://example.com/BVtest",
        bvid="BVtest",
        title="测试 Python 课",
        up_name="测试 UP",
        cover_url="https://example.com/cover.jpg",
        structure="pages",
        pages=[],
    )
    ep = Episode(
        id="BVtest_p001",
        course_id="BVtest",
        idx=1,
        bvid="BVtest",
        cid=1,
        title="第一讲",
        duration_ms=60_000,
        page_url="https://example.com/BVtest?p=1",
    )
    db.upsert_course(course)
    db.upsert_episode(ep)
    db.set_episode_status(ep.id, "done")
    db.close()

    store = ArtifactStore(cfg.data_dir)
    ep_dir = store.episode_dir("BVtest", 1, create=True)
    (ep_dir / "segments.jsonl").write_text("{}\n", encoding="utf-8")
    (ep_dir / "note.md").write_text("# 第一讲\n", encoding="utf-8")
    folder = course_folder_name(course.title, course.id)
    note_dir = cfg.render.export_dir / folder
    note_dir.mkdir(parents=True)
    (note_dir / note_basename(SimpleNamespace(idx=1, title="第一讲"))).write_text(
        "# 第一讲\n", encoding="utf-8"
    )
    (note_dir / "assets" / ep.id).mkdir(parents=True)
    return cfg, folder, ep_dir, note_dir


def _client(monkeypatch, cfg):
    import transnote.web.app as web_app

    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    return TestClient(web_app.app), web_app


def test_course_list_search_and_overview(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    client, _ = _client(monkeypatch, cfg)
    with client:
        data = client.get("/api/courses", params={"q": "python"}).json()
        assert data["total"] == 1
        assert data["items"][0]["notes"] == 1
        assert data["items"][0]["cover_url"].endswith("cover.jpg")

        overview = client.get("/api/overview").json()
        assert overview["stats"]["courses"] == 1
        assert overview["stats"]["done"] == 1
        assert overview["stats"]["notes"] == 1

        detail = client.get("/api/courses/BVtest").json()
        assert detail["course"]["title"] == "测试 Python 课"
        assert detail["episodes"][0]["has_note"] is True


def test_delete_course_record_keeps_files_by_default(tmp_path, monkeypatch):
    cfg, _folder, ep_dir, note_dir = _setup(tmp_path)
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.request("DELETE", "/api/courses/BVtest", json={})
        assert r.status_code == 200, r.text
        assert r.json()["data"] is False
    assert ep_dir.exists()
    assert note_dir.exists()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_course("BVtest") is None
        assert db.get_episode("BVtest", 1) is None
    finally:
        db.close()


def test_delete_course_data_and_notes_needs_confirm(tmp_path, monkeypatch):
    cfg, _folder, ep_dir, note_dir = _setup(tmp_path)
    client, _ = _client(monkeypatch, cfg)
    with client:
        bad = client.request(
            "DELETE", "/api/courses/BVtest",
            json={"records": False, "data": True, "notes": True, "confirm": "错"},
        )
        assert bad.status_code == 400
        ok = client.request(
            "DELETE", "/api/courses/BVtest",
            json={"records": True, "data": True, "notes": True, "confirm": "测试 Python 课"},
        )
        assert ok.status_code == 200, ok.text
    assert not ep_dir.exists()
    assert not note_dir.exists()


def test_delete_episode_note_only_keeps_record_and_artifacts(tmp_path, monkeypatch):
    cfg, _folder, ep_dir, note_dir = _setup(tmp_path)
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.request(
            "DELETE", "/api/courses/BVtest/episodes/1",
            json={"records": False, "data": False, "notes": True},
        )
        assert r.status_code == 200, r.text
    assert ep_dir.exists()
    assert not (note_dir / "001-第一讲.md").exists()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_episode("BVtest", 1) is not None
    finally:
        db.close()


def test_delete_is_blocked_while_course_is_running(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    client, web_app = _client(monkeypatch, cfg)
    with web_app._lock:
        web_app._state["running"] = True
        web_app._state["course_id"] = "BVtest"
    try:
        with client:
            r = client.request("DELETE", "/api/courses/BVtest", json={})
            assert r.status_code == 409
    finally:
        with web_app._lock:
            web_app._state["running"] = False
            web_app._state["course_id"] = ""
