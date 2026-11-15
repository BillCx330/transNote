"""导出：Obsidian 双链与 docx 结构。"""

from __future__ import annotations

from pathlib import Path

import pytest

from transnote.config import Config
from transnote.domain.models import Course
from transnote.render.markdown import export_course_index, render_note
from transnote.summarize.schema import NoteSummary
from tests.test_render import _build


def _course() -> Course:
    return Course(
        id="BV1test",
        source_url="https://www.bilibili.com/video/BV1test",
        bvid="BV1test",
        title="测试课",
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[],
    )


def test_index_uses_wiki_links(tmp_path: Path) -> None:
    cfg = Config(render={"export_dir": tmp_path, "link_style": "wiki"})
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
    out = export_course_index(cfg, _course(), rows)
    assert out is not None
    text = out.read_text(encoding="utf-8")
    assert "[[001-第 1 讲(上)|001]]" in text


def test_render_adds_backlink_in_wiki_mode(tmp_path: Path) -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    cfg = Config(render={"link_style": "wiki"})
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "返回目录：[[00-目录]]" in md


def test_markdown_mode_has_no_wiki(tmp_path: Path) -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    md = render_note(course, ep, doc, segs, secs, cfg, summary=summary)
    assert "[[" not in md


def test_docx_export_structure(tmp_path: Path) -> None:
    pytest.importorskip("docx")
    from docx import Document

    from transnote.export.docx import merge_to_docx

    md = """---
title: "测试"
---

# 第一讲

正文 **加粗** 与 `代码`。

## 小节

- 项目一
- 项目二

```python
print("hi")
```

| A | B |
|---|---|
| 1 | 2 |

> 引用
"""
    out = merge_to_docx([("第一讲", md)], tmp_path / "out.docx", course_title="测试课")
    doc = Document(out)
    texts = [p.text for p in doc.paragraphs]
    assert "第一讲" in texts
    assert any("加粗" in t for t in texts)
    assert any("print" in t for t in texts)
    assert any("项目一" in t for t in texts)
    assert len(doc.tables) == 1
    assert doc.tables[0].cell(1, 1).text == "2"
    # frontmatter 不应出现在正文里
    assert not any("title:" in t for t in texts)
