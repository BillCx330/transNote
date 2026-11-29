"""docx 导出：交付物，别等用户打开 Word 才发现图丢了/表格散了。"""

from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path

import pytest

from transnote.export.docx import markdown_to_docx, merge_to_docx

pytest.importorskip("docx")


def _tiny_png(path: Path, width: int = 1, height: int = 1) -> None:
    """不依赖 PIL 的 PNG（python-docx 只读头部尺寸）。"""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    body = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(
        b"IDAT", zlib.compress(raw)
    ) + chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


NOTE = """---
title: 测试笔记
---

# 测试笔记

## 1. 概览

普通段落，含 **加粗**、*斜体* 与 `行内代码`。

- 第一项
- 第二项

| 名称 | 说明 |
|---|---|
| 行列式 | 按行展开 |
| 余子式 | 划去行列 |

```python
print("hello")
```

### 画面

![画面 00:06](frames/f1.png)
"""


def test_markdown_to_docx_keeps_text_table_code_and_image(tmp_path: Path) -> None:
    _tiny_png(tmp_path / "frames" / "f1.png")
    out = tmp_path / "note.docx"
    markdown_to_docx(NOTE, out, base_dir=tmp_path)

    from docx import Document

    doc = Document(out)
    text = "\n".join(p.text for p in doc.paragraphs)

    assert "概览" in text
    assert "加粗" in text and "行内代码" in text
    assert "print" in text and "hello" in text        # 代码块没被吞
    assert "测试笔记" in text                          # frontmatter 之后的一级标题
    assert len(doc.tables) == 1
    assert doc.tables[0].rows[0].cells[0].text.strip() == "名称"
    assert len(doc.inline_shapes) == 1                 # 图片真的嵌进去了


def test_merge_to_docx_puts_both_episodes_in_one_file(tmp_path: Path) -> None:
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    a.write_text("## 1. 第一节\n\n内容 A\n", encoding="utf-8")
    b.write_text("## 1. 第二节\n\n内容 B\n", encoding="utf-8")
    out = merge_to_docx(
        [("第一讲", a.read_text(encoding="utf-8")), ("第二讲", b.read_text(encoding="utf-8"))],
        tmp_path / "all.docx",
        course_title="测试课程",
    )

    from docx import Document

    text = "\n".join(p.text for p in Document(out).paragraphs)
    assert "测试课程" in text
    assert "第一讲" in text and "第二讲" in text
    assert "内容 A" in text and "内容 B" in text


def test_missing_image_does_not_break_export(tmp_path: Path) -> None:
    """图片文件丢了也要出 docx：宁可少一张图，不能整个导出失败。"""
    md = "## 1. 图\n\n![缺失](frames/none.jpg)\n\n正文。\n"
    out = tmp_path / "x.docx"
    markdown_to_docx(md, out, base_dir=tmp_path)
    assert out.is_file() and out.stat().st_size > 0


def test_docx_headings_use_neutral_ink_not_word_theme_colors(tmp_path: Path) -> None:
    """Word 内置标题默认带蓝色主题色；导出应保持中性墨色，标题边框也改为灰色。"""
    out = tmp_path / "neutral.docx"
    merge_to_docx(
        [("第一讲", "# H1\n\n## H2\n\n### H3\n\n正文。\n")],
        out,
        course_title="测试课程",
    )

    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import RGBColor

    doc = Document(out)
    ink = RGBColor(0x1C, 0x1C, 0x1E)
    for name in ("Title", "Heading 1", "Heading 2", "Heading 3", "Heading 4"):
        style = doc.styles[name]
        assert style.font.color.rgb == ink
        rPr = style.element.find(qn("w:rPr"))
        color = rPr.find(qn("w:color"))
        assert color is not None
        assert qn("w:themeColor") not in color.attrib

    for p in doc.paragraphs:
        if p.style.name in {"Title", "Heading 1", "Heading 2", "Heading 3"}:
            for run in p.runs:
                assert run.font.color.rgb == ink

    title = doc.styles["Title"]
    pPr = title.element.find(qn("w:pPr"))
    bottom = pPr.find(qn("w:pBdr")).find(qn("w:bottom"))
    assert bottom.get(qn("w:color")) == "D9D7CF"
    assert qn("w:themeColor") not in bottom.attrib


