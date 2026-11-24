"""规划采样预算：只在这里定义，避免 stages/author/figures 三处漂移。"""

from __future__ import annotations

PLAN_SAMPLE_CHARS = 120_000
PLAN_SAMPLE_CEILING = 240_000


def plan_budget(max_transcript_chars: int) -> int:
    """规划输入预算：写作阈值的 3 倍，至少 12 万，最多 24 万。"""
    return min(
        PLAN_SAMPLE_CEILING,
        max(max_transcript_chars * 3, PLAN_SAMPLE_CHARS),
    )
