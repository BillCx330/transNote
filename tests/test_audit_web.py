"""审计修复回归：Host 校验、任务状态、维护互斥、恢复原子性与搜索。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import transnote.web.app as web_app
from transnote.config import Config
from transnote.domain.models import Course, Episode
from transnote.pipeline.runner import RunReport
from transnote.render.markdown import course_folder_name, note_basename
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
        cover_url="",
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

    ep_dir = cfg.data_dir / "courses" / "BVtest" / "episodes" / "p001"
    ep_dir.mkdir(parents=True)
    (ep_dir / "note.md").write_text("# 第一讲\n", encoding="utf-8")
    note_dir = cfg.render.export_dir / course_folder_name(course.title, course.id)
    note_dir.mkdir(parents=True)
    (note_dir / note_basename(SimpleNamespace(idx=1, title="第一讲"))).write_text(
        "# 第一讲\n", encoding="utf-8"
    )
    return cfg, ep_dir, note_dir


def _client(monkeypatch, cfg):
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    return TestClient(web_app.app)


def _wait_idle(timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with web_app._lock:
            if not web_app._state.running:
                return
        time.sleep(0.02)
    raise AssertionError("后台任务没有在超时内结束")


def _course() -> Course:
    return Course(
        id="BVtest",
        source_url="https://example.com/BVtest",
        bvid="BVtest",
        title="测试 Python 课",
        up_name="UP",
        cover_url="",
        structure="pages",
        pages=[],
    )


@pytest.fixture(autouse=True)
def _clean_runtime_state():
    def reset() -> None:
        with web_app._lock:
            web_app._state.running = False
            web_app._state.maintenance = None
            web_app._state.run_cfg = None
            web_app._state.run_id = None
            web_app._state.run_log_path = None
            web_app._state.course_id = ""
            web_app._cancel.clear()

    reset()
    yield
    reset()


# ------------------------------------------------------------------ Host / 文档


def test_host_whitelist_blocks_rebinding_and_openapi_is_disabled(tmp_path, monkeypatch):
    cfg = Config(app={"data_dir": tmp_path / "data"}, base_dir=tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    assert web_app.app.openapi_url is None
    assert web_app.app.docs_url is None
    assert web_app.app.redoc_url is None
    with TestClient(web_app.app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/health", headers={"host": "evil.example"}).status_code == 403
        # 没有 OpenAPI 路由；SPA 兜底返回 HTML，而不是可枚举的接口描述。
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        assert schema.headers["content-type"].startswith("text/html")


def test_host_whitelist_allows_configured_host_and_lan_ip(tmp_path):
    local = Config(app={"data_dir": tmp_path / "local"})
    assert web_app._host_allowed("127.0.0.1:8765", lambda: local)
    assert web_app._host_allowed("localhost:8765", lambda: local)
    assert web_app._host_allowed("[::1]:8765", lambda: local)
    assert web_app._host_allowed("testserver", lambda: local)
    assert not web_app._host_allowed("192.168.1.20:8765", lambda: local)

    lan = Config(app={"data_dir": tmp_path / "lan", "host": "192.0.2.10", "allow_lan": True})
    assert web_app._host_allowed("192.0.2.10:8765", lambda: lan)
    assert web_app._host_allowed("192.168.1.20:8765", lambda: lan)
    assert not web_app._host_allowed("rebind.example", lambda: lan)


def test_allow_lan_same_origin_write_is_allowed_but_cross_site_is_not(tmp_path, monkeypatch):
    cfg = Config(
        app={"data_dir": tmp_path / "lan", "host": "192.0.2.10", "allow_lan": True},
        base_dir=tmp_path,
    )
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    with TestClient(web_app.app) as client:
        same = client.post(
            "/api/settings/cookie/verify",
            headers={
                "host": "192.0.2.10:8765",
                "origin": "http://192.0.2.10:8765",
            },
        )
        assert same.status_code == 200, same.text

        cross = client.post(
            "/api/settings/cookie/verify",
            headers={"host": "192.0.2.10:8765", "origin": "http://evil.example"},
        )
        assert cross.status_code == 403


def test_parse_cookie_input_keeps_httponly_and_filters_foreign_domains():
    text = (
        "\n".join(
            [
                "# Netscape HTTP Cookie File",
                "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\tabc",
                ".bilibili.com\tTRUE\t/\tTRUE\t1893456000\tbili_jct\tjjj",
                ".b23.tv\tTRUE\t/\tTRUE\t1893456000\tbuvid3\tuuu",
                ".evilbilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\tevil",
                "bilibili.com.evil.example\tTRUE\t/\tTRUE\t1893456000\tOTHER\tbad",
                ".example.com\tTRUE\t/\tTRUE\t1893456000\tTRACK\ttracker",
            ]
        )
        + "\n"
    )
    cookies = web_app.parse_cookie_input(text)
    assert cookies == {"SESSDATA": "abc", "bili_jct": "jjj", "buvid3": "uuu"}


# ------------------------------------------------------------------ peek / 状态


def test_peek_uses_configured_cookie_file(tmp_path, monkeypatch):
    import transnote.source.bili_api as bili_api
    import transnote.source.resolve as resolve

    cookie = tmp_path / "cookies.txt"
    cfg = Config(
        app={"data_dir": tmp_path / "data"},
        base_dir=tmp_path,
        source={"cookie": {"file": cookie}},
    )
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    seen: dict = {}

    class FakeClient:
        has_cookie = True

        def __init__(self, **kwargs):
            seen.update(kwargs)

        def history_for_bvid(self, _bvid):
            return None

    def fake_build(_client, _url, _target):
        return SimpleNamespace(
            title="测试课",
            up_name="UP",
            structure="pages",
            bvid="BV1xx411c7mD",
            pages=[SimpleNamespace(page=1, cid=111, title="第一讲")],
        )

    monkeypatch.setattr(bili_api, "BiliClient", FakeClient)
    monkeypatch.setattr(resolve, "build_course", fake_build)

    with _client(monkeypatch, cfg) as client:
        r = client.get(
            "/api/peek",
            params={"url": "https://www.bilibili.com/video/BV1xx411c7mD?p=1"},
        )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert seen["cookie_file"] == cookie


def test_cancel_before_first_episode_marks_run_cancelled(tmp_path, monkeypatch):
    cfg = Config(app={"data_dir": tmp_path / "data"}, base_dir=tmp_path)
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    started = threading.Event()
    release = threading.Event()

    def job():
        started.set()
        release.wait(5)
        return RunReport(course=_course(), results=[])

    with _client(monkeypatch, cfg) as client:
        run_id = web_app._start("grab", job, cfg, run_meta={"kind": "grab", "source_url": "u"})
        assert run_id
        assert started.wait(2)
        stopped = client.post("/api/cancel")
        assert stopped.status_code == 200
        assert stopped.json()["ok"] is True
        release.set()
        _wait_idle()

    db = Database(cfg.data_dir / "transnote.db")
    try:
        row = db.get_run(run_id)
        assert row is not None
        assert row["status"] == "cancelled"
        assert row["done"] == 0
        assert row["finished_at"]
    finally:
        db.close()


def test_start_resets_stale_course_id(tmp_path):
    cfg = Config(app={"data_dir": tmp_path / "data"}, base_dir=tmp_path)
    release = threading.Event()
    with web_app._lock:
        web_app._state.course_id = "BVstale"

    def job():
        release.wait(5)

    run_id = web_app._start("grab", job, cfg, run_meta={"kind": "grab", "source_url": "u"})
    try:
        with web_app._lock:
            assert web_app._state.course_id == ""
    finally:
        release.set()
        _wait_idle()

    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_run(run_id) is not None
    finally:
        db.close()


def test_start_and_maintenance_are_mutually_exclusive(tmp_path):
    from fastapi import HTTPException

    cfg = Config(app={"data_dir": tmp_path / "data"}, base_dir=tmp_path)
    with web_app._maintenance_guard("测试维护"):
        with pytest.raises(RuntimeError, match="维护"):
            web_app._start("grab", lambda: None, cfg)

    with web_app._lock:
        web_app._state.running = True
    try:
        with pytest.raises(HTTPException) as exc:
            with web_app._maintenance_guard("测试维护"):
                pass
        assert exc.value.status_code == 409
    finally:
        with web_app._lock:
            web_app._state.running = False

    # finally 必须释放令牌，否则后续任务永远启动不了。
    with web_app._maintenance_guard("第二次"):
        pass
    with web_app._lock:
        assert web_app._state.maintenance is None


# ------------------------------------------------------------------ 回收站


def test_restore_keeps_trash_row_and_files_when_original_exists(tmp_path, monkeypatch):
    cfg, ep_dir, _note_dir = _setup(tmp_path)
    with _client(monkeypatch, cfg) as client:
        deleted = client.request("DELETE", "/api/courses/BVtest", json={"records": True, "data": True})
        assert deleted.status_code == 200, deleted.text
        trash_id = deleted.json()["trash_id"]
        assert trash_id

        # 用户在原位置放了新文件（模拟"原位置已存在"冲突）。
        ep_dir.mkdir(parents=True)
        (ep_dir / "new.md").write_text("新文件", encoding="utf-8")

        restored = client.post(f"/api/trash/{trash_id}/restore")
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert body["pending"] is True
        assert body["skipped"]

        trash = client.get("/api/trash").json()
        assert any(x["id"] == trash_id for x in trash["items"])

        # 用户处理掉冲突文件后可以再次恢复；这次应真正完成并清掉条目。
        import shutil

        shutil.rmtree(cfg.data_dir / "courses" / "BVtest")
        again = client.post(f"/api/trash/{trash_id}/restore")
        assert again.status_code == 200, again.text
        assert again.json().get("pending", False) is False
        assert (ep_dir / "note.md").is_file()
        assert client.get("/api/trash").json()["total"] == 0

    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_course("BVtest") is not None
        assert db.get_episode("BVtest", 1) is not None
    finally:
        db.close()


def test_restore_file_error_rolls_back_database(tmp_path, monkeypatch):
    cfg, _ep_dir, _note_dir = _setup(tmp_path)
    with _client(monkeypatch, cfg) as client:
        deleted = client.request("DELETE", "/api/courses/BVtest", json={"records": True, "data": True})
        trash_id = deleted.json()["trash_id"]

        def boom(_files):
            raise OSError("file is in use")

        monkeypatch.setattr(web_app, "restore_files", boom)
        restored = client.post(f"/api/trash/{trash_id}/restore")
        assert restored.status_code == 409, restored.text

        trash = client.get("/api/trash").json()
        assert any(x["id"] == trash_id for x in trash["items"])

    db = Database(cfg.data_dir / "transnote.db")
    try:
        assert db.get_course("BVtest") is None
        assert db.get_episode("BVtest", 1) is None
    finally:
        db.close()


def test_cleanup_purges_more_than_the_latest_500_trash_rows(tmp_path, monkeypatch):
    cfg, _ep_dir, _note_dir = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    try:
        for i in range(505):
            db.add_trash(
                kind="episode",
                title=f"旧条目 {i}",
                trash_dir=str(cfg.data_dir / "trash" / f"missing-{i}"),
            )
        db.conn.execute("UPDATE trash SET created_at = '2000-01-01T00:00:00'")
        db.conn.commit()
    finally:
        db.close()

    with _client(monkeypatch, cfg) as client:
        result = client.post("/api/data/cleanup", json={"trash_days": 0})
        assert result.status_code == 200, result.text
        assert result.json()["trash_purged"] == 505
        assert client.get("/api/trash", params={"limit": 500}).json()["total"] == 0


def test_delete_trash_is_blocked_while_task_runs(tmp_path, monkeypatch):
    cfg, _ep_dir, _note_dir = _setup(tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    try:
        trash_id = db.add_trash(kind="orphans", title="x", trash_dir=str(cfg.data_dir / "trash" / "x"))
    finally:
        db.close()
    with _client(monkeypatch, cfg) as client:
        with web_app._lock:
            web_app._state.running = True
        try:
            r = client.delete(f"/api/trash/{trash_id}")
            assert r.status_code == 409
        finally:
            with web_app._lock:
                web_app._state.running = False


# ------------------------------------------------------------------ 笔记 / 搜索 / 导出


def test_note_with_invalid_utf8_returns_replacement_not_500(tmp_path, monkeypatch):
    cfg, ep_dir, _note_dir = _setup(tmp_path)
    (ep_dir / "note.md").write_bytes(b"# \xff\xfe bad\n")
    with _client(monkeypatch, cfg) as client:
        r = client.get("/api/note", params={"course_id": "BVtest", "idx": 1})
    assert r.status_code == 200
    assert "\ufffd" in r.text


def test_search_snippet_maps_casefold_indices_back_to_original(tmp_path, monkeypatch):
    cfg, ep_dir, _note_dir = _setup(tmp_path)
    # ß casefold 成 ss，会让 casefold 下标比原文多 50；旧代码从这里切原串会切空。
    (ep_dir / "note.md").write_text("ß" * 50 + " TARGET\n", encoding="utf-8")
    with _client(monkeypatch, cfg) as client:
        items = client.get("/api/search", params={"q": "TARGET"}).json()["items"]
        hit = next(x for x in items if x["type"] == "episode" and x["idx"] == 1)
        assert "TARGET" in hit["snippet"]


def test_search_cache_invalidates_when_note_changes(tmp_path, monkeypatch):
    cfg, ep_dir, _note_dir = _setup(tmp_path)
    note = ep_dir / "note.md"
    note.write_text("旧内容 OLDTERM\n", encoding="utf-8")
    with _client(monkeypatch, cfg) as client:
        assert client.get("/api/search", params={"q": "OLDTERM"}).json()["items"]
        note.write_text("新内容 NEWTERM 变更后更长\n", encoding="utf-8")
        hits = client.get("/api/search", params={"q": "NEWTERM"}).json()["items"]
        assert any(x["type"] == "episode" and x["idx"] == 1 for x in hits)


def test_docx_export_failure_does_not_replace_existing_file(tmp_path, monkeypatch):
    import transnote.export.docx as docx_mod

    cfg = Config(
        app={"data_dir": tmp_path},
        base_dir=tmp_path,
        render={"export_dir": tmp_path / "notes"},
    )
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        web_app,
        "course_status",
        lambda _cfg: [{"course_id": "BVx", "title": "测试课", "source_url": "u"}],
    )
    folder = course_folder_name("测试课", "BVx")
    note = tmp_path / "notes" / folder / "001-第一讲.md"
    note.parent.mkdir(parents=True)
    note.write_text("# 第一讲\n", encoding="utf-8")

    out = tmp_path / "exports" / f"{folder}.docx"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"old")

    def boom(_items, target, **_kwargs):
        Path(target).write_bytes(b"partial")
        raise RuntimeError("缺少 python-docx")

    monkeypatch.setattr(docx_mod, "merge_to_docx", boom)
    with TestClient(web_app.app, raise_server_exceptions=False) as client:
        r = client.get("/api/export/docx", params={"course_id": "BVx"})
    assert r.status_code == 400
    assert out.read_bytes() == b"old"
    assert sorted(p.name for p in out.parent.iterdir()) == [out.name]


def test_get_course_has_a_single_definition(tmp_path):
    cfg = Config(app={"data_dir": tmp_path}, base_dir=tmp_path)
    db = Database(cfg.data_dir / "transnote.db")
    try:
        db.upsert_course(_course())
        assert db.get_course("BVtest")["title"] == "测试 Python 课"
    finally:
        db.close()
