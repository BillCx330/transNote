"""本地数据维护：回收站、磁盘占用、孤儿产物清理。

删除不再直接 rmtree：先备份数据库，再把文件移到 data/trash/ 下的时间戳
目录，最后才删数据库行。恢复时优先回插记录并移回文件。
"""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

from ..config import Config
from ..store.db import Database


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S")


def _safe_slug(value: str) -> str:
    text = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (value or ""))
    return text.strip("_")[:40] or "item"


def trash_root(cfg: Config) -> Path:
    return cfg.data_dir / "trash"


def new_trash_dir(cfg: Config, kind: str, course_id: str = "", episode_idx: int | None = None) -> Path:
    name = f"{_stamp()}-{kind}-{_safe_slug(course_id)}"
    if episode_idx is not None:
        name += f"-p{int(episode_idx):03d}"
    root = trash_root(cfg) / name
    # 同一秒内多次删除时加后缀，绝不覆盖已有回收站目录。
    candidate = root
    n = 1
    while candidate.exists():
        n += 1
        candidate = root.with_name(f"{root.name}-{n}")
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def move_to_trash(src: Path, trash_dir: Path, rel: str) -> dict | None:
    """把文件/目录移到回收站，返回 {original, trashed}；不存在时返回 None。"""
    src = Path(src)
    if not src.exists():
        return None
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ValueError("回收站相对路径不合法")
    dest = trash_dir / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    return {"original": str(src), "trashed": str(dest)}


def restore_files(files: list[dict]) -> list[str]:
    """把回收站文件移回原路径；已存在的原文件不覆盖。返回需要保留的跳过项。

    回收站副本不存在但原位置已有文件，说明上次恢复已经把它移回去了，不算
    冲突（否则条目会永远无法 purge）；只有「原位置和回收站副本同时存在」才是
    真正的冲突，必须保留回收站副本交给用户处理。
    """
    skipped: list[str] = []
    for item in files or []:
        original = Path(str(item.get("original") or ""))
        trashed = Path(str(item.get("trashed") or ""))
        if not (trashed.is_file() or trashed.is_dir()):
            if not original.exists():
                skipped.append(str(original))
            continue
        if original.exists():
            skipped.append(str(original))
            continue
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(trashed), str(original))
    return skipped


def path_size(path: Path) -> int:
    path = Path(path)
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    if not path.is_dir():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def data_usage(cfg: Config) -> dict:
    db_path = cfg.data_dir / "transnote.db"
    parts = {
        "courses": path_size(cfg.data_dir / "courses"),
        "uploads": path_size(cfg.data_dir / "uploads"),
        "exports": path_size(cfg.data_dir / "exports"),
        "trash": path_size(trash_root(cfg)),
        "runs": path_size(cfg.data_dir / "runs"),
        "database": path_size(db_path)
        + path_size(Path(str(db_path) + "-wal"))
        + path_size(Path(str(db_path) + "-shm")),
        "notes": path_size(cfg.render.export_dir) if cfg.render.export_dir else 0,
    }
    db = Database(db_path)
    try:
        trash_count = len(db.list_trash(limit=500, include_restored=False))
    finally:
        db.close()
    return {
        "data_dir": str(cfg.data_dir),
        "export_dir": str(cfg.render.export_dir) if cfg.render.export_dir else None,
        "parts": parts,
        "total": sum(parts.values()),
        "trash_count": trash_count,
    }


def scan_orphans(cfg: Config, db: Database) -> list[dict]:
    """课程/分集目录、notes 目录和 docx 没有对应数据库记录，就算孤儿产物。"""
    from ..render.markdown import course_folder_name

    courses = {c["id"]: c for c in db.list_courses()}
    known_folders = {course_folder_name(c["title"], c["id"]) for c in courses.values()}
    known_exports = {f"{folder}.docx" for folder in known_folders}
    for course in courses.values():
        folder = course_folder_name(course["title"], course["id"])
        for ep in db.list_episodes(course["id"]):
            known_exports.add(f"{folder}-p{int(ep['idx']):03d}.docx")
    out: list[dict] = []
    root = cfg.data_dir / "courses"
    if root.is_dir():
        for course_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            course_id = course_dir.name
            if course_id not in courses:
                out.append(
                    {
                        "kind": "course",
                        "course_id": course_id,
                        "path": str(course_dir),
                        "bytes": path_size(course_dir),
                    }
                )
                continue
            ep_root = course_dir / "episodes"
            if not ep_root.is_dir():
                continue
            known = {int(e["idx"]) for e in db.list_episodes(course_id)}
            for ep_dir in sorted(p for p in ep_root.iterdir() if p.is_dir()):
                name = ep_dir.name
                if not name.startswith("p") or not name[1:].isdigit():
                    continue
                idx = int(name[1:])
                if idx not in known:
                    out.append(
                        {
                            "kind": "episode",
                            "course_id": course_id,
                            "episode_idx": idx,
                            "path": str(ep_dir),
                            "bytes": path_size(ep_dir),
                        }
                    )
    if cfg.render.export_dir and Path(cfg.render.export_dir).is_dir():
        notes_root = Path(cfg.render.export_dir)
        for note_dir in sorted(p for p in notes_root.iterdir() if p.is_dir()):
            # 导出目录可能同时是用户的 Obsidian Vault：隐藏目录（.obsidian/.git）
            # 和没有 transNote 编号笔记的目录都不是我们的，不能当孤儿删。
            if note_dir.name.startswith("."):
                continue
            if not any(note_dir.glob("[0-9][0-9][0-9]*-*.md")):
                continue
            if note_dir.name not in known_folders:
                out.append(
                    {"kind": "notes", "course_id": "", "path": str(note_dir), "bytes": path_size(note_dir)}
                )
    exports = cfg.data_dir / "exports"
    if exports.is_dir():
        for docx in sorted(p for p in exports.glob("*.docx")):
            if docx.name not in known_exports:
                out.append({"kind": "export", "course_id": "", "path": str(docx), "bytes": path_size(docx)})
    return out


def purge_trash_entry(cfg: Config, db: Database, row) -> None:
    for key in ("trash_dir", "backup_path"):
        raw = row[key] if key in row.keys() else None
        if not raw:
            continue
        path = Path(raw)
        # 只允许删 data/trash 下的内容，避免数据库被手工改坏后误删。
        try:
            if path.resolve().is_relative_to(trash_root(cfg).resolve()):
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
        except OSError:
            pass
    db.delete_trash(int(row["id"]))


def trash_payload(row) -> dict:
    import json

    def loads(raw, default):
        try:
            return json.loads(raw or "")
        except (TypeError, ValueError):
            return default

    return {
        "id": int(row["id"]),
        "kind": row["kind"],
        "course_id": row["course_id"],
        "episode_idx": row["episode_idx"],
        "title": row["title"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "restored_at": row["restored_at"],
        "bytes": path_size(Path(row["trash_dir"])) if row["trash_dir"] else 0,
        "records": len(loads(row["records_json"], {}).get("episodes") or [])
        + (1 if loads(row["records_json"], {}).get("course") else 0),
        "files": len(loads(row["files_json"], [])),
    }
