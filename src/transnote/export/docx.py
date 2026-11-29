"""Markdown → docx：把 notes/ 里的成品导成可直接分发的 Word。

不追求 100% Markdown 兼容，只覆盖笔记实际会用到的语法：
标题、段落、粗斜体、行内代码、围栏代码、列表、表格、引用、分隔线、图片。
公式保持 LaTeX 原文（python-docx 没有原生公式支持），避免渲染成乱码。
"""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from ..render.latex_text import protect_math, render_math_text, restore_math
from ..render.sanitize import FENCE_RE, _looks_like_math_code

# 链接目标允许一层成对括号（维基链接等）；原来 [^)]+ 会在第一个 ) 截断。
_LINK_TARGET = r"\(((?:[^()]|\([^()]*\))+)\)"
_IMAGE = re.compile(r"!\[([^\]]*)\]" + _LINK_TARGET)
_LINK = re.compile(r"\[([^\]]+)\]" + _LINK_TARGET)
_INLINE = re.compile(
    r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*"
    r"|!\[[^\]]*\]\((?:[^()]|\([^()]*\))+\)"
    r"|\[[^\]]+\]\((?:[^()]|\([^()]*\))+\))"
)
_FENCE = FENCE_RE
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")
_HEADING_RGB = (0x1C, 0x1C, 0x1E)


def _require_docx():
    try:
        import docx  # noqa: F401
        from docx import Document
        return Document
    except ImportError as e:  # pragma: no cover - 环境相关
        raise RuntimeError(
            "缺少 python-docx：请运行 pip install -e '.[docx]' 或 pip install python-docx"
        ) from e


def _neutralize_heading_styles(doc) -> None:
    """Word 内置标题默认是蓝色 Accent 主题色，和讲义的黑白正文不搭。

    这里统一改成接近正文的墨色；课程 Title 的底边保留，但改为中性灰，
    不使用页面强调色，避免导出后在 Word 里出现不合时宜的彩色标题。
    """
    from docx.oxml.ns import qn
    from docx.shared import RGBColor

    ink = RGBColor(*_HEADING_RGB)
    for name in ("Title", "Heading 1", "Heading 2", "Heading 3", "Heading 4"):
        try:
            style = doc.styles[name]
        except KeyError:
            continue
        style.font.color.rgb = ink
        rPr = style.element.find(qn("w:rPr"))
        color = rPr.find(qn("w:color")) if rPr is not None else None
        if color is not None:
            for attr in ("w:themeColor", "w:themeTint", "w:themeShade"):
                color.attrib.pop(qn(attr), None)
        if name == "Title":
            pPr = style.element.find(qn("w:pPr"))
            pBdr = pPr.find(qn("w:pBdr")) if pPr is not None else None
            if pBdr is not None:
                for bottom in pBdr.findall(qn("w:bottom")):
                    bottom.set(qn("w:color"), "D9D7CF")
                    for attr in ("w:themeColor", "w:themeTint", "w:themeShade"):
                        bottom.attrib.pop(qn(attr), None)
    # 标题的字符链接样式也去掉蓝色主题色，用户手工套用标题样式时仍保持中性。
    for name in ("Title Char", "Heading 1 Char", "Heading 2 Char", "Heading 3 Char", "Heading 4 Char"):
        try:
            style = doc.styles[name]
        except KeyError:
            continue
        style.font.color.rgb = ink
        rPr = style.element.find(qn("w:rPr"))
        color = rPr.find(qn("w:color")) if rPr is not None else None
        if color is not None:
            for attr in ("w:themeColor", "w:themeTint", "w:themeShade"):
                color.attrib.pop(qn(attr), None)


def _add_heading(doc, text: str, level: int):
    from docx.shared import RGBColor

    # 标题里也可能有 `$k$`、行内代码或链接；不能只走 render_math_text，
    # 否则 `![画面](...)` 这类字符会原样露出来。level=0 是整课标题。
    style = "Title" if level <= 0 else f"Heading {min(4, level)}"
    p = doc.add_paragraph(style=style)
    _add_inline(p, text)
    for run in p.runs:
        run.font.color.rgb = RGBColor(*_HEADING_RGB)
    return p


def _set_cell_text(
    cell, text: str, bold: bool = False, base_dir: Path | None = None
) -> None:
    p = cell.paragraphs[0]
    for run in list(p.runs):
        run._element.getparent().remove(run._element)
    _add_inline(p, text, base_dir)
    if bold:
        for run in p.runs:
            run.bold = True


