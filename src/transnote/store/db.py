"""SQLite 状态库。

为什么不用 ORM：只有 4 张表、单进程、SQL 全部手写更清楚，也少一层依赖。
为什么 job 和 artifact 分开：job 记录"打算做什么"，artifact 记录"实际做出了什么"。
两者会不一致（删了文件但记录还在），恢复时必须**以事实为准**。
"""

from __future__ import annotations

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
_REQUIRED_TABLES = ("courses", "episodes", "jobs", "artifacts", "metrics", "meta")


class _LockedConnection:
    """把 sqlite 连接包一层锁，让多线程 worker 安全共享同一个连接。"""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock

    def execute(self, sql: str, params=()):
        with self._lock:
            return self._conn.execute(sql, params)

    def executemany(self, sql: str, params):
        with self._lock:
            return self._conn.executemany(sql, params)

    def executescript(self, sql: str):
        with self._lock:
            return self._conn.executescript(sql)

    def commit(self):
        with self._lock:
            return self._conn.commit()

    def close(self):
        with self._lock:
            return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        raw = sqlite3.connect(path, check_same_thread=False, timeout=30)
        raw.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            raw.execute(pragma)
        self._lock = threading.RLock()
        self.conn = _LockedConnection(raw, self._lock)
        if not self._schema_present():
            self.conn.executescript(_load_schema())
            self.conn.commit()

    def _schema_present(self) -> bool:
        """建表脚本只跑一次。

        旧实现每次构造都 executescript 整份 schema：5.8 ms，而且 DDL 要拿
        写锁——/api/status 每 4 秒开一次库，等于每 4 秒跟流水线抢一次锁。
        用 sqlite_master 判断（亚毫秒）既省掉重复 DDL，也能正确处理
        "库文件被删掉后重建"这种情况。
        """
        row = self.conn.execute(
            "SELECT count(*) AS n FROM sqlite_master WHERE type='table' AND name IN (%s)"
            % ",".join("?" * len(_REQUIRED_TABLES)),
            _REQUIRED_TABLES,
        ).fetchone()
        return int(row["n"]) == len(_REQUIRED_TABLES)

    # ---------- course / episode ----------

    def upsert_course(self, course: Course) -> None:
        ts = now_iso()
        self.conn.execute(
            """
            INSERT INTO courses (id, source_url, bvid, title, up_name, cover_url, structure, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title, up_name=excluded.up_name, cover_url=excluded.cover_url,
                structure=excluded.structure, updated_at=excluded.updated_at
            """,
            (
                course.id, course.source_url, course.bvid, course.title,
                course.up_name, course.cover_url, course.structure, ts, ts,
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
                ep.id, ep.course_id, ep.idx, ep.bvid, ep.cid,
                ep.title, ep.duration_ms, ep.page_url, now_iso(),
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

    def get_course(self, course_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM courses WHERE id = ?", (course_id,)).fetchone()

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
                "INSERT OR IGNORE INTO jobs (episode_id, stage, status, updated_at) VALUES (?, ?, 'pending', ?)",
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

    def finish_job(self, ep_id: str, stage: str, status: str, code: str | None = None, msg: str | None = None) -> None:
        self.conn.execute(
            """
            UPDATE jobs SET status=?, error_code=?, error_msg=?, lease_until=NULL, updated_at=?
            WHERE episode_id=? AND stage=?
            """,
            (status, code, msg, now_iso(), ep_id, stage),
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
        self.conn.execute(
            "UPDATE episodes SET status='pending' WHERE status='running'"
        )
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
            "UPDATE jobs SET status='pending', attempts=0, error_code=NULL, error_msg=NULL WHERE episode_id = ?",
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

    def close(self) -> None:
        self.conn.close()
