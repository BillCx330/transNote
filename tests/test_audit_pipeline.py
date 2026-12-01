"""审计修复的离线回归：引擎缓存、帧文件名、frames.json 产物登记。"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

from transnote.config import Config
from transnote.domain.models import Course, Episode, Page, Section, Segment
from transnote.enrich import vision
from transnote.pipeline import stages
from transnote.pipeline.stages import Ctx, FrameGrabber
from transnote.store.artifacts import ArtifactStore
from transnote.store.db import Database
from transnote.summarize import NoteSummary


def test_engine_cache_ignores_per_episode_glossary_and_is_bounded(monkeypatch) -> None:
    """术语表按集变化，但模型不该跟着每集重新加载；缓存也不能无限增长。"""
    built: list[dict] = []
    monkeypatch.setattr(stages, "build_engine", lambda **kw: built.append(kw) or object())
    stages._ENGINE_CACHE.clear()

    def ctx_for(cfg: Config):
        return SimpleNamespace(cfg=cfg, spec=cfg.quality_spec)

    try:
        cfg_a = Config(asr={"initial_prompt": "Python、PyCharm"})
        cfg_b = Config(asr={"initial_prompt": "Python、PyCharm、矩阵"})
        assert stages._engine_key(ctx_for(cfg_a)) == stages._engine_key(ctx_for(cfg_b))

        first = stages._engine(ctx_for(cfg_a))
        second = stages._engine(ctx_for(cfg_b))
        assert first is second
        assert len(built) == 1
        assert built[0]["initial_prompt"] is None  # 术语表逐次传入，不做默认值

        for i in range(stages._ENGINE_CACHE_MAX + 2):
            cfg = Config(asr={"vad": {"max_segment_ms": 1_000 + i * 1_000}})
            stages._engine(ctx_for(cfg))
        assert len(stages._ENGINE_CACHE) <= stages._ENGINE_CACHE_MAX
    finally:
        stages._ENGINE_CACHE.clear()


def test_frame_filename_uses_timestamp_and_does_not_overwrite_existing(tmp_path, monkeypatch) -> None:
    """agent 丢弃过帧后列表长度会回退，补取不能覆盖同名旧图。"""
    cfg = Config(
        frames={"enabled": True, "mode": "agent"},
        llm={"enabled": False},
        base_dir=tmp_path,
    )
    store = ArtifactStore(tmp_path)
    frames_dir = store.episode_dir("BVx", 1, create=True) / "frames"
    frames_dir.mkdir(parents=True)
    old_first = frames_dir / "frame_01.jpg"
    old_third = frames_dir / "frame_03.jpg"
    old_first.write_bytes(b"old-1")
    old_third.write_bytes(b"old-3")

    ctx = SimpleNamespace(
        cfg=cfg,
        store=store,
        course=SimpleNamespace(id="BVx"),
        episode=SimpleNamespace(id="BVx_p001", idx=1),
        log=lambda _m: None,
    )
    monkeypatch.setattr(vision, "build_client", lambda *_a, **_k: None)
    monkeypatch.setattr(vision, "page_url", lambda *_a, **_k: "https://example/v")
    monkeypatch.setattr(vision, "get_streams", lambda *_a, **_k: SimpleNamespace(video_url="v"))

    def fake_grab(_url, _at_ms, out, **_kw) -> None:
        out.write_bytes(b"new")

    monkeypatch.setattr(vision, "grab_frame", fake_grab)

    existing = [
        {"at_ms": 1_000, "image": "courses/BVx/episodes/p001/frames/frame_01.jpg", "text": "一"},
        {"at_ms": 3_000, "image": "courses/BVx/episodes/p001/frames/frame_03.jpg", "text": "三"},
    ]
    grabber = FrameGrabber(ctx, existing=existing)
    try:
        result = grabber.capture(7_000, "补一帧", include_image=True)
    finally:
        grabber.close()

    assert "![画面 00:07](frames/frame_000007000.jpg)" in result
    assert grabber.frames[-1]["image"].endswith("/frame_000007000.jpg")
    assert (frames_dir / "frame_000007000.jpg").read_bytes() == b"new"
    assert old_first.read_bytes() == b"old-1"
    assert old_third.read_bytes() == b"old-3"


def test_frame_time_is_clamped_to_video_end() -> None:
    """写作阶段可能请求正好等于总时长的帧，ffmpeg 会越界失败。"""
    grabber = object.__new__(FrameGrabber)
    grabber.ctx = SimpleNamespace(episode=SimpleNamespace(duration_ms=30_000))
    assert grabber._clamp_at(30_000) == 29_500
    assert grabber._clamp_at(-5) == 0
    assert grabber._clamp_at(12_000) == 12_000


def test_frame_duplicate_uses_absolute_time_gap() -> None:
    """2499ms 和 2501ms 只差 2ms，不能因为整除分桶不同而各取一帧。"""
    grabber = object.__new__(FrameGrabber)
    grabber.ctx = SimpleNamespace(cfg=Config(frames={"min_gap_ms": 2500}))
    grabber.frames = [{"at_ms": 2499, "text": "x"}]
    assert grabber._duplicate(2501) is not None


def test_capture_many_runs_vision_concurrently(tmp_path, monkeypatch) -> None:
    """批量取帧时，慢的视觉调用要并发出队；截图仍串行。"""
    cfg = Config(
        frames={
            "enabled": True,
            "mode": "agent",
            "vision_concurrency": 3,
        },
        llm={"enabled": True, "vision_model": "fake"},
        base_dir=tmp_path,
    )
    store = ArtifactStore(tmp_path)
    (store.episode_dir("BVx", 1, create=True) / "frames").mkdir(parents=True, exist_ok=True)
    ctx = SimpleNamespace(
        cfg=cfg,
        store=store,
        course=SimpleNamespace(id="BVx"),
        episode=SimpleNamespace(id="BVx_p001", idx=1),
        log=lambda _m: None,
    )
    monkeypatch.setattr(vision, "page_url", lambda *_a, **_k: "https://example/v")
    monkeypatch.setattr(vision, "get_streams", lambda *_a, **_k: SimpleNamespace(video_url="v"))

    def fake_grab(_url, _at_ms, out, **_kw) -> None:
        out.write_bytes(b"jpg")

    monkeypatch.setattr(vision, "grab_frame", fake_grab)

    barrier = threading.Barrier(3, timeout=3)
    errors: list[str] = []

    class FakeVision:
        def chat_vision(self, *_a, **_kw) -> str:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                errors.append("not concurrent")
            return "画面文字"

        def close(self) -> None:
            pass

    monkeypatch.setattr(vision, "build_client", lambda *_a, **_k: FakeVision())

    grabber = FrameGrabber(ctx)
    try:
        results = grabber.capture_many([(5_000, "a"), (15_000, "b"), (25_000, "c")])
    finally:
        grabber.close()

    assert errors == []
    assert len(results) == 3
    assert all("画面文字" in r for r in results)
    assert len(grabber.frames) == 3
    assert [f["at_ms"] for f in grabber.frames] == [5_000, 15_000, 25_000]


def test_summarize_refreshes_frames_artifact_after_adding_frames(tmp_path, monkeypatch) -> None:
    """写作阶段补帧后 frames.json 变大，artifacts 记录必须同步，否则下次重取帧。"""
    cfg = Config(
        frames={"enabled": True, "mode": "agent"},
        llm={"enabled": False},
        normalize={"t2s": False},
        base_dir=tmp_path,
    )
    db = Database(tmp_path / "t.db")
    store = ArtifactStore(tmp_path)
    course = Course(
        id="BVx",
        source_url="u",
        bvid="BVx",
        title="测试课程",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[Page(cid=1, page=1, title="第一讲", duration_ms=60_000)],
    )
    ep = Episode(
        id="BVx_p001",
        course_id="BVx",
        idx=1,
        bvid="BVx",
        cid=1,
        title="第一讲",
        duration_ms=60_000,
        page_url="u?p=1",
    )
    db.upsert_course(course)
    db.upsert_episode(ep)
    try:
        segment = Segment(
            "seg_000001",
            0,
            60_000,
            "这是一段足够长的课程讲解文本。" * 8,
            "subtitle",
        )
        store.write_segments(course.id, ep.idx, [segment])
        section = Section(
            id="sec_01",
            idx=1,
            title="全文",
            start_ms=0,
            end_ms=60_000,
            seg_ids=[segment.id],
            source="fixed",
        )
        store.write_json(
            course.id,
            ep.idx,
            "sections.json",
            {"schema_version": 1, "sections": [section.to_dict()]},
        )
        frames_path = store.write_json(
            course.id,
            ep.idx,
            "frames.json",
            {"enabled": True, "mode": "agent", "frames": []},
        )
        artifact_key = "frames-artifact-key"
        frames_fp = json.dumps(
            cfg.stage_fingerprint().get("frames", {}),
            sort_keys=True,
            ensure_ascii=False,
        )
        store.record(db, artifact_key, ep.id, "frames", frames_path, frames_fp)
        assert store.is_fresh(db, artifact_key, frames_path)

        class FakeGrabber:
            def __init__(self, _ctx, existing=None, *, origin="frames") -> None:
                self.frames = [dict(x) for x in (existing or [])]
                self.origin = origin

            def capture(self, at_ms: int, reason: str = "") -> str:
                self.frames.append(
                    {
                        "at_ms": at_ms,
                        "section_idx": 1,
                        "section_title": "全文",
                        "cue": reason,
                        "image": "courses/BVx/episodes/p001/frames/frame_000012000.jpg",
                        "text": "画面里写着公式",
                    }
                )
                return "画面里写着公式"

            def close(self) -> None:
                return None

        def fake_summarize(*_a, grab=None, **_kw) -> NoteSummary:
            assert grab is not None
            assert grab(12_000, "补一帧") == "画面里写着公式"
            return NoteSummary(
                mode="llm",
                model="fake",
                note_title="第一讲",
                markdown="## 1. 测试\n- 要点",
            )

        monkeypatch.setattr(stages, "FrameGrabber", FakeGrabber)
        monkeypatch.setattr(stages, "summarize", fake_summarize)

        ctx = Ctx(
            cfg=cfg,
            db=db,
            store=store,
            client=None,  # type: ignore[arg-type]
            course=course,
            episode=ep,
            spec=cfg.quality_spec,
        )
        stages.stage_summarize(ctx)

        frames = store.read_json(course.id, ep.idx, "frames.json")["frames"]
        assert len(frames) == 1
        assert store.is_fresh(db, artifact_key, frames_path)
    finally:
        db.close()
