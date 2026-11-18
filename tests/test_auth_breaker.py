"""AUTH 熔断端到端：401/登录失效后，队列必须停止提交后续分集。"""

from __future__ import annotations

from types import SimpleNamespace

from transnote.config import Config
from transnote.domain.models import Course, Page
from transnote.errors import ErrorCode, FatalError
from transnote.pipeline import runner as runner_mod
from transnote.pipeline.runner import EpisodeResult, run_course


class FakeDB:
    def __init__(self, _path):
        pass

    def close(self):
        pass

    def upsert_course(self, _course):
        pass

    def upsert_episode(self, _ep):
        pass

    def reset_stale_jobs(self):
        return 0


def _course(n: int = 3) -> Course:
    return Course(
        id="BVauth",
        source_url="u",
        bvid="BVauth",
        title="测试课",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[
            Page(cid=i, page=i, title=f"第{i}讲", duration_ms=60_000, bvid="BVauth", url_page=i)
            for i in range(1, n + 1)
        ],
    )


def test_auth_error_stops_the_queue(monkeypatch, tmp_path):
    course = _course(3)
    calls: list[int] = []

    monkeypatch.setattr(runner_mod, "Database", FakeDB)
    monkeypatch.setattr(runner_mod, "ArtifactStore", lambda _p: SimpleNamespace())
    monkeypatch.setattr(runner_mod, "BiliClient", lambda **_kw: SimpleNamespace(has_cookie=False))
    monkeypatch.setattr(runner_mod, "parse_target", lambda _u: SimpleNamespace(page=None, cid=None))
    monkeypatch.setattr(runner_mod, "build_course", lambda _c, _u, _t: course)
    monkeypatch.setattr(runner_mod, "resolve_cid_from_web", lambda _u: (None, None))

    def fake_run_episode(ctx, **_kw):
        calls.append(ctx.episode.idx)
        if ctx.episode.idx == 1:
            raise FatalError(ErrorCode.AUTH_REQUIRED, "cookie expired")
        return EpisodeResult(ctx.episode.idx, ctx.episode.title, "done")

    monkeypatch.setattr(runner_mod, "run_episode", fake_run_episode)
    cfg = Config(app={"data_dir": tmp_path}, base_dir=tmp_path)
    report = run_course(cfg, "https://example.com/BVauth", jobs=1)

    assert calls == [1]                 # 没有继续提交第 2、3 集
    assert len(report.results) == 1
    assert report.results[0].error_code == ErrorCode.AUTH_REQUIRED
