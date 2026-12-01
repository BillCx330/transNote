"""进度模型：按阶段耗时折算，且"卡住"必须能自己往前走。

这些断言对应界面上的三个承诺：
1. 没有回调的阶段，进度也会随时间缓慢移动（不再出现死值）；
2. 任何校准/乱序事件都不能让进度倒退；
3. 只有真正跑完所有阶段才是 100%。
"""

from __future__ import annotations

import pytest

from transnote.pipeline.progress import EpisodeProgress, stage_priors
from transnote.pipeline.stages import STAGES


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _progress(clock: Clock, duration_ms: int = 600_000, **kwargs) -> EpisodeProgress:
    return EpisodeProgress(stage_priors(duration_ms, **kwargs), clock=clock)


def test_priors_cover_all_stages_and_scale_with_duration():
    short = stage_priors(60_000)
    long = stage_priors(3_600_000)
    assert set(short) == set(STAGES)
    assert all(v > 0 for v in short.values())
    assert long["transcribe"] > short["transcribe"]
    assert long["summarize"] > short["summarize"]


def test_faster_asr_shrinks_transcribe_prior():
    slow = stage_priors(600_000, asr_speed=2.4)
    fast = stage_priors(600_000, asr_speed=20.0)
    assert fast["transcribe"] < slow["transcribe"]


def test_stage_without_callbacks_still_moves():
    """采集阶段没有任何回调：靠时间渐近填充，数值必须变，但走不到 100%。"""
    clock = Clock()
    p = _progress(clock)
    p.start()
    p.enter("acquire")

    first = p.percent()
    clock.advance(10)
    second = p.percent()
    clock.advance(120)
    third = p.percent()

    assert first == 0.0
    assert 0.0 < second < third
    assert p.snapshot()["stage_percent"] < 100.0


def test_tick_only_accepts_forward_values():
    clock = Clock()
    p = _progress(clock)
    p.start()
    p.enter("transcribe")
    p.tick(0.4)
    p.tick(0.2)  # 迟到的旧回调
    p.tick(5.0)  # 越界值
    assert p.snapshot()["stage_percent"] == 100.0


def test_percent_never_goes_backwards_when_calibrated():
    """实测耗时远大于先验时，校准不应该让进度倒退。"""
    clock = Clock()
    p = _progress(clock, duration_ms=600_000)
    p.start()
    p.enter("acquire")
    clock.advance(5)
    before = p.percent()
    # 采集实际花了 300 秒（远大于先验），校准会把这一阶段的权重抬高
    p.finish("acquire", elapsed_s=300)
    after = p.percent()
    assert after >= before


def test_subtitle_mode_makes_room_without_jumping_back():
    clock = Clock()
    p = _progress(clock, duration_ms=1_800_000, asr_speed=8.0)
    p.start()
    p.enter("acquire")
    clock.advance(2)
    p.finish("acquire", elapsed_s=2)
    before = p.percent()
    p.on_acquire("subtitle")  # 有字幕：转写几乎不花时间
    after = p.percent()
    assert after >= before
    assert p.snapshot()["remaining_s"] < stage_priors(1_800_000)["transcribe"]


def test_reaches_hundred_only_after_all_stages():
    clock = Clock()
    p = _progress(clock)
    p.start()
    for stage in STAGES[:-1]:
        p.enter(stage)
        clock.advance(1)
        p.finish(stage)
        assert p.percent() < 100.0
    p.enter(STAGES[-1])
    p.finish(STAGES[-1])
    assert p.percent() == 100.0


def test_remaining_seconds_decrease_and_never_negative():
    clock = Clock()
    p = _progress(clock)
    p.start()
    first = p.remaining_s()
    for stage in STAGES:
        p.enter(stage)
        clock.advance(1)
        p.finish(stage)
    assert p.remaining_s() == 0.0
    assert first > 0


def test_snapshot_shape_is_stable():
    clock = Clock()
    p = _progress(clock)
    p.start()
    p.enter("summarize")
    snap = p.snapshot()
    for key in (
        "stage",
        "stage_index",
        "stage_total",
        "stage_percent",
        "stage_elapsed_s",
        "episode_percent",
        "elapsed_s",
        "remaining_s",
        "stages_done",
        "stage_elapsed",
    ):
        assert key in snap
    assert snap["stage"] == "summarize"
    assert snap["stage_index"] == STAGES.index("summarize") + 1


def test_unknown_stage_is_ignored():
    clock = Clock()
    p = _progress(clock)
    p.start()
    p.enter("nope")
    assert p.snapshot()["stage"] is None
    p.finish("nope")
    assert p.percent() == 0.0


def test_zero_duration_is_handled():
    """时长未知（0）时不能除零或给出 inf。"""
    priors = stage_priors(0)
    assert all(v > 0 for v in priors.values())
    p = EpisodeProgress(priors, clock=Clock())
    p.start()
    assert p.percent() == pytest.approx(0.0)


def test_milestone_does_not_stop_the_clock():
    """实跑发现：拿到 0.45 的里程碑后，进度条在 45% 冻了 40 秒。

    阶段内比例必须是 max(里程碑, 时间缓动)，不能"有里程碑就只认里程碑"。
    """
    clock = Clock()
    p = _progress(clock, duration_ms=60_000)  # summarize 先验约 46s
    p.start()
    p.enter("summarize")
    p.tick(0.45)
    at_tick = p.snapshot()["stage_percent"]

    clock.advance(20)
    later = p.snapshot()["stage_percent"]
    clock.advance(40)
    much_later = p.snapshot()["stage_percent"]

    assert at_tick == 45.0
    assert later > at_tick
    assert much_later > later
    assert much_later < 100.0  # 没结束就不能到 100
