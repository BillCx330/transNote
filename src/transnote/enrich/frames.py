"""按需取帧：从转写里挑“值得看一眼画面”的时间点。

不做定时抽帧——那会把 200P 变成上万张图。只挑主讲人明确把注意力引向
画面（如图 / 公式 / 这段代码）的句子，且做时间去重与数量上限。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..domain.models import Section, Segment

# 强线索：基本一定伴随画面
_STRONG = re.compile(
    r"如图|下图|上图|这张图|这个图|这幅图|看这里|注意看|看这张|"
    r"这个公式|这段代码|看代码|幻灯片|白板|PPT|板书"
)
# 弱线索：可能只是口头提到，需要与其他条件竞争
_WEAK = re.compile(r"公式|代码|表格|曲线|坐标|示意|演示|界面|流程图|架构图|目录结构")


@dataclass(frozen=True)
class FrameRequest:
    at_ms: int
    section_idx: int
    section_title: str
    cue: str


def _section_of(sections: list[Section], at_ms: int) -> Section | None:
    for sec in sections:
        if sec.start_ms <= at_ms < sec.end_ms:
            return sec
    return sections[-1] if sections else None


def pick_frame_requests(
    segments: list[Segment],
    sections: list[Section],
    *,
    max_frames: int = 6,
    min_gap_ms: int = 8000,
) -> list[FrameRequest]:
    """按时间挑取帧点，返回按时间排序的请求。"""
    if max_frames <= 0 or not segments:
        return []
    gap = max(2000, int(min_gap_ms))

    candidates: list[FrameRequest] = []
    seen_bucket: set[int] = set()
    for seg in segments:
        if "noise" in seg.flags:
            continue
        text = seg.text or ""
        m = _STRONG.search(text) or _WEAK.search(text)
        if not m:
            continue
        at = seg.start_ms + min(1500, max(300, (seg.end_ms - seg.start_ms) // 2))
        bucket = at // gap
        if bucket in seen_bucket:
            continue
        sec = _section_of(sections, at)
        candidates.append(
            FrameRequest(
                at_ms=at,
                section_idx=sec.idx if sec else 0,
                section_title=sec.title if sec else "",
                cue=m.group(0),
            )
        )
        seen_bucket.add(bucket)

    if len(candidates) <= max_frames:
        return candidates

    # 上限为 1 时只有"取第一个"这一种含义：直接返回，别走下面的均分公式
    # （那个公式要除以 max_frames-1，为 1 时会除零）
    if max_frames <= 1:
        return [candidates[0]]

    # 均匀抽样，避免前面的“如图”把 6 个名额全占了
    n = len(candidates)
    picked = [candidates[round(i * (n - 1) / (max_frames - 1))] for i in range(max_frames)]
    return sorted({c.at_ms: c for c in picked}.values(), key=lambda x: x.at_ms)
