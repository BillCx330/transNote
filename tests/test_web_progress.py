"""界面进度契约：/api/running 要给出阶段、单集、本次任务三层读数。

前端只做展示，所有数值口径都在后端定，所以这里锁死口径：
- stage_percent 是"当前阶段内"的比例，不是课程进度；
- episode_percent 由阶段耗时加权得出；
- course_percent 只在集结算时跳一格，集内平滑增长；
- 失败集也算"已处理"，否则 185 集里失败一集会让总进度倒退。
"""

from __future__ import annotations

import pytest

import transnote.web.app as web_app


@pytest.fixture()
def fresh(monkeypatch):
    # 固定先验，避免测试依赖真实配置/实测 metrics
    monkeypatch.setattr(web_app, "_priors_for", lambda _ms: {s: 10.0 for s in web_app.STAGES})
    with web_app._lock:
        st = web_app._state
        st.running = True
        st.job = "test"
        st.course_title = ""
        st.episode = None
        st.active = {}
        st.jobs = 1
        st.stages = {s: "pending" for s in web_app.STAGES}
        st.stage_times = {}
        st.tracker = None
        st.progress = {}
        st.last_error = None
        st.run_total = 0
        st.run_index = 0
        st.run_done = 0
        st.run_failed = 0
        st.ep_times = []
        st.profile_asr_model = None
        st.logs.clear()
        web_app._cancel.clear()
    yield web_app
    with web_app._lock:
        web_app._state.running = False
        web_app._state.active = {}
        web_app._state.tracker = None
        web_app._cancel.clear()


def test_web_concurrency_limit_is_conservative():
    # 实测 ASR 重负载下 2 个 worker 比 3 个快；CLI 仍可用 --jobs 调高。
    assert web_app.MAX_JOBS == 2


def test_profile_event_updates_asr_model_for_priors(fresh):
    web_app._event("course", {"title": "编程课", "total": 2, "course_id": "BVx"})
    web_app._event("profile", {"key": "programming", "asr_model": "medium"})
    assert web_app._state.profile_asr_model == "medium"

    web_app._event("course", {"title": "下一门", "total": 1, "course_id": "BVy"})
    assert web_app._state.profile_asr_model is None


def test_stage_progress_drives_episode_progress(fresh):
    web_app._event("course", {"title": "线性代数", "total": 2, "course_id": "BVx"})
    web_app._event(
        "episode_start",
        {"index": 1, "total": 2, "idx": 5, "title": "行列式", "duration_ms": 600_000},
    )
    web_app._event("stage_start", {"stage": "transcribe"})
    web_app._progress(0.5, "已转写 300s / 600s")

    data = web_app.running()
    p = data["progress"]
    assert p["stage"] == "transcribe"
    assert p["stage_index"] == web_app.STAGES.index("transcribe") + 1
    assert p["stage_percent"] == 50.0
    assert 0 < p["episode_percent"] < 100
    assert data["stages"]["transcribe"] == "running"
    assert data["logs"][-1].endswith("已转写 300s / 600s")

    before = p["episode_percent"]
    web_app._event("stage_done", {"stage": "transcribe", "elapsed_s": 12})
    data = web_app.running()
    assert data["stages"]["transcribe"] == "done"
    assert data["stage_times"]["transcribe"] == 12.0
    assert data["progress"]["episode_percent"] > before


def test_course_percent_counts_finished_episodes(fresh):
    web_app._event("course", {"title": "线代", "total": 2, "course_id": "BVx"})
    web_app._event(
        "episode_start",
        {"index": 1, "total": 2, "idx": 1, "title": "a", "duration_ms": 600_000},
    )
    for stage in web_app.STAGES:
        web_app._event("stage_start", {"stage": stage})
        web_app._event("stage_done", {"stage": stage, "elapsed_s": 2})
    web_app._event("episode_end", {"idx": 1, "status": "done", "elapsed_s": 20})

    data = web_app.running()
    p = data["progress"]
    assert p["episodes_done"] == 1
    assert p["episodes_succeeded"] == 1
    assert p["episodes_total"] == 2
    assert p["course_percent"] == 50.0
    assert p["remaining_episodes"] == 1
    assert p["eta_s"] is not None  # 有一集实测后就能给 ETA


def test_multiple_active_episodes_are_exposed(fresh):
    web_app._event("course", {"title": "并发课", "total": 3, "course_id": "BVx", "jobs": 2})
    web_app._event(
        "episode_start",
        {"index": 1, "total": 3, "idx": 1, "title": "a", "duration_ms": 600_000},
    )
    web_app._event(
        "episode_start",
        {"index": 2, "total": 3, "idx": 2, "title": "b", "duration_ms": 600_000},
    )
    web_app._event("stage_start", {"idx": 1, "stage": "transcribe"})
    web_app._episode_progress(1, 0.5, "半程")
    web_app._event("stage_done", {"idx": 1, "stage": "transcribe", "elapsed_s": 3})

    data = web_app.running()
    assert data["workers"] == 2
    assert data["progress"]["active_count"] == 2
    assert [item["idx"] for item in data["active"]] == [1, 2]
    assert data["active"][0]["progress"]["episode_percent"] > 0
    assert data["progress"]["course_percent"] > 0

    web_app._event("episode_end", {"idx": 1, "status": "done", "elapsed_s": 12})
    data = web_app.running()
    assert len(data["active"]) == 1
    assert data["active"][0]["idx"] == 2
    assert data["progress"]["episodes_done"] == 1
    assert data["progress"]["remaining_episodes"] == 1
    assert data["progress"]["course_percent"] >= 33.3


