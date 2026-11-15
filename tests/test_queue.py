"""M2 队列稳定性测试：并发写、错误分类、超时。"""

from __future__ import annotations

import inspect
import threading
from pathlib import Path

from transnote.errors import AUTH_ERRORS, ErrorCode, FatalError
from transnote.pipeline.runner import run_course
from transnote.store.db import Database


def test_db_concurrent_writes(tmp_path: Path):
    """并发 worker 共享同一个连接时，不能出现 database is locked。"""
    db = Database(tmp_path / "t.db")
    errors: list[Exception] = []

    def worker(i: int) -> None:
        try:
            for j in range(20):
                db.set_metric(f"k{i}-{j}", i * 100 + j)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    rows = db.conn.execute("SELECT count(*) AS n FROM metrics").fetchone()
    assert rows["n"] == 120
    db.close()


def test_auth_errors_are_fatal_and_classified():
    assert ErrorCode.AUTH_REQUIRED in AUTH_ERRORS
    assert ErrorCode.COOKIE_MISSING in AUTH_ERRORS
    e = FatalError(ErrorCode.AUTH_REQUIRED)
    assert not e.retryable
    assert "cookies" in e.hint.lower()


def test_timeout_is_not_retryable():
    e = FatalError(ErrorCode.TIMEOUT)
    assert not e.retryable


def test_rate_limiter_allows_zero_interval():
    """min_interval_ms=0 是"不限速"的合法配置，不能除零。"""
    from transnote.util.ratelimit import RateLimiter

    limiter = RateLimiter(0, bucket_size=3)
    assert limiter.acquire() == 0.0
    assert limiter.acquire() == 0.0


def test_run_course_exposes_concurrency_controls():
    sig = inspect.signature(run_course)
    assert "jobs" in sig.parameters
    assert "timeout_s" in sig.parameters
    assert sig.parameters["jobs"].default == 1


def test_fatal_error_is_not_made_retryable_by_its_code():
    """FatalError(NETWORK) 以前会被错误码"升级"成可重试，子类语义形同虚设。"""
    from transnote.errors import TransNoteError

    assert not FatalError(ErrorCode.NETWORK).retryable
    assert FatalError(ErrorCode.NETWORK, retryable=True).retryable
    assert TransNoteError(ErrorCode.NETWORK).retryable       # 裸异常按码判定
    assert not TransNoteError(ErrorCode.PAID_CONTENT).retryable


def test_database_recreates_schema_when_file_is_gone(tmp_path):
    """建表只跑一次的前提是"库在不在"判断要可靠，否则删库后会报表不存在。"""
    p = tmp_path / "t.db"
    db = Database(p)
    db.set_metric("k", 1.0)
    db.close()

    p.unlink()
    again = Database(p)
    assert again.get_metric("k") is None
    assert again.list_courses() == []
    again.close()
