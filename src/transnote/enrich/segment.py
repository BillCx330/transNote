"""分段：把线性文本切成章节。

优先级（可靠性降序）：
1. B 站官方章节 view_points —— 免费、准确，有就必用
2. 固定窗口 —— 兜底，但**切点要吸附到句子边界**，否则第一段结尾是"那么接下来我们"
3. 整段成章 —— 短视频

M0 不做语义分段：官方章节的覆盖率比想象中高，而语义分段在没有 LLM 命名的情况下
收益有限。等 M1 有了摘要能力再补。
"""

from __future__ import annotations

from ..domain.models import Section, Segment

_SENT_END = "。！？!?；;…"

# 改动分段逻辑时递增，让下游产物自动失效
RULE_VERSION = 2


def _snap_boundary(segments: list[Segment], target_ms: int, tolerance_ms: int = 15_000) -> int:
    """把切点吸附到附近的句子结尾。

    要**双向**找最近的句末，不能只往后扫：目标点常常落在某句中段，
    往后会越过整整一句话，切出来第一段就少了内容。
    """
    candidates = [
        s.end_ms
        for s in segments
        if s.text and s.text[-1] in _SENT_END and abs(s.end_ms - target_ms) <= tolerance_ms
    ]
    if candidates:
        return min(candidates, key=lambda x: abs(x - target_ms))

    # 无标点 ASR 字幕：退而求其次，找目标附近最大的静音停顿。
    best: tuple[int, int] | None = None
    for a, b in zip(segments, segments[1:], strict=False):
        gap = b.start_ms - a.end_ms
        if gap <= 0:
            continue
        mid = (a.end_ms + b.start_ms) // 2
        if abs(mid - target_ms) <= tolerance_ms and (best is None or gap > best[0]):
            best = (gap, mid)
    if best is not None:
        return best[1]

    for s in segments:
        if s.start_ms >= target_ms:
            return s.start_ms
    return segments[-1].end_ms if segments else target_ms


def _assign(
    segments: list[Segment],
    start_ms: int,
    end_ms: int,
    taken: set[str] | None = None,
) -> list[str]:
    """取落在区间内的 segment id。

    `taken` 用于官方章节：view_points 允许重叠（相邻章节的区间可能相交），
    一个 segment 只能归一个 section，否则正文和统计里会重复出现。
    按章节在时间上的先后，先到的章节拥有重叠部分。
    """
    ids: list[str] = []
    for s in segments:
        if not (start_ms <= s.start_ms < end_ms):
            continue
        if taken is not None:
            if s.id in taken:
                continue
            taken.add(s.id)
        ids.append(s.id)
    return ids


def _from_chapters(segments: list[Segment], chapters: list[dict], duration_ms: int) -> list[Section]:
    raw: list[tuple[str, int, int]] = []
    for ch in chapters:
        start = int(round(float(ch.get("start_time") or 0) * 1000))
        end = int(round(float(ch.get("end_time") or 0) * 1000))
        title = (ch.get("title") or "").strip() or "未命名"
        raw.append((title, start, end))
    raw.sort(key=lambda x: x[1])

    # 官方章节首尾对齐到视频时长，并补齐相邻章节之间的空档，避免
    # 空档里的转写没有 section、后续时间轴/截图归属丢段。
    if raw:
        raw[0] = (raw[0][0], min(raw[0][1], 0), raw[0][2])
        raw[-1] = (raw[-1][0], raw[-1][1], max(raw[-1][2], duration_ms))
    for i in range(len(raw) - 1):
        title, start, end = raw[i]
        next_start = raw[i + 1][1]
        if end < next_start:
            raw[i] = (title, start, next_start)

    sections: list[Section] = []
    taken: set[str] = set()
    for title, start, end in raw:
        ids = _assign(segments, start, end, taken)
        if not ids:
            continue
        sections.append(
            Section(
                id=f"sec_{len(sections) + 1:02d}",
                idx=len(sections) + 1,
                title=title,
                start_ms=start,
                end_ms=end,
                seg_ids=ids,
                source="view_point",
            )
        )
    return sections


def _from_windows(segments: list[Segment], duration_ms: int, window_ms: int) -> list[Section]:
    boundaries = [0]
    t = window_ms
    while t < duration_ms - window_ms // 3:
        b = _snap_boundary(segments, t)
        if b > boundaries[-1]:
            boundaries.append(b)
        t += window_ms
    boundaries.append(max(duration_ms, segments[-1].end_ms if segments else duration_ms))

    sections: list[Section] = []
    for i in range(len(boundaries) - 1):
        start, end = boundaries[i], boundaries[i + 1]
        ids = _assign(segments, start, end)
        if not ids:
            continue
        sections.append(
            Section(
                id=f"sec_{len(sections) + 1:02d}",
                idx=len(sections) + 1,
                title=f"第 {len(sections) + 1} 节",
                start_ms=start,
                end_ms=end,
                seg_ids=ids,
                source="fixed",
            )
        )
    return sections


def build_sections(
    segments: list[Segment],
    chapters: list[dict] | None,
    duration_ms: int,
    *,
    window_ms: int = 600_000,
    min_sections: int = 2,
) -> list[Section]:
    if not segments:
        return []

    duration_ms = max(duration_ms, segments[-1].end_ms)

    if chapters and len(chapters) >= min_sections:
        out = _from_chapters(segments, chapters, duration_ms)
        if len(out) >= min_sections:
            return out

    # 阈值取 2× 窗口：这样 16 分钟的课不会被硬切成两半（重复讲同一个知识点），
    # 而 25 分钟以上仍会分章。宁可少切一刀，也不要切在知识点中间。
    if duration_ms > window_ms * 2:
        return _from_windows(segments, duration_ms, window_ms)

    return [
        Section(
            id="sec_01",
            idx=1,
            title="全文",
            start_ms=0,
            end_ms=duration_ms,
            seg_ids=[s.id for s in segments],
            source="fixed",
        )
    ]
