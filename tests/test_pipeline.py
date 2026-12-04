"""离线全链路测试：不联网、不加载模型，验证阶段编排与断点语义。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from transnote.config import Config
from transnote.domain.models import Course, Episode, Page
from transnote.pipeline.runner import _fp, _run_stage, stage_key, stage_plan
from transnote.pipeline.stages import FILE_OF_STAGE, STAGES, Ctx
from transnote.store.artifacts import ArtifactStore
from transnote.store.db import Database

FIXTURE_SRT = Path(__file__).parent / "fixtures" / "lecture.srt"


@pytest.fixture()
def env(tmp_path: Path):
    cfg = Config(app={"data_dir": tmp_path}, llm={"enabled": False}, base_dir=tmp_path)
    db = Database(tmp_path / "t.db")
    store = ArtifactStore(tmp_path)
    course = Course(
        id="BVtest",
        source_url="https://www.bilibili.com/video/BVtest",
        bvid="BVtest",
        title="测试课程",
        up_name="测试 UP",
        cover_url="",
        structure="pages",
        pages=[Page(cid=111, page=1, title="第一讲", duration_ms=1_139_000, bvid="BVtest", url_page=1)],
    )
    ep = Episode(
        id="BVtest_p001",
        course_id="BVtest",
        idx=1,
        bvid="BVtest",
        cid=111,
        title="第一讲",
        duration_ms=1_139_000,
        page_url="https://www.bilibili.com/video/BVtest?p=1",
    )
    db.upsert_course(course)
    db.upsert_episode(ep)
    ctx = Ctx(
        cfg=cfg,
        db=db,
        store=store,
        client=None,  # type: ignore[arg-type]
        course=course,
        episode=ep,
        spec=cfg.quality_spec,
        subtitle_file=FIXTURE_SRT,
    )
    yield ctx, cfg, db, store
    db.close()


def run_all(ctx, force: bool = False) -> list[bool]:
    return [_run_stage(ctx, stage, key, force=force) for stage, key in stage_plan(ctx)]


def test_from_stage_uses_declared_downstream_not_list_order():
    from transnote.pipeline.runner import _downstream_stages

    frames = _downstream_stages("frames")
    assert "outline" not in frames
    assert "summarize" in frames and "render" in frames
    outline = _downstream_stages("outline")
    assert "frames" not in outline
    assert "summarize" in outline


def test_stage_keys_follow_declared_dependencies(env):
    """outline 不再被 frames 无关地级联；summarize 仍同时依赖 outline+frames。"""
    ctx, _cfg, _db, _store = env
    keys = dict(stage_plan(ctx))
    outline_a = stage_key(ctx, "outline", "", {"segment": keys["segment"], "frames": "frames-a"})
    outline_b = stage_key(ctx, "outline", "", {"segment": keys["segment"], "frames": "frames-b"})
    assert outline_a == outline_b
    sum_a = stage_key(ctx, "summarize", "", {"outline": keys["outline"], "frames": "frames-a"})
    sum_b = stage_key(ctx, "summarize", "", {"outline": keys["outline"], "frames": "frames-b"})
    assert sum_a != sum_b


def test_full_pipeline_offline(env):
    ctx, cfg, db, store = env
    assert run_all(ctx) == [True] * len(STAGES)

    note = store.path("BVtest", 1, FILE_OF_STAGE["render"])
    assert note.is_file()
    text = note.read_text(encoding="utf-8")

    assert 'subtitle_source: "manual"' in text
    assert 'summary_mode: "extractive"' in text
    assert "## 1." in text
    # 笔记正文不出现时间标记与 HTML 锚点（前者是噪音，后者在部分编辑器里显示成乱码）
    assert "?t=" not in text
    assert "<a id=" not in text
    assert text.count("\n- ") >= 1
    assert "\n\n\n" not in text

    sections = json.loads(store.path("BVtest", 1, "sections.json").read_text(encoding="utf-8"))
    assert sections["sections"]
    assert sections["sections"][0]["seg_ids"]


def test_stage_is_idempotent(env):
    ctx, cfg, db, store = env
    assert run_all(ctx) == [True] * len(STAGES)
    # 第二遍应当全部命中产物，一个阶段都不执行
    assert run_all(ctx) == [False] * len(STAGES)


def test_missing_artifact_reruns_stage_but_not_downstream(env):
    ctx, cfg, db, store = env
    run_all(ctx)
    store.path("BVtest", 1, "sections.json").unlink()

    result = dict(zip([s for s, _ in stage_plan(ctx)], run_all(ctx), strict=False))
    assert result["normalize"] is False  # 上游产物还在
    assert result["segment"] is True  # 自己的产物没了，重跑
    # 重跑结果与之前完全一致（确定性），所以下游键不变，渲染不需要重做
    assert result["render"] is False


def test_upstream_change_cascades_downstream(env):
    ctx, cfg, db, store = env
    run_all(ctx)

    # 改清洗规则 → normalize 键变 → segment/render 的键也应跟着变
    data = cfg.model_dump()
    data["base_dir"] = str(cfg.base_dir)
    data["normalize"] = {**data["normalize"], "rule_version": 99}
    ctx.cfg = Config(**data)

    result = dict(zip([s for s, _ in stage_plan(ctx)], run_all(ctx), strict=False))
    assert result["acquire"] is False
    assert result["normalize"] is True
    assert result["segment"] is True
    assert result["render"] is True


def test_quality_change_invalidates_fingerprint(env):
    ctx, cfg, db, store = env
    before = _fp(cfg, "segment")

    data = cfg.model_dump()
    data["base_dir"] = str(cfg.base_dir)
    data["quality"] = {"profile": "thorough", "overrides": {}}
    cfg2 = Config(**data)

    assert _fp(cfg2, "segment") != before
    assert _fp(cfg2, "normalize") == _fp(cfg, "normalize")


def test_atomic_write_leaves_no_tmp(env):
    ctx, cfg, db, store = env
    _run_stage(ctx, "acquire", stage_plan(ctx)[0][1], force=False)
    assert list(store.episode_dir("BVtest", 1).rglob("*.tmp")) == []


def test_run_course_closes_db_on_early_error(monkeypatch, tmp_path):
    """--p 写错这类早退也要关连接：Web 是常驻进程，句柄会一直占着库。"""
    from types import SimpleNamespace

    from transnote.errors import TransNoteError
    from transnote.pipeline import runner as runner_mod
    from transnote.pipeline.runner import run_course

    closed: list[int] = []

    class FakeDB:
        def __init__(self, _path):
            pass

        def close(self):
            closed.append(1)

        def upsert_course(self, _course):
            pass

        def upsert_episode(self, _ep):
            pass

        def reset_stale_jobs(self):
            return 0

    course = Course(
        id="BVx",
        source_url="u",
        bvid="BVx",
        title="t",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[Page(cid=1, page=1, title="p1", duration_ms=1000, bvid="BVx", url_page=1)],
    )
    monkeypatch.setattr(runner_mod, "Database", FakeDB)
    monkeypatch.setattr(runner_mod, "ArtifactStore", lambda _p: None)
    monkeypatch.setattr(runner_mod, "BiliClient", lambda **_kw: None)
    monkeypatch.setattr(runner_mod, "parse_target", lambda _u: SimpleNamespace(page=None, cid=None))
    monkeypatch.setattr(runner_mod, "build_course", lambda _c, _u, _t: course)

    cfg = Config(app={"data_dir": tmp_path}, base_dir=tmp_path)
    with pytest.raises(TransNoteError):
        run_course(cfg, "https://example.com/BVx", only=[9])
    assert closed == [1]


def test_retry_attempts_follow_config(env, monkeypatch):
    """source.retry.max_attempts 以前写了没人读，改它不会改变重试次数。"""
    from transnote.errors import ErrorCode, RetryableError
    from transnote.pipeline import runner as runner_mod
    from transnote.pipeline.runner import run_episode

    ctx, cfg, _db, _store = env
    data = cfg.model_dump()
    data["base_dir"] = str(cfg.base_dir)
    data["source"] = {**data["source"], "retry": {"max_attempts": 2, "backoff_ms": [1, 1]}}
    ctx.cfg = Config(**data)

    calls: list[str] = []

    def boom(_ctx, stage, _key, *, force):
        calls.append(stage)
        raise RetryableError(ErrorCode.NETWORK, "boom")

    monkeypatch.setattr(runner_mod, "_run_stage", boom)
    result = run_episode(ctx)

    assert result.status == "failed"
    assert len(calls) == 2  # max_attempts=2 → 首次 + 1 次重试


def test_run_episode_emits_stage_events(env, monkeypatch):
    """界面进度改由结构化事件驱动，别再靠正则解析日志文案。"""
    from transnote.pipeline import runner as runner_mod
    from transnote.pipeline.runner import run_episode
    from transnote.pipeline.stages import STAGES

    ctx, _cfg, _db, _store = env
    events: list[tuple[str, dict]] = []
    ctx.event = lambda kind, payload: events.append((kind, payload))

    monkeypatch.setattr(runner_mod, "_run_stage", lambda *_a, **_k: False)
    run_episode(ctx)

    assert [p["stage"] for k, p in events if k == "stage_done"] == STAGES


def test_auto_timeout_handles_unknown_duration():
    """时长未知时给足余量：固定 1200s 会把 2 小时课的 CPU 转写误判成超时。"""
    from transnote.pipeline.runner import _auto_stage_timeout

    assert _auto_stage_timeout(600_000) == 1200.0  # 10 分钟课走 1200s 下限
    assert _auto_stage_timeout(3_600_000) == 5400.0  # 1 小时课 1.5 倍
    assert _auto_stage_timeout(0) == 3600.0  # 未知时长给 1 小时


def test_status_closes_db_when_query_fails(monkeypatch, tmp_path):
    """/api/status 每 4 秒开一次库；查询异常也必须 close，不能泄漏句柄。"""
    from transnote.pipeline import runner as runner_mod

    closed: list[bool] = []

    class FakeDB:
        def __init__(self, _path):
            pass

        def list_courses(self):
            raise RuntimeError("boom")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(runner_mod, "Database", FakeDB)
    cfg = Config(app={"data_dir": tmp_path}, base_dir=tmp_path)

    with pytest.raises(RuntimeError):
        runner_mod.status(cfg)
    assert closed == [True]


def _fake_course_for_run(n: int = 2) -> Course:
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


def _install_run_course_fakes(monkeypatch, course) -> None:
    from types import SimpleNamespace

    from transnote.pipeline import runner as runner_mod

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

    monkeypatch.setattr(runner_mod, "Database", FakeDB)
    monkeypatch.setattr(runner_mod, "ArtifactStore", lambda _p: SimpleNamespace())
    monkeypatch.setattr(runner_mod, "BiliClient", lambda **_kw: SimpleNamespace(has_cookie=False))
    monkeypatch.setattr(runner_mod, "parse_target", lambda _u: SimpleNamespace(page=None, cid=None))
    monkeypatch.setattr(runner_mod, "build_course", lambda _c, _u, _t: course)
    monkeypatch.setattr(runner_mod, "resolve_cid_from_web", lambda _u: (None, None))


def test_auth_breaker_uses_error_code_before_message(monkeypatch, tmp_path):
    """error_code=INTERNAL 时，即使文案里带 AUTH_REQUIRED 也不该误停队列。"""
    from transnote.errors import ErrorCode
    from transnote.pipeline import runner as runner_mod
    from transnote.pipeline.runner import EpisodeResult, run_course

    course = _fake_course_for_run()
    _install_run_course_fakes(monkeypatch, course)
    calls: list[int] = []

    def fake_run_episode(ctx, **_kw):
        calls.append(ctx.episode.idx)
        if ctx.episode.idx == 1:
            return EpisodeResult(
                ctx.episode.idx,
                ctx.episode.title,
                "failed",
                [],
                "[AUTH_REQUIRED] 文案里出现了登录错误",
                ErrorCode.INTERNAL,
            )
        return EpisodeResult(ctx.episode.idx, ctx.episode.title, "done")

    monkeypatch.setattr(runner_mod, "run_episode", fake_run_episode)
    cfg = Config(app={"data_dir": tmp_path}, base_dir=tmp_path)
    report = run_course(cfg, "https://example.com/BVauth", jobs=1)

    assert calls == [1, 2]
    assert len(report.results) == 2


def test_auth_breaker_falls_back_to_message_without_error_code(monkeypatch, tmp_path):
    """旧调用只填了 error 文案时，字符串匹配仍然是兜底。"""
    from transnote.pipeline import runner as runner_mod
    from transnote.pipeline.runner import EpisodeResult, run_course

    course = _fake_course_for_run()
    _install_run_course_fakes(monkeypatch, course)
    calls: list[int] = []

    def fake_run_episode(ctx, **_kw):
        calls.append(ctx.episode.idx)
        return EpisodeResult(
            ctx.episode.idx,
            ctx.episode.title,
            "failed",
            [],
            "[AUTH_REQUIRED] 登录态失效",
            None,
        )

    monkeypatch.setattr(runner_mod, "run_episode", fake_run_episode)
    cfg = Config(app={"data_dir": tmp_path}, base_dir=tmp_path)
    report = run_course(cfg, "https://example.com/BVauth", jobs=1)

    assert calls == [1]
    assert len(report.results) == 1


def test_acquire_retries_ai_subtitle_without_url(env, monkeypatch):
    """B 站 AI 字幕偶发只返回 id_str、不返回签名 URL；应重试而不是直接转写。"""
    import transnote.pipeline.stages as stages

    ctx, _cfg, _db, store = env
    ctx.subtitle_file = None
    calls = {"n": 0}

    class FakeClient:
        has_cookie = True

        def player(self, _bvid, _cid, _prefer):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "subtitle": {
                        "subtitles": [
                            {"lan": "ai-zh", "id_str": "track-1"},
                        ]
                    }
                }
            return {
                "subtitle": {
                    "subtitles": [
                        {
                            "lan": "ai-zh",
                            "id_str": "track-1",
                            "subtitle_url": "https://example.test/subtitle.json",
                        }
                    ]
                }
            }

        def subtitle_body(self, _url):
            return {"body": [{"from": 0, "to": 1139, "content": "重试后拿到的字幕"}]}

        def login_state(self):
            return True

    ctx.client = FakeClient()  # type: ignore[assignment]
    monkeypatch.setattr(stages.time, "sleep", lambda _seconds: None)
    stages.stage_acquire(ctx)

    manifest = store.read_json(ctx.course.id, ctx.episode.idx, "acquire.json")
    assert calls["n"] == 2
    assert manifest["mode"] == "subtitle"
    assert manifest["subtitle"]["lan"] == "ai-zh"


def test_acquire_drops_foreign_subtitle_track(env):
    """B 站 v2 串集时，即使别的视频字幕覆盖率 100% 也不能用。"""
    import transnote.pipeline.stages as stages

    ctx, _cfg, _db, store = env
    ctx.subtitle_file = None
    hash32 = "fb248602b3cf903f32031cccfb9e0b33"
    aid = 212234657
    expected = f"{aid}{ctx.episode.cid}"

    class FakeClient:
        has_cookie = True

        def player(self, _bvid, _cid, _prefer):
            return {
                "aid": aid,
                "subtitle": {
                    "subtitles": [
                        {
                            "lan": "ai-zh",
                            "id_str": "foreign",
                            "subtitle_url": (
                                "https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/"
                                f"1133787144572592648716407319{hash32}.json"
                            ),
                        },
                        {
                            "lan": "ai-zh",
                            "id_str": "right",
                            "subtitle_url": (
                                f"https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/{expected}{hash32}.json"
                            ),
                        },
                    ]
                },
            }

        def subtitle_body(self, url):
            text = "别的视频" if "1133787144" in url else "本集 asyncio 内容"
            return {"body": [{"from": 0, "to": 1139, "content": text}]}

        def login_state(self):
            return True

    ctx.client = FakeClient()  # type: ignore[assignment]
    stages.stage_acquire(ctx)

    manifest = store.read_json(ctx.course.id, ctx.episode.idx, "acquire.json")
    assert manifest["mode"] == "subtitle"
    assert manifest["subtitle"]["cues"][0]["text"] == "本集 asyncio 内容"


def test_manual_subtitle_imports_without_network(env):
    """逃生通道：--subtitle-file 不该碰 B 站接口（client 为 None 也必须能跑）。"""
    from transnote.pipeline.stages import stage_acquire

    ctx, _cfg, _db, store = env
    assert ctx.client is None
    stage_acquire(ctx)

    manifest = store.read_json(ctx.course.id, ctx.episode.idx, "acquire.json")
    assert manifest["mode"] == "subtitle"  # 决策：走字幕，不转写
    assert manifest["subtitle"]["lan"] == "manual"  # 来源：手动导入
    assert len(manifest["subtitle"]["cues"]) >= 2

    # 走完转写+清洗（字幕路径只是格式转换，不该加载 ASR 引擎）
    from transnote.pipeline.stages import stage_normalize, stage_transcribe

    stage_transcribe(ctx)
    stage_normalize(ctx)
    segs = store.read_segments(ctx.course.id, ctx.episode.idx)
    assert len(segs) >= 2
    assert all(s.source == "manual" for s in segs)