_JFIF = bytes.fromhex("FFE000104A46494600010100000100010000")


def _image_blob(path: Path) -> bytes:
    """读图片；给 ffmpeg 的裸 JPEG 补一个 JFIF 头。

    ffmpeg 默认不写 JFIF/Exif，而是以 COM 段开头。浏览器无所谓，但
    python-docx 的图片识别器会直接报 UnrecognizedImageError，导致整份
    docx 的截图都变成“[图片：...]”占位符。
    """
    data = path.read_bytes()
    try:
        from docx.image.image import Image as ImageInfo

        # 已能被 python-docx 识别的 JPEG（含 EXIF/ICC）不要改字节，
        # 避免补入的 JFIF DPI 与原 EXIF 分辨率冲突。
        ImageInfo.from_blob(data)
        return data
    except Exception:
        pass
    # ffmpeg 的裸 JPEG 以 COM 段开头，补 APP0 才能被 python-docx 识别。
    if data[:2] == b"\xff\xd8" and data[2:4] not in (b"\xff\xe0", b"\xff\xe1"):
        data = data[:2] + _JFIF + data[2:]
    return data


def _picture_width(path: Path, data: bytes | None = None):
    """图片显示宽度：最宽 5.8 英寸，但不把窄图强行放大。"""
    from docx.shared import Inches

    try:
        from docx.image.image import Image as ImageInfo

        info = ImageInfo.from_blob(data if data is not None else _image_blob(path))
        # python-docx 的 width 已经是 EMU（按图片 DPI 换算过），不是像素。
        natural = info.width / 914400
        return Inches(min(5.8, max(1.0, natural)))
    except Exception:
        return Inches(5.8)


def _add_inline(paragraph, text: str, base_dir: Path | None = None) -> None:
    protected, math_store = protect_math(text)
    for raw_part in _INLINE.split(protected):
        part = restore_math(raw_part, math_store)
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            paragraph.add_run(render_math_text(part[2:-2])).bold = True
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            code = part[1:-1]
            if _looks_like_math_code(code):
                paragraph.add_run(render_math_text(code))
            else:
                run = paragraph.add_run(code)
                run.font.name = "Consolas"
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            paragraph.add_run(render_math_text(part[1:-1])).italic = True
        elif part.startswith("!["):
            m = _IMAGE.match(part)
            if m:
                img = (base_dir / m.group(2)) if base_dir else None
                if img and img.is_file():
                    try:
                        data = _image_blob(img)
                        paragraph.add_run().add_picture(
                            BytesIO(data), width=_picture_width(img, data)
                        )
                    except Exception:
                        paragraph.add_run(f"[图片：{m.group(1)}]").italic = True
                else:
                    paragraph.add_run(f"[图片：{m.group(1) or m.group(2)}]").italic = True
        elif part.startswith("["):
            m = _LINK.match(part)
            if m:
                paragraph.add_run(render_math_text(m.group(1)))
                url = m.group(2)
                if not url.startswith("#") and url != m.group(1):
                    paragraph.add_run(f"（{url}）")
        else:
            paragraph.add_run(render_math_text(part))


def _shade(paragraph, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    pPr = paragraph._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), fill)
    pPr.append(shd)


def _bottom_border(paragraph) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:color"), "D9D7CF")
    pBdr.append(bottom)
    pPr.append(pBdr)


