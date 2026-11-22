"""课程目录名必须唯一，旧目录迁移必须幂等且不丢文件。"""

from __future__ import annotations

from pathlib import Path

from transnote.config import Config
from transnote.domain.models import Course
from transnote.render.markdown import (
    course_folder_name,
    legacy_course_folder_name,
    migrate_note_folders,
)
from transnote.store.db import Database


def test_same_title_prefix_gets_distinct_folder_names() -> None:
    title = "这是一个非常非常长的课程标题" * 4
    assert course_folder_name(title, "BV1") != course_folder_name(title, "BV2")
    assert course_folder_name(title, "BV1") == course_folder_name(title, "BV1")


def test_migrate_note_folders_moves_notes_and_docx(tmp_path: Path) -> None:
    cfg = Config(
        app={"data_dir": tmp_path / "data"},
        base_dir=tmp_path,
        render={"export_dir": tmp_path / "notes"},
    )
    course = Course(
        id="BVmigrate",
        source_url="https://example.com/BVmigrate",
        bvid="BVmigrate",
        title="一个很长很长的课程标题" * 4,
        up_name="UP",
        cover_url="",
        structure="pages",
        pages=[],
    )
    db = Database(cfg.data_dir / "transnote.db")
    db.upsert_course(course)
    db.close()

    old = legacy_course_folder_name(course.title, course.id)
    new = course_folder_name(course.title, course.id)
    old_dir = cfg.render.export_dir / old
    old_dir.mkdir(parents=True)
    (old_dir / "001-第一讲.md").write_text("# 第一讲\n", encoding="utf-8")
    exports = cfg.data_dir / "exports"
    exports.mkdir(parents=True)
    (exports / f"{old}.docx").write_bytes(b"docx")

    moved = migrate_note_folders(cfg)
    assert moved
    assert (cfg.render.export_dir / new / "001-第一讲.md").is_file()
    assert not old_dir.exists()
    assert (exports / f"{new}.docx").is_file()
    assert not (exports / f"{old}.docx").exists()

    # 幂等：第二次不应再搬或报错
    assert migrate_note_folders(cfg) == []
