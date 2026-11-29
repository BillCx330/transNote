"""把已取到的截图放回正文，而不是只堆在文末「画面摘录」。

写作模型不一定每次都听提示词复制图片行；这里按规划知识点和时间戳做一次
确定性补位：每个知识点最多放一张，优先放该知识点时间范围内的第一帧。
已经由模型内联过的知识点不重复放，文末附录只保留没进正文的图。
"""

from __future__ import annotations

import re
from pathlib import Path

from ..domain.models import Segment
from ..util.timefmt import ms_to_ts
from .quality import _heading_text, _title_key
from .schema import NotePlan

_HEADING = re.compile(r"^(#{2})\s+(.+)$")
_IMAGE = re.compile(r"!\[[^\]]*\]\(frames/([^)\s]+)\)")


def _plan_input(
    segments: list[Segment], max_chars: int
) -> tuple[list[Segment], bool]:
    """返回规划实际使用的句子列表，以及是否是长课采样。"""
    usable = [s for s in segments if "noise" not in s.flags] or segments
    total = sum(len(s.text) for s in usable)
    if total > max_chars:
        # 长课规划用的是开头/中段/结尾采样，from/to 对应该采样列表；
        # 这里必须用同一份采样，否则帧会映射到错误的小节。
        from .author import _sample_for_plan
        from .sampling import plan_budget

        budget = plan_budget(max_chars)
        return _sample_for_plan(usable, budget), True
    return usable, False


def _segment_at(segments: list[Segment], at_ms: int) -> int:
    """时间戳落在第几个 segment（0-based）；落在空隙时取最近的一个。"""
    if not segments:
        return 0
    lo, hi = 0, len(segments)
    while lo < hi:
        mid = (lo + hi) // 2
        if segments[mid].end_ms <= at_ms:
            lo = mid + 1
        else:
            hi = mid
    idx = min(lo, len(segments) - 1)
    if idx > 0 and at_ms < segments[idx].start_ms:
        before = segments[idx - 1]
        if at_ms - before.end_ms < segments[idx].start_ms - at_ms:
            return idx - 1
    return idx


def _plan_index(
    plan: NotePlan, segments: list[Segment], at_ms: int, *, sampled: bool = False
) -> int | None:
    if not plan.sections or not segments:
        return None
    idx = _segment_at(segments, at_ms)
    seg = segments[idx]
    # 长课采样只覆盖开头/中段/结尾。落在未采样空档的帧不能硬塞到最近的
    # 采样句所属小节，否则截图会跑到错误的知识点下面。
    if sampled:
        # 长课采样之间有空档。先按规划小节的完整时间范围归属；只有落入
        # 唯一一个范围时才插图，多个范围重叠时宁可不放，避免插错知识点。
        from .long_writer import _section_time_ranges

        ranges = _section_time_ranges(plan, segments)
        if len(ranges) == len(plan.sections):
            matches = [
                i for i, (start, end) in enumerate(ranges)
                if start <= at_ms <= end
            ]
            if len(matches) == 1:
                return matches[0]
        return None
    line = idx + 1
    for i, sec in enumerate(plan.sections):
        if sec.from_line and sec.to_line and sec.from_line <= line <= sec.to_line:
            return i
    if sampled:
        return None
    # 规划没给 from/to：按时间比例落到第几块（仍然只作为兜底）。
    end_ms = max(1, int(segments[-1].end_ms or 1))
    return min(len(plan.sections) - 1, max(0, int(at_ms / end_ms * len(plan.sections))))


def _match_heading(
    title: str, headings: list[tuple[int, str]], plan_index: int, plan_count: int
) -> int | None:
    key = _title_key(title)
    if key:
        for line_no, heading in headings:
            hk = _title_key(heading)
            if hk == key or (len(key) >= 4 and len(hk) >= 4 and (key in hk or hk in key)):
                return line_no
    # 规划与正文一一对应时，按顺序兜底；数量不一致就不猜。
    if len(headings) == plan_count and plan_index < len(headings):
        return headings[plan_index][0]
    return None


def _has_image(lines: list[str], start: int, end: int) -> bool:
    return any(_IMAGE.search(lines[i]) for i in range(start, min(end, len(lines))))


def inline_frame_images(
    markdown: str,
    frames: list[dict],
    plan: NotePlan | None,
    segments: list[Segment],
    *,
    max_chars: int,
    max_total: int | None = None,
) -> tuple[str, int]:
    """在正文每个知识点下补一张截图。返回 (新正文, 插入张数)。"""
    md = markdown or ""
    if not md.strip() or not frames or plan is None or not plan.sections:
        return md, 0
    plan_segments, sampled = _plan_input(segments, max_chars)
    if not plan_segments:
        return md, 0

    lines = md.splitlines()
    headings: list[tuple[int, str]] = []
    in_fence = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        # 代码块里的 `## 配置说明` 是注释，不是小节标题。
        if not in_fence and line.startswith("## ") and _heading_text(line):
            headings.append((i, _heading_text(line)))
    heading_lines = [i for i, _ in headings]
    section_heading: dict[int, int] = {}
    for pi, sec in enumerate(plan.sections):
        line_no = _match_heading(sec.title, headings, pi, len(plan.sections))
        if line_no is not None:
            section_heading[pi] = line_no

    # 正文已经内联过的图不再重复。
    # 正文内联兜底按知识点数量走；长课不再被写死的 8 张卡住。
    limit = max_total if max_total is not None else len(plan.sections)
    used = set(_IMAGE.findall(md))
    chosen: dict[int, tuple[int, str]] = {}
    for frame in sorted(frames, key=lambda f: int(f.get("at_ms") or 0)):
        image = Path(str(frame.get("image") or "")).name
        if not image or image in used:
            continue
        at_ms = int(frame.get("at_ms") or 0)
        pi = _plan_index(plan, plan_segments, at_ms, sampled=sampled)
        if pi is None or pi in chosen or pi not in section_heading:
            continue
        start = section_heading[pi]
        later = [x for x in heading_lines if x > start]
        end = later[0] if later else len(lines)
        if _has_image(lines, start, end):
            continue
        chosen[pi] = (at_ms, image)
        used.add(image)
        if len(chosen) >= limit:
            break

    if not chosen:
        return md, 0

    for pi, (at_ms, image) in sorted(
        chosen.items(), key=lambda kv: section_heading[kv[0]], reverse=True
    ):
        at = section_heading[pi] + 1
        lines[at:at] = ["", f"![画面 {ms_to_ts(at_ms)}](frames/{image})", ""]
    out = "\n".join(lines)
    if md.endswith("\n"):
        out += "\n"
    return out, len(chosen)