def test_failed_episode_does_not_rewind_course_progress(fresh):
    web_app._event("course", {"title": "线代", "total": 3, "course_id": "BVx"})
    web_app._event(
        "episode_start",
        {"index": 2, "total": 3, "idx": 2, "title": "b", "duration_ms": 600_000},
    )
    with web_app._lock:
        web_app._state.run_done = 1
    web_app._event(
        "episode_end",
        {"idx": 2, "status": "failed", "error": "[NETWORK] x", "error_code": "NETWORK", "elapsed_s": 5},
    )

    data = web_app.running()
    assert data["progress"]["episodes_done"] == 2  # 失败也算已处理
    assert data["progress"]["episodes_succeeded"] == 0
    assert data["progress"]["episodes_failed"] == 1
    with web_app._lock:
        assert web_app._state.ep_times == []  # 失败耗时不能拉低 ETA
    assert data["last_error"]["code"] == "NETWORK"
    assert data["last_error"]["hint"]  # 有可读提示
    assert data["progress"]["course_percent"] > 60


def test_auth_error_exposes_hint(fresh):
    web_app._event("course", {"title": "t", "total": 1, "course_id": "BVx"})
    web_app._event(
        "episode_start",
        {"index": 1, "total": 1, "idx": 1, "title": "a", "duration_ms": 1000},
    )
    web_app._event(
        "episode_end",
        {
            "idx": 1,
            "status": "failed",
            "error": "[AUTH_REQUIRED] 登录态失效",
            "error_code": "AUTH_REQUIRED",
            "elapsed_s": 1,
        },
    )
    data = web_app.running()
    assert "Cookie" in data["last_error"]["hint"] or "cookies" in data["last_error"]["hint"]


def test_priors_follow_task_overrides(monkeypatch):
    """高级选项只作用于本次任务，进度先验必须用"生效配置"而不是磁盘配置。

    实跑开按需截图时，先验仍按 frames=0.2s 算，frames 阶段一到 97% 就停住。
    """
    from transnote.config import Config

    base = Config(frames={"enabled": False}, llm={"enabled": False})
    over = Config(frames={"enabled": True}, llm={"enabled": False})
    monkeypatch.setattr(web_app, "_cfg", lambda: base)
    monkeypatch.setattr(web_app, "_asr_speed", lambda _c, _model=None: 8.0)

    with web_app._lock:
        web_app._state.run_cfg = None
    assert web_app._priors_for(60_000)["frames"] == 0.2

    with web_app._lock:
        web_app._state.run_cfg = over
    try:
        assert web_app._priors_for(60_000)["frames"] == 25.0
    finally:
        with web_app._lock:
            web_app._state.run_cfg = None


def test_asr_speed_uses_current_device(tmp_path, monkeypatch):
    """GPU 上跑过 20× 之后改用 CPU，不能还按 20× 估——那会把转写先验算成 1/8。"""
    from transnote.config import Config
    from transnote.store.db import Database

    cfg = Config(app={"data_dir": tmp_path}, asr={"device": "cpu"})
    db = Database(tmp_path / "transnote.db")
    try:
        db.set_metric("asr_speed:faster-whisper:small:cuda", 20.0)
        db.set_metric("asr_speed:faster-whisper:small:cpu", 2.4)
    finally:
        db.close()

    assert web_app._asr_speed(cfg) == 2.4

    auto = Config(app={"data_dir": tmp_path}, asr={"device": "auto"})
    monkeypatch.setattr(web_app, "_cuda_ok", lambda: False)
    assert web_app._asr_speed(auto) == 2.4
    monkeypatch.setattr(web_app, "_cuda_ok", lambda: True)
    assert web_app._asr_speed(auto) == 20.0


def test_asr_speed_falls_back_to_median(tmp_path):
    from transnote.config import Config
    from transnote.store.db import Database

    cfg = Config(app={"data_dir": tmp_path}, asr={"device": "cuda"})
    db = Database(tmp_path / "transnote.db")
    try:
        db.set_metric("asr_speed:faster-whisper:small:cpu", 2.0)
        db.set_metric("asr_speed:faster-whisper:small:other", 4.0)
    finally:
        db.close()
    assert web_app._asr_speed(cfg) == 3.0  # 中位数


def test_task_overrides_apply_emoji_and_frame_budget():
    """界面上的数字要真的进配置：emoji 开关、截图上限、取帧轮数。"""
    from transnote.config import Config

    base = Config()
    req = web_app.GrabReq(
        url="x",
        emoji=False,
        frames_max=3,
        frames_steps=99,
        frame_appendix=False,
        inline_frames=False,
    )
    cfg = web_app._cfg_with_overrides(base, req)

    assert cfg.render.emoji_headings is False
    assert cfg.render.frame_appendix is False
    assert cfg.render.inline_frames is False
    assert cfg.frames.max_per_episode == 3
    assert cfg.frames.agent_max_steps == 24  # 夹在 1–24


def test_task_overrides_for_asr_glossary_and_thinking():
    from transnote.config import Config

    base = Config()
    req = web_app.GrabReq(
        url="x",
        asr_model="large-v3",
        glossary="Copilot, GPT-4 Turbo",
        reasoning_effort="high",
    )
    cfg = web_app._cfg_with_overrides(base, req)
    assert cfg.quality.overrides.get("asr_model") == "large-v3"
    assert cfg.asr.initial_prompt == "Copilot, GPT-4 Turbo"
    assert cfg.llm.reasoning_effort == "high"

    bad = web_app.GrabReq(url="x", reasoning_effort="max")
    try:
        web_app._cfg_with_overrides(base, bad)
        raise AssertionError("应当拒绝非法 thinking 强度")
    except Exception as e:
        assert "reasoning_effort" in str(e)
