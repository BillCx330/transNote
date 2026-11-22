"""质检的确定性语法检查：代码块、f-string、JSON、LaTeX 配对。"""

from __future__ import annotations

from transnote.summarize.quality import analyze
from transnote.summarize.quality import _heading_text, _paragraphs


def test_python_syntax_and_missing_f_prefix_are_reported() -> None:
    md = """## 1. 🧪 代码

```python
print("总分={total}")
```

```python
def broken(:
    pass
```
"""
    report = analyze(md)
    joined = "；".join(report.warnings)
    assert "漏了 f 前缀" in joined
    assert "Python 代码无法解析" in joined
    assert report.structure.get("code_errors", 0) >= 2


def test_json_block_is_checked() -> None:
    md = """## 1. 🧪 JSON

```json
{"a": 1,}
```
"""
    report = analyze(md)
    assert any("JSON 代码块无法解析" in w for w in report.warnings)


def test_latex_environment_and_left_right_are_checked() -> None:
    md = """## 1. 🧮 公式

$$
\\begin{aligned}
x = \\left( 1 + 2
\\begin{cases}
y
\\end{aligned}
$$
"""
    report = analyze(md)
    joined = "；".join(report.warnings)
    assert "LaTeX 环境不配对" in joined
    assert "\\left/\\right 不配对" in joined


def test_visual_ocr_fragments_skip_syntax_check() -> None:
    """画面摘录经常从屏幕中间截半句代码，不能因此报一堆假错误。"""
    md = """## 1. 🖼 画面摘录

```python
    ("S005", "周锐", 95, 96, 89),
```
"""
    report = analyze(md)
    assert not any("Python 代码无法解析" in w for w in report.warnings)
    assert report.structure.get("code_blocks") == 1


def test_math_note_with_bare_notation_is_flagged() -> None:
    md = """## 1. 🧮 转置

若 A=(a_ij)，则 A^T=(a_ji)，且 |A^T|=|A|。
"""
    report = analyze(md, content_type="math")
    assert any("LaTeX 定界符" in w for w in report.warnings)
    assert report.structure.get("math_format_errors") == 1


def test_math_note_with_latex_is_clean() -> None:
    md = """## 1. 🧮 转置

若 $A=(a_{ij})$，则 $A^{T}=(a_{ji})$，且 $|A^{T}|=|A|$。
"""
    report = analyze(md, content_type="math")
    assert not any("LaTeX 定界符" in w for w in report.warnings)


def test_clean_note_has_no_syntax_warnings() -> None:
    md = """## 1. 🧪 正常代码

```python
total = 1 + 2
print(f"总和={total}")
```

```json
{"a": 1}
```

$$
\\begin{aligned}
x &= 1 \\\\
\\end{aligned}
$$
"""
    report = analyze(md)
    assert not any("代码" in w or "LaTeX" in w for w in report.warnings)


def test_numbered_paragraphs_beyond_five_are_skipped() -> None:
    """覆盖段落不应把 6. 以后的有序列表当成正文。"""
    text = "6. 这是一个足够长的编号段落，用来确认列表项不会被算进正文覆盖率统计。"
    assert _paragraphs(text) == []


def test_heading_number_strip_does_not_eat_decimals() -> None:
    assert _heading_text("## 3.14 与圆周率") == "3.14 与圆周率"
    assert _heading_text("## 3. 标题") == "标题"
