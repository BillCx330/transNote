"""任务历史、回收站与数据维护：删除必须可恢复，历史必须可追溯。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from transnote.config import Config
from transnote.domain.models import Course, Episode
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
    return cfg, folder, ep_dir, note_dir


def _client(monkeypatch, cfg):
    import transnote.web.app as web_app

    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    return TestClient(web_app.app), web_app


def test_run_history_and_log_endpoint(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    log_path = cfg.data_dir / "runs" / "000001.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("第一行\\n第二行\\n", encoding="utf-8")
    run_id = db.create_run(
        course_id="BVtest",
        source_url="https://example.com/BVtest",
        title="测试 Python 课",
        kind="grab",
        quality="balanced",
        course_profile="programming",
        config={"url": "https://example.com/BVtest", "quality": "balanced"},
        total=1,
        log_path=str(log_path),
    )
    db.finish_run(run_id, "done", done=1, failed=0, total=1)
    db.close()

    client, _ = _client(monkeypatch, cfg)
    with client:
        detail = client.get("/api/courses/BVtest").json()
        assert detail["last_run"]["course_profile"] == "programming"
        assert detail["last_run"]["config"]["quality"] == "balanced"
        runs = client.get("/api/runs").json()["items"]
        assert runs[0]["id"] == run_id
        assert runs[0]["log_url"] == f"/api/runs/{run_id}/log"
        text = client.get(f"/api/runs/{run_id}/log")
        assert text.status_code == 200
        assert "第一行" in text.text


def test_finish_run_clears_stale_error_when_done(tmp_path):
    """服务重启标记过 error 后任务又正常跑完，历史页不能同时显示 done + 中断。"""
    cfg, *_ = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    run_id = db.create_run(
        course_id="BVtest",
        source_url="https://example.com/BVtest",
        title="测试 Python 课",
        kind="grab",
        total=1,
    )
    db.fail_stale_runs()
    assert db.get_run(run_id)["status"] == "failed"
    db.finish_run(run_id, "done", done=1, failed=0, total=1, error="")
    row = db.get_run(run_id)
    assert row["status"] == "done"
    assert not row["error"]
    db.close()


def test_startup_marks_orphan_runs_failed(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    stale_id = db.create_run(
        course_id="BVtest",
        source_url="https://example.com/BVtest",
        title="测试 Python 课",
        kind="grab",
        quality="balanced",
        total=1,
    )
    db.close()

    client, _ = _client(monkeypatch, cfg)
    with client:
        pass

    db = Database(cfg.data_dir / "transnote.db")
    row = db.get_run(stale_id)
    assert row is not None
    assert row["status"] == "failed"
    assert "服务重启" in (row["error"] or "")
    assert row["finished_at"]
    db.close()


def test_note_download_respects_emoji_frontmatter(tmp_path, monkeypatch):
    cfg, _folder, ep_dir, _note_dir = _setup(tmp_path)
    note = ep_dir / "note.md"
    note.write_text(
        "---\ntitle: 测试\nemoji_headings: true\n---\n\n## 🧪 标题\n\n正文\n",
        encoding="utf-8",
    )
    client, _ = _client(monkeypatch, cfg)
    with client:
        kept = client.get("/api/note?course_id=BVtest&idx=1&download=1")
        assert kept.status_code == 200
        assert "🧪" in kept.text

        note.write_text(
            "---\ntitle: 测试\nemoji_headings: false\n---\n\n## 🧪 标题\n\n正文\n",
            encoding="utf-8",
        )
        stripped = client.get("/api/note?course_id=BVtest&idx=1&download=1")
        assert stripped.status_code == 200
        assert "🧪" not in stripped.text
        assert "## 标题" in stripped.text


def test_course_delete_goes_to_trash_and_restores(tmp_path, monkeypatch):
    cfg, folder, ep_dir, note_dir = _setup(tmp_path)
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.request(
            "DELETE",
            "/api/courses/BVtest",
            json={"records": True, "data": True, "notes": True},
        )
        assert r.status_code == 200, r.text
        trash_id = r.json()["trash_id"]
        assert trash_id
        assert not ep_dir.exists()
        assert not note_dir.exists()
        assert client.get("/api/courses/BVtest").status_code == 404

        trash = client.get("/api/trash").json()
        assert trash["total"] == 1
        assert trash["items"][0]["kind"] == "course"

        restored = client.post(f"/api/trash/{trash_id}/restore")
        assert restored.status_code == 200, restored.text

    assert ep_dir.exists()
    assert note_dir.exists()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_course("BVtest") is not None
        assert db.get_episode("BVtest", 1) is not None
    finally:
        db.close()


def test_notes_only_delete_also_removes_data_note(tmp_path, monkeypatch):
    cfg, _folder, ep_dir, _note_dir = _setup(tmp_path)
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.request(
            "DELETE",
            "/api/courses/BVtest/episodes/1",
            json={"records": False, "data": False, "notes": True},
        )
        assert r.status_code == 200, r.text
        # 阅读页读取的是 data 里的 note.md，不能只删 notes/ 副本。
        assert not (ep_dir / "note.md").exists()
        assert (ep_dir / "segments.jsonl").exists()
        restored = client.post(f"/api/trash/{r.json()['trash_id']}/restore")
        assert restored.status_code == 200, restored.text
    assert (ep_dir / "note.md").exists()


def test_orphan_scan_ignores_hidden_and_personal_dirs(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    root = cfg.render.export_dir
    (root / ".obsidian").mkdir()
    personal = root / "MyVault"
    personal.mkdir()
    (personal / "todo.md").write_text("个人笔记，不是 transNote 导出", encoding="utf-8")

    client, _ = _client(monkeypatch, cfg)
    with client:
        usage = client.get("/api/data/usage").json()
        paths = {x["path"] for x in usage["orphans"]["items"]}
        assert not any(".obsidian" in p or "MyVault" in p for p in paths)


def test_episode_delete_goes_to_trash_and_restores(tmp_path, monkeypatch):
    cfg, _folder, ep_dir, note_dir = _setup(tmp_path)
    note_file = note_dir / note_basename(SimpleNamespace(idx=1, title="第一讲"))
    whole = cfg.data_dir / "exports" / f"{_folder}.docx"
    whole.parent.mkdir(parents=True, exist_ok=True)
    whole.write_bytes(b"old-whole-course")
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.request(
            "DELETE",
            "/api/courses/BVtest/episodes/1",
            json={"records": True, "data": True, "notes": True},
        )
        assert r.status_code == 200, r.text
        trash_id = r.json()["trash_id"]
        assert not ep_dir.exists()
        assert not note_file.exists()
        # 整课缓存只是失效，不能跟着单集进回收站。
        assert not whole.exists()
        detail = client.get("/api/courses/BVtest").json()
        assert detail["episodes"] == []
        restored = client.post(f"/api/trash/{trash_id}/restore")
        assert restored.status_code == 200, restored.text

    assert ep_dir.exists()
    assert note_file.exists()
    assert not whole.exists()
    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_episode("BVtest", 1) is not None
    finally:
        db.close()


def test_single_episode_docx_is_not_an_orphan(tmp_path, monkeypatch):
    cfg, folder, _ep_dir, _note_dir = _setup(tmp_path)
    exports = cfg.data_dir / "exports"
    exports.mkdir(parents=True)
    single = exports / f"{folder}-p001.docx"
    single.write_bytes(b"docx")

    client, _ = _client(monkeypatch, cfg)
    with client:
        usage = client.get("/api/data/usage").json()
        paths = {x["path"] for x in usage["orphans"]["items"]}
        assert str(single) not in paths


def test_data_usage_and_orphan_cleanup(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    orphan = cfg.data_dir / "courses" / "BVorphan" / "episodes" / "p001"
    orphan.mkdir(parents=True)
    (orphan / "note.md").write_text("orphan", encoding="utf-8")

    client, _ = _client(monkeypatch, cfg)
    with client:
        usage = client.get("/api/data/usage").json()
        assert usage["parts"]["courses"] > 0
        assert any(x["course_id"] == "BVorphan" for x in usage["orphans"]["items"])

        cleaned = client.post("/api/data/cleanup", json={"orphans": True})
        assert cleaned.status_code == 200, cleaned.text
        assert cleaned.json()["orphans_moved"] >= 1
        assert not orphan.exists()
        trash = client.get("/api/trash").json()
        assert any(x["kind"] == "orphans" for x in trash["items"])


def test_grab_records_run_history_and_saved_config(tmp_path, monkeypatch):
    import time

    import transnote.web.app as web_app
    from transnote.domain.models import Course
    from transnote.pipeline.runner import EpisodeResult, RunReport

    cfg, *_ = _setup(tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)

    def fake_run(_cfg, _url, **kwargs):
        course = Course(
            id="BVtest",
            source_url="https://example.com/BVtest",
            bvid="BVtest",
            title="测试 Python 课",
            up_name="UP",
            cover_url="",
            structure="pages",
            pages=[],
        )
        return RunReport(course=course, results=[EpisodeResult(1, "第一讲", "done")])

    monkeypatch.setattr(web_app, "run_course", fake_run)
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.post(
            "/api/grab",
            json={
                "url": "https://example.com/BVtest",
                "quality": "balanced",
                "course_profile": "programming",
            },
        )
        assert r.status_code == 200, r.text
        run_id = r.json()["run_id"]
        deadline = time.time() + 5
        item = None
        while time.time() < deadline:
            items = client.get("/api/runs").json()["items"]
            item = next((x for x in items if x["id"] == run_id), None)
            if item and item["status"] != "running":
                break
            time.sleep(0.02)
        assert item is not None
        assert item["status"] == "done"
        assert item["done"] == 1 and item["total"] == 1
        assert item["course_profile"] == "programming"
        assert item["config"]["course_profile"] == "programming"
        assert item["log_url"]
        log = client.get(item["log_url"])
        assert log.status_code == 200
        detail = client.get("/api/courses/BVtest").json()
        assert detail["last_run"]["id"] == run_id


def test_retry_uses_saved_run_config(tmp_path, monkeypatch):
    import time

    import transnote.web.app as web_app
    from transnote.domain.models import Course
    from transnote.pipeline.runner import EpisodeResult, RunReport
    from transnote.store.db import Database

    cfg, *_ = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    ep = db.get_episode("BVtest", 1)
    db.set_episode_status(ep["id"], "failed")
    db.close()

    seen = {}
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)

    def fake_run(run_cfg, _url, **kwargs):
        seen["quality"] = run_cfg.quality.profile
        seen["profile"] = kwargs.get("course_profile")
        seen["only"] = kwargs.get("only")
        course = Course(
            id="BVtest",
            source_url="https://example.com/BVtest",
            bvid="BVtest",
            title="测试 Python 课",
            up_name="UP",
            cover_url="",
            structure="pages",
            pages=[],
        )
        return RunReport(course=course, results=[EpisodeResult(1, "第一讲", "done")])

    monkeypatch.setattr(web_app, "run_course", fake_run)
    client, _ = _client(monkeypatch, cfg)
    with client:
        r = client.post(
            "/api/retry",
            json={
                "course_id": "BVtest",
                "idxs": [1],
                "config": {"quality": "draft", "course_profile": "math", "glossary_mode": "title"},
            },
        )
        assert r.status_code == 200, r.text
        run_id = r.json()["run_id"]
        deadline = time.time() + 5
        item = None
        while time.time() < deadline:
            items = client.get("/api/runs").json()["items"]
            item = next((x for x in items if x["id"] == run_id), None)
            if item and item["status"] != "running":
                break
            time.sleep(0.02)
        assert item is not None and item["status"] == "done"
        assert seen == {"quality": "draft", "profile": "math", "only": [1]}
        assert item["quality"] == "draft"
        assert item["course_profile"] == "math"
        assert item["config"]["glossary_mode"] == "title"


def test_search_finds_course_and_note_text(tmp_path, monkeypatch):
    cfg, *_ = _setup(tmp_path)
    note = cfg.data_dir / "courses" / "BVtest" / "episodes" / "p001" / "note.md"
    note.write_text("---\ntitle: 第一讲\n---\n\n元组用小括号定义，单元素要加逗号。\n", encoding="utf-8")
    client, _ = _client(monkeypatch, cfg)
    with client:
        by_course = client.get("/api/search", params={"q": "测试 Python"}).json()["items"]
        assert any(x["type"] == "course" for x in by_course)
        by_note = client.get("/api/search", params={"q": "小括号"}).json()["items"]
        assert any(x["type"] == "episode" and x["idx"] == 1 for x in by_note)
        assert by_note[0]["snippet"]
        assert "?q=" in by_note[0]["href"]


def test_search_links_pending_episode_to_course_not_reader(tmp_path, monkeypatch):
    from transnote.domain.models import Episode
    from transnote.store.db import Database

    cfg, *_ = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    db.upsert_episode(
        Episode(
            id="BVtest_p002",
            course_id="BVtest",
            idx=2,
            bvid="BVtest",
            cid=2,
            title="第二讲 未生成",
            duration_ms=60_000,
            page_url="https://example.com/BVtest?p=2",
        )
    )
    db.close()

    client, _ = _client(monkeypatch, cfg)
    with client:
        before = client.get("/api/search", params={"q": "第二讲"}).json()["items"]
        pending = next(x for x in before if x["idx"] == 2)
        assert pending["has_note"] is False
        assert pending["href"] == "/courses/BVtest?tab=episodes"

        note = cfg.data_dir / "courses" / "BVtest" / "episodes" / "p002" / "note.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("# 第二讲\n", encoding="utf-8")
        after = client.get("/api/search", params={"q": "第二讲"}).json()["items"]
        ready = next(x for x in after if x["idx"] == 2)
        assert ready["has_note"] is True
        assert ready["href"] == "/courses/BVtest/episodes/2?q=%E7%AC%AC%E4%BA%8C%E8%AE%B2"
