"""正文内联截图：按规划知识点确定性补位。"""

from __future__ import annotations

from transnote.domain.models import Segment
from transnote.summarize.figures import inline_frame_images
from transnote.summarize.schema import NotePlan, PlanSection

MD = """## 1. 定义

这是定义段。

## 2. 例一

这是例一段。

## 3. 例二

这是例二段。
"""


def _segs() -> list[Segment]:
    return [
        Segment(id="s1", start_ms=0, end_ms=10_000, text="定义", source="test"),
        Segment(id="s2", start_ms=10_000, end_ms=20_000, text="例一", source="test"),
        Segment(id="s3", start_ms=20_000, end_ms=30_000, text="例二", source="test"),
    ]


def _plan() -> NotePlan:
    return NotePlan(
        sections=[
            PlanSection(title="定义", from_line=1, to_line=1),
            PlanSection(title="例一", from_line=2, to_line=2),
            PlanSection(title="例二", from_line=3, to_line=3),
        ]
    )


def test_inlines_one_frame_per_planned_section() -> None:
    frames = [
        {"at_ms": 5_000, "image": "ep/frames/f1.jpg", "text": "定义图"},
        {"at_ms": 15_000, "image": "ep/frames/f2.jpg", "text": "例一图"},
        {"at_ms": 25_000, "image": "ep/frames/f3.jpg", "text": "例二图"},
    ]
    md, count = inline_frame_images(
        MD, frames, _plan(), _segs(), max_chars=100_000
    )
    assert count == 3
    assert md.index("## 1. 定义") < md.index("f1.jpg") < md.index("## 2. 例一")
    assert md.index("## 2. 例一") < md.index("f2.jpg") < md.index("## 3. 例二")
    assert md.index("## 3. 例二") < md.index("f3.jpg")


def test_heading_inside_code_fence_is_not_an_insertion_point() -> None:
    md = (
        "## 1. 定义\n\n这是定义段。\n\n"
        "```bash\n## 3. 例二\n```\n"
    )
    frames = [{"at_ms": 25_000, "image": "ep/frames/f3.jpg", "text": "例二图"}]
    out, count = inline_frame_images(md, frames, _plan(), _segs(), max_chars=100_000)
    assert count == 0
    assert "f3.jpg" not in out


def test_existing_inline_image_is_not_duplicated() -> None:
    md = MD.replace(
        "这是例一段。", "这是例一段。\n\n![画面 00:15](frames/f2.jpg)"
    )
    frames = [{"at_ms": 15_000, "image": "ep/frames/f2.jpg", "text": "例一图"}]
    out, count = inline_frame_images(md, frames, _plan(), _segs(), max_chars=100_000)
    assert count == 0
    assert out == md


def _long_segments() -> list[Segment]:
    return [
        Segment(
            id=f"L{i}", start_ms=i * 10_000, end_ms=(i + 1) * 10_000,
            text="长课内容" * 170, source="test",
        )
        for i in range(400)
    ]


def test_long_video_uses_sampled_plan_and_assigns_gap_by_section_range() -> None:
    from transnote.summarize.figures import _plan_input

    segs = _long_segments()
    sample, sampled = _plan_input(segs, 1_000)
    assert sampled and len(sample) < len(segs)
    plan = NotePlan(
        sections=[PlanSection(title="长课", from_line=1, to_line=len(sample))]
    )
    md = "## 长课\n\n正文。\n"

    frame_in_sample = {
        "at_ms": sample[0].start_ms,
        "image": "ep/frames/f1.jpg",
        "text": "采样段里的图",
    }
    out, count = inline_frame_images(md, [frame_in_sample], plan, segs, max_chars=1_000)
    assert count == 1
    assert "f1.jpg" in out

    ordered = sorted(sample, key=lambda s: s.start_ms)
    gap_len, gap_start, gap_end = max(
        (b.start_ms - a.end_ms, a.end_ms, b.start_ms)
        for a, b in zip(ordered, ordered[1:])
    )
    assert gap_len > 60_000
    frame_in_gap = {
        "at_ms": (gap_start + gap_end) // 2,
        "image": "ep/frames/f2.jpg",
        "text": "未采样段里的图",
    }
    # 只有一个规划小节时，空档帧的归属是唯一的，不能再静默丢图。
    out2, count2 = inline_frame_images(md, [frame_in_gap], plan, segs, max_chars=1_000)
    assert count2 == 1
    assert "f2.jpg" in out2


def test_unknown_heading_does_not_get_random_image() -> None:
    md = "## 完全不同的标题\n\n正文。\n"
    frames = [{"at_ms": 5_000, "image": "ep/frames/f1.jpg", "text": "图"}]
    out, count = inline_frame_images(md, frames, _plan(), _segs(), max_chars=100_000)
    assert count == 0
    assert out == md