def test_cpp_fence_does_not_swallow_following_sections(tmp_path: Path) -> None:
    """```c++ 不能被当成普通文本；否则闭合围栏会被误判，后面的章节全被吞。"""
    md = (
        "## 1. 代码\n\n```c++\n#include <iostream>\nint main() {}\n```\n\n"
        "## 2. 后续\n\n正文。\n"
    )
    out = tmp_path / "cpp.docx"
    markdown_to_docx(md, out)

    from docx import Document

    doc = Document(out)
    text = "\n".join(p.text for p in doc.paragraphs)
    headings = [p.text for p in doc.paragraphs if p.style.name.startswith("Heading")]
    assert "#include <iostream>" in text and "int main() {}" in text
    assert "2. 后续" in headings
    assert "正文。" in text


def test_merge_to_docx_does_not_duplicate_level_one_heading(tmp_path: Path) -> None:
    """单集标题已经用 H1，正文开头自带的 H1 不应再出一个。"""
    md = "# 第一讲\n\n## 1. 内容\n\n正文。\n"
    out = merge_to_docx([("第一讲", md)], tmp_path / "merged.docx", course_title="测试课程")

    from docx import Document

    doc = Document(out)
    h1 = [p.text for p in doc.paragraphs if p.style.name == "Heading 1"]
    assert h1 == ["第一讲"]


def test_link_destination_with_parentheses_is_not_truncated(tmp_path: Path) -> None:
    md = "## 1. 链接\n\n参见 [Python](https://en.wikipedia.org/wiki/Python_(programming_language))。\n"
    out = tmp_path / "link.docx"
    markdown_to_docx(md, out)

    from docx import Document

    text = "\n".join(p.text for p in Document(out).paragraphs)
    assert "https://en.wikipedia.org/wiki/Python_(programming_language)" in text


_TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAPTGF2YzYzLjEuMTAyAP/bAEMACAQEBAQEBQUFBQUFBgYGBgYGBgYGBgYGBgcHBwgICAcHBwYGBwcICAgICQkJCAgICAkJCgoKDAwLCw4ODhERFP/EAEwAAQEAAAAAAAAAAAAAAAAAAAAGAQEBAAAAAAAAAAAAAAAAAAAGBxABAAAAAAAAAAAAAAAAAAAAABEBAAAAAAAAAAAAAAAAAAAAAP/AABEIABAAEAMBIgACEQADEQD/2gAMAwEAAhEDEQA/AIsATX9//9k="
)


def test_ffmpeg_jpeg_without_jfif_is_still_embedded(tmp_path: Path) -> None:
    """ffmpeg 的 JPEG 以 COM 段开头，python-docx 会拒收；导出层要补 JFIF。"""
    from transnote.export.docx import _image_blob

    # 去掉标准 JFIF APP0，只留 SOI + ffmpeg 的 COM 段 + 图像数据。
    bare = _TINY_JPEG[:2] + _TINY_JPEG[20:]
    path = tmp_path / "frames" / "bare.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(bare)
    assert _image_blob(path)[2:6] == b"\xff\xe0\x00\x10"
    assert b"JFIF" in _image_blob(path)[:12]

    md = "## 1. 图\n\n![画面](frames/bare.jpg)\n"
    out = tmp_path / "bare.docx"
    markdown_to_docx(md, out, base_dir=tmp_path)

    from docx import Document

    assert len(Document(out).inline_shapes) == 1


