"""单集进度模型：按"阶段耗时"而不是"阶段个数"折算进度。

为什么需要它
------------
旧实现只有 `transcribe` 与 `summarize` 会回调进度，而且回调值被当成
"课程级进度"反算成单集进度：

- 采集（下载音频）、清洗、分章、渲染全程没有任何回调 → 进度条长时间停在
  一个固定值，看起来像卡死；
- 有字幕时转写只要 2 秒，却占了和"整段 ASR"一样的进度份额 → 一开跑就跳到
  半格，后面全是假的。

现在的模型
----------
把每个阶段先验成一个**秒数成本**（与视频时长、档位、是否截图有关），
进度 = 已完成阶段的成本 + 当前阶段成本 × 阶段内比例，再除以总成本。

- 阶段内比例：有回调就用回调（转写按音频秒数、整理按里程碑）；
  没有回调就按 `1 - exp(-elapsed/expected)` 渐近填充，**永远不会自己走到 100%**，
  但会持续缓慢移动，并同时显示"已用 xx 秒"，不会再有死值。
- 阶段完成时用实测耗时校准先验（新旧 5:5 融合），下一次同类阶段更准。
- 只允许前进：校准、并发、事件乱序都不该让进度条往回跳。

这个类是纯状态机，时间可注入，因此可以离线测。
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence

from .stages import STAGES

# 阶段先验：单位秒。数值来自本机实测（RTX 5060 / CPU 回退）与一次 23 分钟
# 音频的拆解，只求量级正确；真正的修正靠 finish() 里的实测校准。
_ACQUIRE_FIXED_S = 8.0
_NORMALIZE_PER_S = 1 / 500
_RENDER_S = 1.2
_SEGMENT_S = 0.3
_LLM_FIXED_S = 45.0
_LLM_PER_S = 1 / 60
_FRAMES_S = 25.0


def stage_priors(
    duration_ms: int,
    *,
    asr_speed: float = 8.0,
    frames: bool = False,
    llm: bool = True,
) -> dict[str, float]:
    """给七个阶段各估一个期望耗时（秒）。

    `asr_speed` 是"音频秒数 / 转写秒数"，优先用 metrics 里的本机实测值。
    有字幕时转写会很快，由 `on_acquire()` 在采集完成后把这一项压下去。
    """
    seconds = max(1.0, (duration_ms or 0) / 1000.0)
    speed = max(0.5, float(asr_speed or 8.0))
    return {
        "acquire": _ACQUIRE_FIXED_S + seconds / 120,
        "transcribe": seconds / speed,
        "normalize": 1.0 + seconds * _NORMALIZE_PER_S,
        "segment": _SEGMENT_S,
        # 规划一次模型调用；真正写正文在 summarize。
        "outline": 18.0 if llm else 0.5,
        "summarize": (_LLM_FIXED_S + seconds * _LLM_PER_S) if llm else 2.0,
        "frames": _FRAMES_S if frames else 0.2,
        "render": _RENDER_S,
    }


class EpisodeProgress:
    """单集进度。所有方法都在事件线程里调用，本身不加锁（由调用方加）。"""

    def __init__(
        self,
        priors: dict[str, float],
        *,
        stages: Sequence[str] = STAGES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._priors = {k: max(0.05, float(v)) for k, v in priors.items()}
        self._stages = list(stages)
        self._clock = clock
        self._stage: str | None = None
        self._stage_t0 = 0.0
        self._tick = 0.0
        self._tick_at = 0.0
        self._done: list[str] = []
        self._elapsed: dict[str, float] = {}
        self._pct = 0.0
        self._started_at: float | None = None
        self._finished_at: float | None = None

    # ---------------------------------------------------------------- 事件

    def start(self) -> None:
        self._started_at = self._clock()

    def on_acquire(self, mode: str | None) -> None:
        """采集完成后据实际模式修正转写成本。

        字幕路径下转写只是格式转换，继续按"整段 ASR"算会让进度条在
        转写完成后突然多跳一大格。
        """
        if not mode:
            return
        if mode.startswith("subtitle"):
            self._priors["transcribe"] = 2.0
        elif mode == "asr_gap":
            # 只补缺口：通常是全长的一小部分，但可能一个缺口都没有
            self._priors["transcribe"] = max(5.0, self._priors["transcribe"] * 0.4)

    def enter(self, stage: str) -> None:
        if stage not in self._priors:
            return
        self._stage = stage
        self._stage_t0 = self._clock()
        self._tick = 0.0
        self._tick_at = self._stage_t0

    def tick(self, fraction: float) -> None:
        """阶段内进度（0–1）。只接受前进，避免多线程回调抖动。"""
        if self._stage is None:
            return
        try:
            f = float(fraction)
        except (TypeError, ValueError):
            return
        new_tick = max(self._tick, min(1.0, max(0.0, f)))
        if new_tick > self._tick:
            self._tick = new_tick
            self._tick_at = self._clock()
        elif self._tick_at <= 0:
            self._tick_at = self._clock()

    def finish(self, stage: str, elapsed_s: float | None = None) -> None:
        if stage not in self._priors or stage in self._done:
            return
        if elapsed_s is None:
            elapsed_s = max(0.0, self._clock() - self._stage_t0)
        elapsed_s = max(0.0, float(elapsed_s))
        self._elapsed[stage] = elapsed_s
        # 实测校准：太短的阶段（分章 0.3s）噪声大，不参与
        if elapsed_s >= 0.5:
            self._priors[stage] = 0.5 * self._priors[stage] + 0.5 * elapsed_s
        self._done.append(stage)
        if self._stage == stage:
            self._stage = None
            self._tick = 0.0

    def finish_episode(self) -> None:
        self._finished_at = self._clock()

    # ---------------------------------------------------------------- 读数

    def _in_stage(self) -> float:
        if self._stage is None:
            return 0.0
        expected = max(1.0, self._priors.get(self._stage, 1.0))
        now = self._clock()
        elapsed = max(0.0, now - self._stage_t0)

        if self._tick <= 0:
            # 还没有任何里程碑：整体按时间渐近填充
            return min(0.97, 1.0 - math.exp(-elapsed / expected))
        # 有里程碑：从里程碑值出发，用同样的时间常数往 100% 缓动。
        # 实跑发现整理阶段只在 0.15/0.45/0.86 三个点回调，一次撰写调用几十秒，
        # 若"有里程碑就只认里程碑"，进度条会在 45% 冻住 40 秒——正是要修的病。
        since = max(0.0, now - self._tick_at)
        ramp = self._tick + (1.0 - self._tick) * (1.0 - math.exp(-since / expected))
        # 缓动封顶 0.97；显式 tick 报到 1.0 就认 100（阶段其实已写完，只差收尾）
        return max(self._tick, min(0.97, ramp))

    def percent(self) -> float:
        total = sum(self._priors.values()) or 1.0
        done = sum(self._priors.get(s, 0.0) for s in self._done)
        current = self._priors.get(self._stage or "", 0.0) * self._in_stage()
        raw = (done + current) / total * 100
        if len(self._done) >= len(self._stages):
            raw = 100.0
        # 只前进：校准、乱序事件、并发都不该让数字倒退
        self._pct = max(self._pct, min(100.0, raw))
        return self._pct

    def remaining_s(self) -> float:
        total = sum(self._priors.values())
        done = sum(self._priors.get(s, 0.0) for s in self._done)
        current = self._priors.get(self._stage or "", 0.0) * self._in_stage()
        return max(0.0, total - done - current)

    def snapshot(self) -> dict:
        stage = self._stage
        expected = self._priors.get(stage or "", 0.0) if stage else 0.0
        elapsed_stage = max(0.0, self._clock() - self._stage_t0) if stage else 0.0
        started = self._started_at or self._clock()
        elapsed = (self._finished_at or self._clock()) - started
        return {
            "stage": stage,
            "stage_index": (self._stages.index(stage) + 1) if stage in self._stages else 0,
            "stage_total": len(self._stages),
            "stage_percent": round(self._in_stage() * 100, 1) if stage else None,
            "stage_elapsed_s": round(elapsed_stage, 1),
            "stage_expected_s": round(expected, 1),
            "episode_percent": round(self.percent(), 1),
            "elapsed_s": round(max(0.0, elapsed), 1),
            "remaining_s": round(self.remaining_s(), 1),
            "stages_done": list(self._done),
            "stage_elapsed": {k: round(v, 1) for k, v in self._elapsed.items()},
        }
