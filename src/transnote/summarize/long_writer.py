"""长课知识点组：把 outline 的 from/to 映射到完整转写并分组。

从 summarize/author.py 抽出。这里只做确定性的区间映射、超长知识点拆块和
按字符预算分组；真正的写作与合并仍在 author.py，避免形成循环依赖。
"""

from __future__ import annotations

from ..domain.models import Segment
from .schema import NotePlan, PlanSection


def _split_by_chars(segs: list[Segment], limit: int) -> list[list[Segment]]:
    units: list[list[Segment]] = []
    cur: list[Segment] = []
    size = 0
    for s in segs:
        if cur and size + len(s.text) > limit:
            units.append(cur)
            cur, size = [], 0
        cur.append(s)
        size += len(s.text) + 4
    if cur:
        units.append(cur)
    return units


def _section_time_ranges(
    plan: NotePlan, plan_segments: list[Segment]
) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int] | None] = []
    for sec in plan.sections:
        if sec.from_line >= 1 and sec.to_line >= sec.from_line:
            sampled = plan_segments[sec.from_line - 1 : sec.to_line]
            if sampled:
                ranges.append(
                    (min(s.start_ms for s in sampled), max(s.end_ms for s in sampled))
                )
                continue
        ranges.append(None)
    valid = [(i, r[0], r[1]) for i, r in enumerate(ranges) if r]
    if not valid:
        return []
    all_start = min(s.start_ms for s in plan_segments)
    all_end = max(s.end_ms for s in plan_segments)
    for i, r in enumerate(ranges):
        if r:
            continue
        before = [v for v in valid if v[0] < i]
        after = [v for v in valid if v[0] > i]
        if before and after:
            lo, hi = before[-1][2], after[0][1]
            if lo >= hi:
                # outline 按知识依赖而非时间排序，前后区间可能反转。
                lo, hi = min(lo, hi), max(lo, hi) + 1
            ranges[i] = (lo, hi)
        elif before:
            # 尾节没有 after：一直补到全片末尾，不能只给 1ms 空区间。
            lo = before[-1][2]
            ranges[i] = (lo, max(lo + 1, all_end))
        elif after:
            # 首节没有 before：从全片开头补到下一节起点。
            hi = max(1, after[0][1])
            lo = min(max(0, all_start), hi - 1)
            ranges[i] = (max(0, lo), hi)
    return [r for r in ranges if r]


def _plan_section_segments(
    sec: PlanSection,
    plan_segments: list[Segment],
    usable: list[Segment],
    time_range: tuple[int, int] | None = None,
) -> list[Segment]:
    if time_range is None:
        if sec.from_line < 1 or sec.to_line < sec.from_line:
            return []
        sampled = plan_segments[sec.from_line - 1 : sec.to_line]
        if not sampled:
            return []
        start = min(s.start_ms for s in sampled)
        end = max(s.end_ms for s in sampled)
    else:
        start, end = time_range
    return [s for s in usable if s.end_ms > start and s.start_ms < end]


def _group_plan_sections(
    plan: NotePlan,
    plan_segments: list[Segment],
    usable: list[Segment],
    limit: int,
) -> list[list[tuple[int, PlanSection, list[Segment]]]]:
    if not plan.sections or not usable:
        return []
    ranges = _section_time_ranges(plan, plan_segments)
    if not ranges:
        return []
    # outline 按知识依赖排序时 from/to 可能重叠；同一个句子只归给重叠最多、
    # 中心最近的唯一小节，避免同一段原文在两节里各写一遍。
    owners: dict[str, tuple[tuple[int, float], int]] = {}
    for idx, _sec in enumerate(plan.sections):
        start, end = ranges[idx]
        for seg in usable:
            overlap = min(seg.end_ms, end) - max(seg.start_ms, start)
            if overlap <= 0:
                continue
            distance = abs(
                (seg.start_ms + seg.end_ms) / 2 - (start + end) / 2
            )
            score = (overlap, -distance)
            old = owners.get(seg.id)
            if old is None or score > old[0]:
                owners[seg.id] = (score, idx)
    sections: list[tuple[int, PlanSection, list[Segment]]] = []
    covered: set[str] = set()
    for idx, sec in enumerate(plan.sections):
        segs = [
            s for s in _plan_section_segments(sec, plan_segments, usable, ranges[idx])
            if owners.get(s.id, (None, idx))[1] == idx
        ]
        segs.sort(key=lambda s: s.start_ms)
        if not segs:
            # 规划给了一个空/越界范围：拿时间中点最近的原文兜底，保证
            # 该知识点至少有机会被写出来，而不是静默丢节。优先拿还没被
            # 其它小节覆盖的句子，避免同一段原文被两个知识点重复写。
            start, end = ranges[idx]
            mid = (start + end) / 2
            pool = [s for s in usable if s.id not in covered] or usable
            segs = [min(pool, key=lambda s: abs(s.start_ms - mid))]
        for seg in segs:
            covered.add(seg.id)
        # 单个知识点过长时先拆成写作块，避免一组 prompt 直接超出预算。
        if segs and sum(len(s.text) for s in segs) > limit:
            for chunk in _split_by_chars(segs, limit):
                sections.append((idx, sec, chunk))
        elif segs:
            sections.append((idx, sec, segs))
    if not sections:
        return []
    # 采样窗口之间的空档、规划漏填 from/to 的尾部，按时间就近并入最近小节。
    for seg in usable:
        if seg.id in covered:
            continue
        best = min(
            range(len(sections)),
            key=lambda i: min(
                abs(seg.start_ms - sections[i][2][0].start_ms),
                abs(seg.start_ms - sections[i][2][-1].end_ms),
            ),
        )
        sections[best][2].append(seg)
    # 空档/尾部回填后，单个知识点可能重新超过 limit；再拆一次，
    # 否则一个大空档就能把单组源文撑破 10k，长课仍会卡在首组。
    expanded: list[tuple[int, PlanSection, list[Segment]]] = []
    for idx, sec, segs in sections:
        if not segs:
            continue
        segs.sort(key=lambda s: s.start_ms)
        if sum(len(s.text) for s in segs) > limit:
            for chunk in _split_by_chars(segs, limit):
                expanded.append((idx, sec, chunk))
        else:
            expanded.append((idx, sec, segs))
    sections = expanded
    groups: list[list[tuple[int, PlanSection, list[Segment]]]] = []
    cur: list[tuple[int, PlanSection, list[Segment]]] = []
    size = 0
    for item in sections:
        if not item[2]:
            continue
        item[2].sort(key=lambda s: s.start_ms)
        plen = sum(len(s.text) for s in item[2])
        if cur and size + plen > limit:
            groups.append(cur)
            cur, size = [], 0
        cur.append(item)
        size += plen
    if cur:
        groups.append(cur)
    return groups


