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
from transnote.render.markdown import course_folder_name, read_course_index, render_note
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


def test_read_course_index_supports_wiki_links_and_filters_current(tmp_path) -> None:
    course, *_ = _build(timestamps=False)
    cfg = Config(render={"export_dir": tmp_path})
    folder = course_folder_name(course.title, course.id)
    path = tmp_path / folder / "00-目录.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "\n".join(
            [
                "| # | 标题 | 一句话 |",
                "|---|---|---|",
                "| [[001-第一节|001]] | 元组定义 | 能定义元组 |",
                "| [002](002-%E7%AC%AC%E4%BA%8C%E8%8A%82.md) | 列表操作 | 会增删改查 |",
                "| 003 | 当前讲 | 这一讲不该出现 |",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    out = read_course_index(cfg, course, before_idx=3)
    assert "P001 元组定义：能定义元组" in out
    assert "P002 列表操作：会增删改查" in out
    assert "当前讲" not in out


def test_inline_frame_is_not_duplicated_in_appendix() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    summary.markdown += "\n\n![画面 00:05](frames/frame_05.jpg)\n"
    frames = [
        {"at_ms": 5_000, "section_title": "概念", "image": "x/frames/frame_05.jpg", "text": "图"},
    ]
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary, frames=frames)
    assert md.count("frame_05.jpg") == 1
    assert "画面摘录" not in md


def test_inline_frames_can_be_disabled_but_appendix_kept() -> None:
    course, ep, doc, segs, secs, _cfg0, summary = _build(timestamps=False)
    summary.markdown += "\n\n![画面 00:05](frames/frame_05.jpg)\n"
    cfg = Config(render={"timestamps": False, "inline_frames": False, "frame_appendix": True})
    frames = [{"at_ms": 5_000, "section_title": "概念", "image": "x/frames/frame_05.jpg", "text": "图"}]
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary, frames=frames)
    assert "画面摘录" in md
    assert md.count("frame_05.jpg") == 1


def test_frame_appendix_can_be_disabled_while_inline_kept() -> None:
    course, ep, doc, segs, secs, _cfg0, summary = _build(timestamps=False)
    summary.markdown += "\n\n![画面 00:05](frames/frame_05.jpg)\n"
    cfg = Config(render={"timestamps": False, "inline_frames": True, "frame_appendix": False})
    frames = [{"at_ms": 5_000, "section_title": "概念", "image": "x/frames/frame_05.jpg", "text": "图"}]
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary, frames=frames)
    assert "画面摘录" not in md
    assert md.count("frame_05.jpg") == 1


def test_frame_text_headings_are_demoted_under_appendix() -> None:
    """画面 OCR 文本自带的小标题不能变成笔记顶层小节。"""
    course, ep, doc, segs, secs, _cfg0, summary = _build(timestamps=False)
    cfg = Config(render={"timestamps": False, "inline_frames": False, "frame_appendix": True})
    frames = [
        {
            "at_ms": 5_000,
            "section_title": "概念",
            "image": "x/frames/frame_05.jpg",
            "text": "## 代码（main.py）\n\n```python\n# 这里仍是注释\nx = 1\n```\n\n## 画面要点\n\n- 标签页",
        }
    ]
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary, frames=frames)
    assert "#### 代码（main.py）" in md
    assert "#### 画面要点" in md
    assert "\n## 代码" not in md
    assert "# 这里仍是注释" in md


def test_both_frame_displays_can_be_disabled() -> None:
    course, ep, doc, segs, secs, _cfg0, summary = _build(timestamps=False)
    summary.markdown += "\n\n![画面 00:05](frames/frame_05.jpg)\n"
    cfg = Config(render={"timestamps": False, "inline_frames": False, "frame_appendix": False})
    frames = [{"at_ms": 5_000, "section_title": "概念", "image": "x/frames/frame_05.jpg", "text": "图"}]
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary, frames=frames)
    assert "画面摘录" not in md
    assert "frame_05.jpg" not in md


def test_frontmatter_counts_strict_review_types_only() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    summary.usage["review"] = {
        "final_issues": [
            {"type": "编造", "detail": "虚构 API"},
            {"type": "事实错误", "detail": "快捷键写错"},
            {"type": "归属", "detail": "冒充老师原话"},
            {"type": "准确性", "detail": "把推测写成定论"},
        ]
    }
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "fabrication_issues: 3" in md


def test_frontmatter_uses_factcheck_blocking_count_when_present() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    summary.usage["factcheck"] = {
        "blocking_count": 2,
        "advisory_count": 4,
        "audit_issues": [],
    }
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "fabrication_issues: 2" in md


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
        id="BV1test",
        source_url="https://www.bilibili.com/video/BV1test",
        bvid="BV1test",
        title="测试课",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[],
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


def test_frontmatter_yaml_escapes_titles_and_newlines() -> None:
    """标题里的引号/反斜杠/冒号/换行不能破坏 YAML frontmatter。"""
    import yaml

    from transnote.render.markdown import render_note

    for structured in (True, False):
        course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
        ep.title = '第 1 讲 "引号" \\ 反斜杠: 冒号\n第二行'
        course.title = '课程: "A" \\ B'
        summary.note_title = '笔记 "标题":\n第二行'
        summary.model = "model\\x"
        md = render_note(
            course,
            ep,
            doc,
            segs,
            secs,
            cfg,
            summary=summary if structured else None,
        )
        frontmatter = md.split("---", 2)[1]
        data = yaml.safe_load(frontmatter)
        assert data["title"] == ep.title
        assert data["course"] == course.title
        assert "tags" in data
        if structured:
            assert data["note_title"] == summary.note_title
            assert data["summary_model"] == summary.model


def test_raw_fallback_keeps_segment_timestamps_when_timeline_off() -> None:
    """兜底原始笔记的逐段时间戳是唯一时间锚点，不能被 timestamps=False 洗掉。"""
    from transnote.render.markdown import render_note

    course, ep, doc, segs, secs, cfg, _summary = _build(timestamps=False)
    md = render_note(course, ep, doc, segs, secs, cfg, summary=None)
    assert "**[00:00]**" in md
    assert "**[00:50]**" in md


def test_render_tolerates_legacy_issue_without_type() -> None:
    """历史数据里 issues 条目可能缺 type，模板不能因此整集渲染失败。"""
    from transnote.render.markdown import render_note

    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    summary.usage = {"review": {"final_issues": [{"detail": "缺字段"}]}}
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "fabrication_issues: 0" in md


def test_emoji_flag_frontmatter_stays_compatible_with_download_filter() -> None:
    """frontmatter 的 emoji_headings 必须能被 web 下载过滤器的正则识别。

    标题里即使出现 `---`，也不能让过滤器的朴素 split 截断到 flag 之前。
    """
    from transnote.render.markdown import render_note
    from transnote.web.app import _emoji_headings_disabled

    for enabled in (True, False):
        course, ep, doc, segs, secs, _cfg, summary = _build(timestamps=False)
        ep.title = "第 1 讲 --- 特殊标题"
        course.title = "课程 --- 特殊标题"
        cfg = Config(render={"timestamps": False, "emoji_headings": enabled})
        md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)

        assert ("emoji_headings: true" in md) is enabled
        assert ("emoji_headings: false" in md) is (not enabled)
        assert _emoji_headings_disabled(md) is (not enabled)
