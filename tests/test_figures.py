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


def test_existing_inline_image_is_not_duplicated() -> None:
    md = MD.replace(
        "这是例一段。", "这是例一段。\n\n![画面 00:15](frames/f2.jpg)"
    )
    frames = [{"at_ms": 15_000, "image": "ep/frames/f2.jpg", "text": "例一图"}]
    out, count = inline_frame_images(md, frames, _plan(), _segs(), max_chars=100_000)
    assert count == 0
    assert out == md


def test_long_video_sampled_plan_is_left_untouched() -> None:
    frames = [{"at_ms": 5_000, "image": "ep/frames/f1.jpg", "text": "定义图"}]
    md, count = inline_frame_images(MD, frames, _plan(), _segs(), max_chars=1)
    assert count == 0
    assert md == MD


def test_unknown_heading_does_not_get_random_image() -> None:
    md = "## 完全不同的标题\n\n正文。\n"
    frames = [{"at_ms": 5_000, "image": "ep/frames/f1.jpg", "text": "图"}]
    out, count = inline_frame_images(md, frames, _plan(), _segs(), max_chars=100_000)
    assert count == 0
    assert out == md
