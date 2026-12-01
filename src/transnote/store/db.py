"""SQLite 状态库。

为什么不用 ORM：只有 4 张表、单进程、SQL 全部手写更清楚，也少一层依赖。
为什么 job 和 artifact 分开：job 记录"打算做什么"，artifact 记录"实际做出了什么"。
两者会不一致（删了文件但记录还在），恢复时必须**以事实为准**。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path

from ..domain.models import Course, Episode


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _load_schema() -> str:
    return resources.files("transnote.store").joinpath("schema.sql").read_text(encoding="utf-8")


# 每个连接都要设的 PRAGMA（不随建表走，新建连接不会自动继承）。
_PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA foreign_keys = ON",
    "PRAGMA synchronous = NORMAL",
)
_REQUIRED_TABLES = ("courses", "episodes", "jobs", "artifacts", "metrics", "meta", "runs", "trash")


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # 每个线程独立连接：SQLite 的写事务跨 execute/commit 两条语句，
        # 只给单条语句加锁仍可能被别的线程插进事务中间。WAL + 线程本地连接
        # 让每个 worker 的事务边界完整，也避免锁外迭代 Cursor。
        self._local = threading.local()
        self._connections: set[sqlite3.Connection] = set()
        self._lock = threading.RLock()
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        _ = self.conn  # 构造线程先建连接并确保 schema

    def _connect(self) -> sqlite3.Connection:
        raw = sqlite3.connect(self.path, timeout=30)
        raw.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            raw.execute(pragma)
        return raw

    @property
    def conn(self) -> sqlite3.Connection:
        raw = getattr(self._local, "conn", None)
        if raw is None:
            raw = self._connect()
            self._local.conn = raw
            with self._lock:
                self._connections.add(raw)
            self._ensure_schema(raw)
        return raw

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            row = conn.execute(
                "SELECT count(*) AS n FROM sqlite_master "
                f"WHERE type='table' AND name IN ({','.join('?' * len(_REQUIRED_TABLES))})",
                _REQUIRED_TABLES,
            ).fetchone()
            if int(row["n"]) != len(_REQUIRED_TABLES):
                conn.executescript(_load_schema())
                conn.commit()
            self._schema_ready = True

    # ---------- course / episode ----------

    def upsert_course(self, course: Course) -> None:
        ts = now_iso()
        self.conn.execute(
            """
            INSERT INTO courses (
                id, source_url, bvid, title, up_name, cover_url,
                structure, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title, up_name=excluded.up_name, cover_url=excluded.cover_url,
                structure=excluded.structure, updated_at=excluded.updated_at
            """,
            (
                course.id,
                course.source_url,
                course.bvid,
                course.title,
                course.up_name,
                course.cover_url,
                course.structure,
                ts,
                ts,
            ),
        )
        self.conn.commit()

    def upsert_episode(self, ep: Episode) -> None:
        self.conn.execute(
            """
            INSERT INTO episodes (id, course_id, idx, bvid, cid, title, duration_ms, page_url, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title, duration_ms=excluded.duration_ms, cid=excluded.cid
            """,
            (
                ep.id,
                ep.course_id,
                ep.idx,
                ep.bvid,
                ep.cid,
                ep.title,
                ep.duration_ms,
                ep.page_url,
                now_iso(),
            ),
        )
        self.conn.commit()

    def get_course(self, course_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM courses WHERE id = ?", (course_id,)).fetchone()

    def list_courses(self) -> list[sqlite3.Row]:
        # 最近跑过的排前面：刚重跑过的合集不该沉在列表底部
        return list(self.conn.execute("SELECT * FROM courses ORDER BY updated_at DESC"))

    def find_course_by_url(self, url: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM courses WHERE source_url = ?", (url,)).fetchone()

    def list_episodes(self, course_id: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM episodes WHERE course_id = ? ORDER BY idx", (course_id,))
        )

    def get_episode(self, course_id: str, idx: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM episodes WHERE course_id = ? AND idx = ?", (course_id, idx)
        ).fetchone()

    def delete_episode(self, episode_id: str) -> None:
        """删单集；jobs/artifacts 由外键级联删除。"""
        self.conn.execute("DELETE FROM episodes WHERE id = ?", (episode_id,))
        self.conn.commit()

    def delete_course(self, course_id: str) -> None:
        """删合集；episodes/jobs/artifacts 由外键级联删除。"""
        self.conn.execute("DELETE FROM courses WHERE id = ?", (course_id,))
        self.conn.commit()

    def set_duration(self, ep_id: str, duration_ms: int) -> None:
        """元数据时长与实际流时长不一致时，以实际为准。"""
        self.conn.execute("UPDATE episodes SET duration_ms = ? WHERE id = ?", (int(duration_ms), ep_id))
        self.conn.commit()

    def set_episode_status(self, ep_id: str, status: str, **fields) -> None:
        allowed = {"subtitle_source", "coverage"}
        sets = ["status = ?"]
        params: list = [status]
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"不允许更新字段：{k}")
            sets.append(f"{k} = ?")
            params.append(v)
        params.append(ep_id)
        self.conn.execute(f"UPDATE episodes SET {', '.join(sets)} WHERE id = ?", params)
        self.conn.commit()

    # ---------- jobs ----------

    def ensure_jobs(self, ep_id: str, stages: list[str]) -> None:
        ts = now_iso()
        for stage in stages:
            self.conn.execute(
                "INSERT OR IGNORE INTO jobs "
                "(episode_id, stage, status, updated_at) "
                "VALUES (?, ?, 'pending', ?)",
                (ep_id, stage, ts),
            )
        self.conn.commit()

    def get_job(self, ep_id: str, stage: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM jobs WHERE episode_id = ? AND stage = ?", (ep_id, stage)
        ).fetchone()

    def start_job(self, ep_id: str, stage: str, lease_s: int = 600) -> None:
        lease = (datetime.now(UTC) + timedelta(seconds=lease_s)).strftime("%Y-%m-%dT%H:%M:%S")
        self.conn.execute(
            """
            UPDATE jobs SET status='running', attempts=attempts+1, lease_until=?, updated_at=?
            WHERE episode_id=? AND stage=?
            """,
            (lease, now_iso(), ep_id, stage),
        )
        self.conn.commit()

    def finish_job(
        self, ep_id: str, stage: str, status: str, code: str | None = None, msg: str | None = None
    ) -> None:
        self.conn.execute(
            """
            UPDATE jobs SET status=?, error_code=?, error_msg=?, lease_until=NULL, updated_at=?
            WHERE episode_id=? AND stage=?
            """,
            (status, code, msg, now_iso(), ep_id, stage),
        )
        self.conn.commit()

    def renew_job(self, ep_id: str, stage: str, lease_s: int = 1800) -> None:
        """长阶段心跳：避免 600s 租约在 3 小时课上提前过期。"""
        lease = (datetime.now(UTC) + timedelta(seconds=lease_s)).strftime("%Y-%m-%dT%H:%M:%S")
        self.conn.execute(
            "UPDATE jobs SET lease_until=?, updated_at=? WHERE episode_id=? AND stage=? AND status='running'",
            (lease, now_iso(), ep_id, stage),
        )
        self.conn.commit()

    def reset_stale_jobs(self) -> int:
        """把租约过期仍在 running 的 job 收回。进程被杀后靠这一步恢复。"""
        cur = self.conn.execute(
            """
            UPDATE jobs SET status='pending', lease_until=NULL, updated_at=?
            WHERE status='running' AND (lease_until IS NULL OR lease_until < ?)
            """,
            (now_iso(), now_iso()),
        )
        self.conn.execute("UPDATE episodes SET status='pending' WHERE status='running'")
        self.conn.commit()
        return cur.rowcount

    # ---------- artifacts ----------

    def get_artifact(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM artifacts WHERE key = ?", (key,)).fetchone()

    def put_artifact(self, key: str, ep_id: str, stage: str, path: str, size: int, sha: str, fp: str) -> None:
        self.conn.execute(
            """
            INSERT INTO artifacts (key, episode_id, stage, path, bytes, sha256, config_fp, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET path=excluded.path, bytes=excluded.bytes, sha256=excluded.sha256
            """,
            (key, ep_id, stage, path, size, sha, fp, now_iso()),
        )
        self.conn.commit()

    def drop_artifact(self, key: str) -> None:
        self.conn.execute("DELETE FROM artifacts WHERE key = ?", (key,))
        self.conn.commit()

    def clear_episode_artifacts(self, ep_id: str) -> None:
        self.conn.execute("DELETE FROM artifacts WHERE episode_id = ?", (ep_id,))
        self.conn.execute(
            "UPDATE jobs SET status='pending', attempts=0, "
            "error_code=NULL, error_msg=NULL WHERE episode_id = ?",
            (ep_id,),
        )
        self.conn.commit()

    def all_artifacts(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM artifacts"))

    # ---------- metrics ----------

    def set_metric(self, key: str, value: float) -> None:
        self.conn.execute(
            """
            INSERT INTO metrics (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, float(value), now_iso()),
        )
        self.conn.commit()

    def get_metric(self, key: str) -> float | None:
        row = self.conn.execute("SELECT value FROM metrics WHERE key = ?", (key,)).fetchone()
        return float(row["value"]) if row else None

    # ---------- runs ----------

    def create_run(
        self,
        *,
        course_id: str = "",
        source_url: str = "",
        title: str = "",
        kind: str = "grab",
        quality: str = "",
        course_profile: str = "",
        config: dict | None = None,
        total: int = 0,
        log_path: str = "",
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO runs
              (course_id, source_url, title, kind, status, quality, course_profile,
               config_json, total, log_path, created_at)
            VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?)
            """,
            (
                course_id,
                source_url,
                title,
                kind,
                quality,
                course_profile,
                json.dumps(config or {}, ensure_ascii=False, default=str),
                int(total or 0),
                log_path,
                now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_run(self, run_id: int, **fields) -> None:
        allowed = {
            "course_id",
            "source_url",
            "title",
            "kind",
            "status",
            "quality",
            "course_profile",
            "config_json",
            "total",
            "done",
            "failed",
            "error",
            "log_path",
            "finished_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许更新 run 字段：{', '.join(sorted(unknown))}")
        if "config_json" in fields and not isinstance(fields["config_json"], str):
            fields["config_json"] = json.dumps(fields["config_json"], ensure_ascii=False, default=str)
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        params = list(fields.values()) + [int(run_id)]
        self.conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", params)
        self.conn.commit()

    def finish_run(
        self,
        run_id: int,
        status: str,
        *,
        done: int | None = None,
        failed: int | None = None,
        total: int | None = None,
        error: str | None = None,
        course_id: str | None = None,
        title: str | None = None,
    ) -> None:
        fields: dict = {"status": status, "finished_at": now_iso()}
        if done is not None:
            fields["done"] = int(done)
        if failed is not None:
            fields["failed"] = int(failed)
        if total is not None:
            fields["total"] = int(total)
        if error is not None:
            fields["error"] = error[:2000]
        if course_id:
            fields["course_id"] = course_id
        if title:
            fields["title"] = title
        self.update_run(run_id, **fields)

    def fail_stale_runs(self, error: str = "服务重启，任务中断") -> int:
        """把上次进程遗留的 running 任务标记为失败，避免历史页永远显示运行中。"""
        cur = self.conn.execute(
            "UPDATE runs SET status='failed', error=?, finished_at=? WHERE status='running'",
            (error, now_iso()),
        )
        self.conn.commit()
        return int(cur.rowcount)

    def list_runs(self, course_id: str | None = None, limit: int = 100) -> list[sqlite3.Row]:
        limit = max(1, min(500, int(limit or 100)))
        if course_id:
            return list(
                self.conn.execute(
                    "SELECT * FROM runs WHERE course_id = ? ORDER BY id DESC LIMIT ?",
                    (course_id, limit),
                )
            )
        return list(self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)))

    def get_run(self, run_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (int(run_id),)).fetchone()

    def latest_run(self, course_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM runs WHERE course_id = ? ORDER BY id DESC LIMIT 1", (course_id,)
        ).fetchone()

    def delete_run(self, run_id: int) -> None:
        self.conn.execute("DELETE FROM runs WHERE id = ?", (int(run_id),))
        self.conn.commit()

    # ---------- trash ----------

    def export_course_records(self, course_id: str) -> dict:
        course = self.get_course(course_id)
        if course is None:
            return {}
        episodes = self.list_episodes(course_id)
        ids = [e["id"] for e in episodes]
        jobs: list[dict] = []
        artifacts: list[dict] = []
        if ids:
            marks = ",".join("?" * len(ids))
            jobs = [
                dict(r) for r in self.conn.execute(f"SELECT * FROM jobs WHERE episode_id IN ({marks})", ids)
            ]
            artifacts = [
                dict(r)
                for r in self.conn.execute(f"SELECT * FROM artifacts WHERE episode_id IN ({marks})", ids)
            ]
        return {
            "course": dict(course),
            "episodes": [dict(e) for e in episodes],
            "jobs": jobs,
            "artifacts": artifacts,
        }

    def export_episode_records(self, course_id: str, idx: int) -> dict:
        ep = self.get_episode(course_id, idx)
        if ep is None:
            return {}
        jobs = [dict(r) for r in self.conn.execute("SELECT * FROM jobs WHERE episode_id = ?", (ep["id"],))]
        artifacts = [
            dict(r) for r in self.conn.execute("SELECT * FROM artifacts WHERE episode_id = ?", (ep["id"],))
        ]
        return {"episode": dict(ep), "jobs": jobs, "artifacts": artifacts}

    def restore_course_records(self, records: dict, *, commit: bool = True) -> None:
        """回插合集记录；`commit=False` 时把提交留给调用方，便于失败回滚。"""
        course = records.get("course")
        if not course:
            return
        self.conn.execute(
            """
            INSERT OR IGNORE INTO courses
              (id, source_url, bvid, title, up_name, cover_url, structure, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                course["id"],
                course["source_url"],
                course.get("bvid"),
                course["title"],
                course.get("up_name"),
                course.get("cover_url"),
                course["structure"],
                course["created_at"],
                course["updated_at"],
            ),
        )
        for ep in records.get("episodes") or []:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO episodes
                  (id, course_id, idx, bvid, cid, title, duration_ms, page_url,
                   status, subtitle_source, coverage, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ep["id"],
                    ep["course_id"],
                    ep["idx"],
                    ep["bvid"],
                    ep["cid"],
                    ep["title"],
                    ep.get("duration_ms"),
                    ep["page_url"],
                    ep.get("status") or "pending",
                    ep.get("subtitle_source"),
                    ep.get("coverage"),
                    ep["created_at"],
                ),
            )
        self._restore_jobs_artifacts(records)
        if commit:
            self.conn.commit()

    def restore_episode_records(self, records: dict, *, commit: bool = True) -> None:
        ep = records.get("episode")
        if not ep:
            return
        # 课程必须存在；不存在时由调用方先恢复合集记录。
        self.conn.execute(
            """
            INSERT OR IGNORE INTO episodes
              (id, course_id, idx, bvid, cid, title, duration_ms, page_url,
               status, subtitle_source, coverage, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ep["id"],
                ep["course_id"],
                ep["idx"],
                ep["bvid"],
                ep["cid"],
                ep["title"],
                ep.get("duration_ms"),
                ep["page_url"],
                ep.get("status") or "pending",
                ep.get("subtitle_source"),
                ep.get("coverage"),
                ep["created_at"],
            ),
        )
        self._restore_jobs_artifacts(records)
        if commit:
            self.conn.commit()

    def _restore_jobs_artifacts(self, records: dict) -> None:
        for job in records.get("jobs") or []:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO jobs
                  (episode_id, stage, status, attempts, lease_until, worker_id,
                   error_code, error_msg, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["episode_id"],
                    job["stage"],
                    job.get("status") or "pending",
                    int(job.get("attempts") or 0),
                    job.get("lease_until"),
                    job.get("worker_id"),
                    job.get("error_code"),
                    job.get("error_msg"),
                    job.get("updated_at") or now_iso(),
                ),
            )
        for art in records.get("artifacts") or []:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO artifacts
                  (key, episode_id, stage, path, bytes, sha256, config_fp, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    art["key"],
                    art["episode_id"],
                    art["stage"],
                    art["path"],
                    art.get("bytes"),
                    art.get("sha256"),
                    art["config_fp"],
                    art.get("created_at") or now_iso(),
                ),
            )

    def add_trash(
        self,
        *,
        kind: str,
        course_id: str = "",
        episode_idx: int | None = None,
        title: str = "",
        trash_dir: str,
        records: dict | None = None,
        files: list[dict] | None = None,
        backup_path: str | None = None,
        keep_days: int = 30,
    ) -> int:
        created = now_iso()
        expires = (datetime.now(UTC) + timedelta(days=max(1, keep_days))).strftime("%Y-%m-%dT%H:%M:%S")
        cur = self.conn.execute(
            """
            INSERT INTO trash
              (kind, course_id, episode_idx, title, trash_dir, records_json,
               files_json, backup_path, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                kind,
                course_id,
                episode_idx,
                title,
                trash_dir,
                json.dumps(records or {}, ensure_ascii=False, default=str),
                json.dumps(files or [], ensure_ascii=False, default=str),
                backup_path,
                created,
                expires,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_trash(self, limit: int = 100, include_restored: bool = False) -> list[sqlite3.Row]:
        limit = max(1, min(500, int(limit or 100)))
        where = "" if include_restored else "WHERE restored_at IS NULL"
        return list(self.conn.execute(f"SELECT * FROM trash {where} ORDER BY id DESC LIMIT ?", (limit,)))

    def list_expired_trash(self, before: str, limit: int = 500) -> list[sqlite3.Row]:
        """按创建时间取过期条目（含已恢复），供清理接口分页循环。

        `list_trash` 只返回最新 N 条，超过 N 的旧条目永远轮不到；这里直接从
        SQL 按条件筛选，删完一页再取下一页。
        """
        limit = max(1, min(500, int(limit or 500)))
        return list(
            self.conn.execute(
                "SELECT * FROM trash WHERE created_at < ? ORDER BY id LIMIT ?",
                (before, limit),
            )
        )

    def get_trash(self, trash_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM trash WHERE id = ?", (int(trash_id),)).fetchone()

    def mark_trash_restored(self, trash_id: int) -> None:
        self.conn.execute("UPDATE trash SET restored_at = ? WHERE id = ?", (now_iso(), int(trash_id)))
        self.conn.commit()

    def delete_trash(self, trash_id: int) -> None:
        self.conn.execute("DELETE FROM trash WHERE id = ?", (int(trash_id),))
        self.conn.commit()

    def purge_expired_trash(self, before: str | None = None) -> list[sqlite3.Row]:
        cutoff = before or now_iso()
        rows = list(
            self.conn.execute(
                "SELECT * FROM trash WHERE restored_at IS NULL AND expires_at IS NOT NULL AND expires_at < ?",
                (cutoff,),
            )
        )
        for row in rows:
            self.conn.execute("DELETE FROM trash WHERE id = ?", (row["id"],))
        self.conn.commit()
        return rows

    def backup_to(self, path: Path) -> None:
        """用 SQLite 原生 backup 生成一致性快照（WAL 场景不能直接复制 .db）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(path)
            try:
                self.conn.backup(target)
            finally:
                target.close()

    def close(self) -> None:
        """关闭所有线程创建的连接；通常只在进程/任务收尾时调用。"""
        self._local.conn = None
        with self._lock:
            conns = list(self._connections)
            self._connections.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
