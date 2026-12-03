"""运行状态对象与前端安全依赖的回归测试。

`RunState` 取代了 21 个键的全局字典：重置必须一次清干净，否则上一门课的
`course_id` 会留到下一门课；维护互斥必须真的互斥，而不只是"检查过"。
"""

from __future__ import annotations

import time

import pytest

from transnote.config import Config
from transnote.pipeline.runner import STAGES
from transnote.web.runtime import RunState, TaskBusy, TaskRuntime


def test_reset_for_run_clears_all_stale_session_fields(tmp_path):
    st = RunState()
    st.running = True
    st.job = "old"
    st.course_id = "BVold"
    st.course_title = "旧课"
    st.episode = {"idx": 9}
    st.active = {9: object()}
    st.jobs = 3
    st.tracker = object()
    st.stages = {"acquire": "done"}
    st.stage_times = {"acquire": 1.0}
    st.progress = {"episode_percent": 99}
    st.last_error = {"code": "X"}
    st.run_total = 3
    st.run_done = 2
    st.run_failed = 1
    st.ep_times = [12.0]
    st.profile_asr_model = "medium"
    st.run_id = 3
    st.cancel.set()
    st.logs.append("旧日志")

    cfg = Config(app={"data_dir": tmp_path})
    with st.lock:
        st.reset_for_run(job="grab", cfg=cfg, run_id=7, log_path=tmp_path / "7.log")

    assert st.running is True
    assert st.job == "grab"
    assert st.run_cfg is cfg
    assert st.run_id == 7
    assert st.run_log_path == tmp_path / "7.log"
    assert st.course_id == ""
    assert st.course_title == ""
    assert st.episode is None
    assert st.active == {}
    assert st.jobs == 1
    assert st.tracker is None
    assert st.stages == {s: "pending" for s in STAGES}
    assert st.stage_times == {}
    assert st.progress == {}
    assert st.last_error is None
    assert st.run_total == st.run_index == st.run_done == st.run_failed == 0
    assert st.ep_times == []
    assert st.profile_asr_model is None
    assert st.cancel.is_set() is False
    assert not st.logs


def test_maintenance_guard_rejects_nested_operations_and_running_tasks(tmp_path):
    st = RunState()
    runtime = TaskRuntime(
        state=st,
        cfg_loader=lambda: Config(app={"data_dir": tmp_path}),
        priors_for=lambda _ms: {s: 1.0 for s in STAGES},
    )
    with runtime.maintenance_guard("cleanup"):
        assert st.maintenance == "cleanup#1"
        with pytest.raises(TaskBusy, match="维护"):
            with runtime.maintenance_guard("restore"):
                pass
    assert st.maintenance is None

    with st.lock:
        st.running = True
    try:
        with pytest.raises(TaskBusy, match="运行中"):
            with runtime.maintenance_guard("cleanup"):
                pass
    finally:
        with st.lock:
            st.running = False


def test_runner_clears_running_even_when_finalize_run_raises(tmp_path):
    """写 runs 失败不能把 running 永久卡在 True。"""
    st = RunState()
    runtime = TaskRuntime(
        state=st,
        cfg_loader=lambda: Config(app={"data_dir": tmp_path}),
        priors_for=lambda _ms: {s: 1.0 for s in STAGES},
    )
    cfg = Config(app={"data_dir": tmp_path})

    def boom(*_args, **_kwargs):
        raise RuntimeError("runs 写入失败")

    runtime.finalize_run = boom  # type: ignore[method-assign]
    runtime.start("grab", lambda: None, cfg)
    deadline = time.time() + 3
    while time.time() < deadline and st.running:
        time.sleep(0.01)
    assert st.running is False
    assert st.run_id is None
    assert st.run_log_path is None


def test_app_state_cancel_and_lock_are_the_same_objects():
    import transnote.web.app as web_app

    assert isinstance(web_app._state, RunState)
    assert web_app._lock is web_app._state.lock
    assert web_app._cancel is web_app._state.cancel


def test_reader_uses_vendored_dompurify_instead_of_a_hand_written_filter():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src/transnote/web/static"
    vendor = root / "vendor/purify.es.js"
    header = vendor.read_text(encoding="utf-8").splitlines()[0]
    assert header.startswith("/*! @license DOMPurify 3.")
    assert "Apache" in header and "Mozilla Public License" in header

    reader = (root / "js/pages/reader.js").read_text(encoding="utf-8")
    assert "from '../../vendor/purify.es.js" in reader
    assert "DOMPurify.sanitize" in reader
