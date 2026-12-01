"""课程类型预设要真的进入 run_course 的 Ctx，而不是只停留在 UI 上。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from transnote.config import Config
from transnote.domain.models import Course, Page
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


@pytest.fixture()
def fake_course(monkeypatch):
    course = Course(
        id="BVpython",
        source_url="u",
        bvid="BVpython",
        title="Python 编程课",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[Page(cid=1, page=1, title="Python 基础", duration_ms=60_000, bvid="BVpython", url_page=1)],
    )
    seen: list[Config] = []

    monkeypatch.setattr(runner_mod, "Database", FakeDB)
    monkeypatch.setattr(runner_mod, "ArtifactStore", lambda _p: SimpleNamespace())
    monkeypatch.setattr(runner_mod, "BiliClient", lambda **_kw: SimpleNamespace(has_cookie=False))
    monkeypatch.setattr(runner_mod, "parse_target", lambda _u: SimpleNamespace(page=None, cid=None))
    monkeypatch.setattr(runner_mod, "build_course", lambda _c, _u, _t: course)
    monkeypatch.setattr(runner_mod, "resolve_cid_from_web", lambda _u: (None, None))

    def fake_run_episode(ctx, **_kw):
        seen.append(ctx.cfg)
        return EpisodeResult(ctx.episode.idx, ctx.episode.title, "done")

    monkeypatch.setattr(runner_mod, "run_episode", fake_run_episode)
    return seen


def test_run_course_applies_profile_to_ctx(fake_course, tmp_path):
    cfg = Config(
        app={"data_dir": tmp_path},
        base_dir=tmp_path,
        quality={"profile": "balanced"},
        asr={"initial_prompt": None},
        llm={"reasoning_effort": None},
    )
    report = run_course(cfg, "https://example.com/BVpython", course_profile="auto")

    assert report.done == 1
    used = fake_course[0]
    assert used.quality_spec.asr_model == "medium"
    assert "Python" in (used.asr.initial_prompt or "")
    assert used.llm.reasoning_effort == "high"


def test_refresh_glossary_from_acquire_changes_transcribe_key(tmp_path):
    from types import SimpleNamespace

    from transnote.pipeline.runner import refresh_glossary_from_acquire, stage_key

    cfg = Config(
        app={"data_dir": tmp_path},
        base_dir=tmp_path,
        asr={"glossary_mode": "title+subtitle", "initial_prompt": "Python"},
    )
    course = Course(
        id="BVx",
        source_url="u",
        bvid="BVx",
        title="Python 课",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[],
    )
    episode = SimpleNamespace(idx=1, bvid="BVx", cid=1, title="元组")
    store = SimpleNamespace(
        read_json=lambda *_a, **_k: {
            "subtitle": {
                "cues": [
                    {"text": "这里用 tuple 保存数据"},
                    {"text": "tuple 是不可变的"},
                ]
            }
        }
    )
    ctx = SimpleNamespace(cfg=cfg, course=course, episode=episode, store=store, log=lambda _m: None)
    before = stage_key(ctx, "transcribe", "prev")
    refresh_glossary_from_acquire(ctx)
    after = stage_key(ctx, "transcribe", "prev")
    assert "tuple" in (ctx.cfg.asr.initial_prompt or "")
    assert before != after


def test_run_course_can_disable_profile(fake_course, tmp_path):
    cfg = Config(
        app={"data_dir": tmp_path},
        base_dir=tmp_path,
        quality={"profile": "balanced"},
        asr={"initial_prompt": None},
    )
    run_course(cfg, "https://example.com/BVpython", course_profile="none")

    used = fake_course[0]
    assert used.quality_spec.asr_model == "small"
    assert used.asr.initial_prompt is None