def test_latex_math_is_converted_to_readable_text(tmp_path: Path) -> None:
    md = (
        "## 1. 推广到 $k$ 类\n\n"
        "当 $n<r$ 时无解，组合数 $C(n,r)=\\frac{n!}{r!(n-r)!}$。\n\n"
        "$$P(n,r)=n(n-1)\\cdots(n-r+1)$$\n"
    )
    out = tmp_path / "math.docx"
    markdown_to_docx(md, out, base_dir=tmp_path)

    from docx import Document

    doc = Document(out)
    text = "\n".join(p.text for p in doc.paragraphs)
    headings = [p.text for p in doc.paragraphs if p.style.name.startswith("Heading")]
    assert any("推广到 k 类" in h for h in headings)
    assert "n<r" in text
    assert "C(n,r)" in text and "(n!)" in text
    assert "$" not in text and "\\frac" not in text and "\\cdots" not in text


def test_table_cells_keep_math_and_bold_formatting(tmp_path: Path) -> None:
    md = "| 公式 | 说明 |\n|---|---|\n| `$0,1$` | **加粗** |\n"
    out = tmp_path / "table-math.docx"
    markdown_to_docx(md, out, base_dir=tmp_path)

    from docx import Document

    cell = Document(out).tables[0].rows[1].cells
    assert cell[0].text == "0,1"
    assert cell[1].text == "加粗"
    assert cell[1].paragraphs[0].runs[0].bold is True


def test_table_cell_math_with_pipe_does_not_split_columns(tmp_path: Path) -> None:
    md = "| 公式 | 说明 |\n|---|---|\n| $|A|$ | 行列式 |\n"
    out = tmp_path / "table-pipe.docx"
    markdown_to_docx(md, out)

    from docx import Document

    table = Document(out).tables[0]
    assert len(table.rows) == 2
    assert len(table.rows[1].cells) == 2
    assert table.rows[1].cells[0].text == "|A|"


def test_multiline_display_math_does_not_become_list_or_quote(tmp_path: Path) -> None:
    md = (
        "## 公式\n\n$$\n\\begin{aligned}\n> a &= b \\\\\n- c &= d\n\\end{aligned}\n$$\n"
    )
    out = tmp_path / "display-math.docx"
    markdown_to_docx(md, out)
    from docx import Document

    doc = Document(out)
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "$$" not in text
    assert "a" in text and "c" in text
    assert not any(p.style.name in {"List Bullet", "Quote"} for p in doc.paragraphs)


def test_normal_inline_code_keeps_consolas(tmp_path: Path) -> None:
    md = "## 代码\n\n调用 `print(x)` 输出结果。\n"
    out = tmp_path / "inline-code.docx"
    markdown_to_docx(md, out)
    from docx import Document

    runs = [
        run for p in Document(out).paragraphs for run in p.runs
        if run.text == "print(x)"
    ]
    assert runs
    assert runs[0].font.name == "Consolas"


def test_math_inside_inline_code_does_not_export_as_symbols(tmp_path: Path) -> None:
    md = "## 公式\n\n计算机存储 `$0,1$` 串，成绩 `$10\\%$`。\n"
    out = tmp_path / "code-math.docx"
    markdown_to_docx(md, out, base_dir=tmp_path)

    from docx import Document

    text = "\n".join(p.text for p in Document(out).paragraphs)
    assert "0,1" in text and "10%" in text
    assert "$" not in text
    assert "\\%" not in text


def test_narrow_image_is_not_force_upscaled(tmp_path: Path) -> None:
    _tiny_png(tmp_path / "frames" / "narrow.png", width=32, height=32)
    md = "## 1. 图\n\n![窄图](frames/narrow.png)\n"
    out = tmp_path / "narrow.docx"
    markdown_to_docx(md, out, base_dir=tmp_path)

    from docx import Document
    from docx.shared import Inches

    doc = Document(out)
    assert len(doc.inline_shapes) == 1
    assert doc.inline_shapes[0].width < Inches(5.8)
