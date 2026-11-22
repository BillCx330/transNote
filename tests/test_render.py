"""渲染层：时间轴开关与卫生层协作。

时间戳曾经是个"空转"选项：结构化笔记模板根本不输出时间，
配置打开也没有任何效果。现在打开时在文末追加可跳转时间轴，
正文保持干净；关闭时整体不出现。
"""

from __future__ import annotations

from transnote.config import Config
from transnote.domain.models import (
    Course,
    Cue,
    Episode,
    Page,
    Section,
    Segment,
    SubtitleDoc,
)
from transnote.render.markdown import render_note
from transnote.summarize.schema import NoteSummary


def _build(timestamps: bool):
    course = Course(
        id="BV1test",
        source_url="https://www.bilibili.com/video/BV1test",
        bvid="BV1test",
        title="测试课",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[
            Page(
                page=1,
                cid=111,
                title="第一节",
                duration_ms=120_000,
                bvid="BV1test",
                url_page=1,
            )
        ],
    )
    ep = Episode(
        id="BV1test_p001",
        course_id="BV1test",
        idx=1,
        bvid="BV1test",
        cid=111,
        title="第一节",
        duration_ms=120_000,
        page_url="https://www.bilibili.com/video/BV1test?p=1",
    )
    cues = [Cue(0, 50_000, "第一段内容"), Cue(50_000, 120_000, "第二段内容")]
    doc = SubtitleDoc(source="asr", lan="zh", is_machine=False, cues=cues, duration_ms=120_000)
    segments = [
        Segment(id="s1", start_ms=0, end_ms=50_000, text="第一段内容", source="asr"),
        Segment(id="s2", start_ms=50_000, end_ms=120_000, text="第二段内容", source="asr"),
    ]
    sections = [
        Section(id="sec1", idx=1, title="概念", start_ms=0, end_ms=50_000, seg_ids=["s1"]),
        Section(id="sec2", idx=2, title="应用", start_ms=50_000, end_ms=120_000, seg_ids=["s2"]),
    ]
    summary = NoteSummary(
        mode="llm",
        model="test-model",
        note_title="测试课笔记",
        content_type="knowledge",
        learner_goal="理解",
        markdown="## 概念\n\n内容 A\n\n## 应用\n\n内容 B\n",
    )
    cfg = Config(render={"timestamps": timestamps})
    return course, ep, doc, segments, sections, cfg, summary


def test_render_timeline_on() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=True)
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "⏱ 时间轴" in md
    assert "[00:00](https://www.bilibili.com/video/BV1test?p=1&t=0) 概念" in md
    assert "[00:50](https://www.bilibili.com/video/BV1test?p=1&t=50) 应用" in md


def test_render_timeline_off() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "时间轴" not in md
    assert "t=0" not in md


def test_render_frontmatter_records_emoji_setting() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    on = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "emoji_headings: true" in on

    off_cfg = Config(render={"timestamps": False, "emoji_headings": False})
    off = render_note(course, ep, doc, segs, secs, off_cfg, summary=summary)
    assert "emoji_headings: false" in off


def test_render_no_summary_has_no_timeline() -> None:
    """没有结构化摘要时走原始转写模板，不追加时间轴（模板自带时间）。"""
    course, ep, doc, segs, secs, cfg, _summary = _build(timestamps=True)
    md = render_note(course, ep, doc, segs, secs, cfg, summary=None)
    assert "⏱ 时间轴" not in md


def test_render_timeline_skipped_for_single_section() -> None:
    """只有 1 个章节时时间轴没有导航价值，不生成。"""
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=True)
    md = render_note(course, ep, doc, segs, secs[:1], cfg, summary=summary)
    assert "⏱ 时间轴" not in md


def test_course_index_encodes_special_chars(tmp_path) -> None:
    """标题带空格/括号时，目录链接必须转义，否则渲染出来是断链。"""
    import re
    from urllib.parse import unquote

    from transnote.render.markdown import export_course_index

    course = Course(
        id="BV1test", source_url="https://www.bilibili.com/video/BV1test", bvid="BV1test",
        title="测试课", up_name="up", cover_url="", structure="pages", pages=[],
    )
    rows = [
        {
            "idx": 1,
            "title": "第 1 讲 (上)",
            "done": True,
            "filename": "001-第 1 讲(上).md",
            "note_title": "开场",
            "learner_goal": "理解",
        }
    ]
    cfg = Config(render={"export_dir": tmp_path})
    out = export_course_index(cfg, course, rows)
    assert out is not None
    text = out.read_text(encoding="utf-8")
    m = re.search(r"\[001\]\(([^)]+)\)", text)
    assert m, text
    dest = m.group(1)
    assert "%20" in dest and "%28" in dest and "%29" in dest
    assert unquote(dest) == "001-第 1 讲(上).md"