def markdown_to_docx(md: str, out: Path, *, document=None, base_dir: Path | None = None):
    """把一篇 Markdown 追加到 docx。返回 Document（便于多篇合并）。"""
    Document = _require_docx()
    from docx.shared import Pt

    doc = document or Document()

    # 统一正文样式：中文优先，行距 1.5
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal.font.size = Pt(10.5)
    _neutralize_heading_styles(doc)
    try:
        from docx.oxml.ns import qn

        normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    except Exception:
        pass

    lines = md.split("\n")
    if lines and lines[0].strip() == "---":  # 跳过 frontmatter
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                lines = lines[i + 1 :]
                break

    i = 0
    para: list[str] = []

    def flush() -> None:
        nonlocal para
        if not para:
            return
        text = " ".join(x.strip() for x in para).strip()
        para = []
        if not text:
            return
        p = doc.add_paragraph()
        p.paragraph_format.line_spacing = 1.5
        p.paragraph_format.space_after = None
        _add_inline(p, text, base_dir)

    while i < len(lines):
        line = lines[i].rstrip()
        stripped = line.strip()

        if not stripped:
            flush()
            i += 1
            continue

        m = _FENCE.match(line)
        if m:
            flush()
            i += 1
            code: list[str] = []
            while i < len(lines) and not _FENCE.match(lines[i]):
                code.append(lines[i])
                i += 1
            i += 1
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = None
            p.paragraph_format.line_spacing = 1.0
            _shade(p, "F4F4F1")
            run = p.add_run("\n".join(code))
            run.font.name = "Consolas"
            continue

        # 多行块级公式：内部行可能以 > / - / * / | 开头，不能交给后面的
        # 引用/列表/表格分支拆碎。
        if stripped.startswith("$$") and stripped.count("$$") == 1:
            flush()
            block = [line]
            i += 1
            while i < len(lines):
                block.append(lines[i])
                if "$$" in lines[i]:
                    i += 1
                    break
                i += 1
            content = "\n".join(block).replace("$$", "").strip("\n")
            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.2
            for j, ln in enumerate(content.splitlines()):
                if j:
                    p.add_run().add_break()
                p.add_run(render_math_text(ln))
            continue

        m = _HEADING.match(stripped)
        if m:
            flush()
            level = min(4, len(m.group(1)))
            _add_heading(doc, m.group(2).strip(), level=level)
            i += 1
            continue

        if stripped.startswith(">"):
            flush()
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = None
            p.paragraph_format.line_spacing = 1.4
            _add_inline(p, stripped.lstrip("> ").strip(), base_dir)
            for r in p.runs:
                r.italic = True
            i += 1
            continue

        if re.fullmatch(r"[-*_]{3,}", stripped):
            flush()
            p = doc.add_paragraph()
            _bottom_border(p)
            i += 1
            continue

        if stripped.startswith("|"):
            flush()
            block: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                block.append(lines[i].strip())
                i += 1
            rows = []
            for row in block:
                if _TABLE_SEP.match(row):
                    continue
                protected, math_store = protect_math(row)
                cells = [
                    restore_math(c, math_store).strip()
                    for c in protected.strip("|").split("|")
                ]
                rows.append(cells)
            if rows:
                ncol = max(len(r) for r in rows)
                table = doc.add_table(rows=0, cols=ncol)
                table.style = "Table Grid"
                for ri, row in enumerate(rows):
                    cells = table.add_row().cells
                    for ci in range(ncol):
                        _set_cell_text(
                            cells[ci],
                            row[ci] if ci < len(row) else "",
                            bold=ri == 0,
                            base_dir=base_dir,
                        )
            continue

        if re.match(r"^\s*[-*+]\s+", line) or re.match(r"^\s*\d+[.、]\s+", line):
            flush()
            ordered = bool(re.match(r"^\s*\d+[.、]\s+", line))
            text = re.sub(r"^\s*(?:[-*+]|\d+[.、])\s+", "", line)
            p = doc.add_paragraph(style="List Number" if ordered else "List Bullet")
            _add_inline(p, text, base_dir)
            i += 1
            continue

        para.append(line)
        i += 1

    flush()
    if document is None and out.suffix.lower() == ".docx":
        doc.save(out)
    return doc


def _strip_leading_h1(md: str) -> str:
    """合并导出时去掉正文开头的一级标题，避免和单集标题重复成两个 H1。"""
    lines = md.split("\n")
    start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                start = i + 1
                break
    while start < len(lines) and not lines[start].strip():
        start += 1
    if start < len(lines) and re.match(r"^#\s+", lines[start]):
        del lines[start]
    return "\n".join(lines)


def merge_to_docx(items: list[tuple[str, str]], out: Path, *, course_title: str = "") -> Path:
    """把一个课程的多个单集合成一份 docx，单集之间分页。"""
    Document = _require_docx()
    doc = Document()
    _neutralize_heading_styles(doc)
    if course_title:
        _add_heading(doc, course_title, level=0)
    for n, item in enumerate(items):
        # 单集标题以前被丢掉了：合并后的 docx 只有分页符，翻到中间不知道是哪一讲
        title, md, *rest = item
        base = rest[0] if rest else None
        if n:
            doc.add_page_break()
        if title:
            _add_heading(doc, str(title), level=1)
            md = _strip_leading_h1(md)
        markdown_to_docx(md, out, document=doc, base_dir=base)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(out)
    return out
