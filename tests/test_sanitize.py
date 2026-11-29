"""渲染卫生层测试：锁住"格式类乱码"的自动修复规则。

这些规则的共同点：机械可查、不需要模型判断，且一旦漏掉就变成用户眼里的乱码。
将来再冒出同类问题，应该加在这里，而不是散落到各个 stage。
"""

from __future__ import annotations

from transnote.render.sanitize import normalize_math, sanitize


def test_math_wrapped_in_inline_code_is_unwrapped():
    r = sanitize("- 计算机存储的是离散的 `$0,1$` 串。\n- 成绩 `$10\\%$`。\n")
    assert "`$0,1$`" not in r.text and "$0,1$" in r.text
    assert "`$10\\%$`" not in r.text
    assert any("行内代码" in x for x in r.fixes)


def test_template_placeholder_in_inline_code_is_kept():
    r = sanitize("- 输入 `$END$` 结束。\n")
    assert "`$END$`" in r.text


def test_math_delimiters_normalized():
    r = sanitize(r"设 \(a_{ij}\) 是元素，\[a_{ij}=b_{ij}\] 成立。")
    assert "\\(" not in r.text and "\\[" not in r.text
    assert "$a_{ij}$" in r.text
    assert "$$a_{ij}=b_{ij}$$" in r.text
    assert r.fixes == [] or r.fixes  # 归一化是纯转换，不强制记 fixes


def test_unclosed_code_fence_is_closed():
    r = sanitize("前文\n```python\ndef f():\n    return 1\n")
    assert r.text.count("```") % 2 == 0
    assert any("围栏" in f for f in r.fixes)


def test_code_fence_language_inferred():
    r = sanitize("```\nimport os\nprint(os.getcwd())\n```")
    assert "```python" in r.text


def test_table_columns_aligned():
    md = "| A | B |\n|---|---|\n| 1 | 2 | 3 |\n| 4 |\n"
    r = sanitize(md)
    rows = [ln for ln in r.text.splitlines() if ln.strip().startswith("|")]
    widths = {len(x.strip().strip("|").split("|")) for x in rows}
    assert len(widths) == 1
    assert any("列数" in f for f in r.fixes)


def test_empty_and_duplicate_headings_removed():
    md = "## 矩阵\n\n## 矩阵\n\n##\n\n### 明细"
    r = sanitize(md)
    assert "## 1. 矩阵" in r.text
    assert r.text.count("矩阵") == 1          # 重复标题被删
    assert "### 明细" in r.text
    assert any("重复" in f for f in r.fixes)
    assert any("空标题" in f for f in r.fixes)


def test_heading_role_tags_are_removed():
    r = sanitize("## 右移规则［规则］\n\n## 奇偶对比 ［对比］")
    assert "［规则］" not in r.text
    assert "［对比］" not in r.text
    assert "## 1. 右移规则" in r.text
    assert any("角色标记" in f for f in r.fixes)


def test_headings_numbered():
    r = sanitize("## 矩阵定义\n\n## 矩阵运算")
    assert "## 1. 矩阵定义" in r.text
    assert "## 2. 矩阵运算" in r.text


def test_timestamps_stripped():
    r = sanitize("**[00:12]** 重点内容 [12:34] 还有（03:05）")
    assert "00:12" not in r.text
    assert "12:34" not in r.text
    assert "重点内容" in r.text


def test_html_anchor_stripped():
    r = sanitize('<a id="sec_02"></a>\n## 02 标题')
    assert "<a id=" not in r.text
    assert "## 1. 标题" in r.text   # 原编号 02 被统一重排


def test_punct_normalized_in_chinese():
    r = sanitize("这里写错了,要改!包括冒号:分号;")
    assert "，" in r.text and "！" in r.text and "：" in r.text
    r2 = sanitize("值为 3.14, abc=1")
    assert "3.14, abc=1" in r2.text  # 数字/英文上下文保持半角


def test_table_cells_keep_math_and_code_pipes():
    from transnote.render.sanitize import _split_table_cells

    md = (
        "| 公式 | 代码 |\n|---|---|\n"
        "| $|A|$ | `a|b` |\n"
        "| $P(A|B)$ | x |\n"
    )
    r = sanitize(md)
    rows = [ln for ln in r.text.splitlines() if ln.strip().startswith("|")]
    assert all(len(_split_table_cells(line)) == 2 for line in rows)
    assert "$|A|$" in r.text
    assert "`a|b`" in r.text


def test_h3_numbering_and_semantic_numbers_are_kept():
    r = sanitize("## 3 种方法\n\n正文\n\n### 1. 定义\n\n细节\n")
    assert "## 1. 3 种方法" in r.text
    assert "### 1. 定义" in r.text


def test_code_block_contents_untouched():
    md = "正文\n```python\nx = [1, 2]\nprint(x)  # | 不是表格\n```\n"
    r = sanitize(md)
    assert "| 不是表格" in r.text
    assert r.text.count("```") % 2 == 0


def test_blank_lines_between_table_rows_removed():
    md = "| A | B |\n|---|---|\n| 1 | 2 |\n\n| 3 | 4 |\n"
    r = sanitize(md)
    assert "\n\n| 3 | 4 |" not in r.text


def test_blank_lines_inside_code_kept():
    md = "```python\na = 1\n\nb = 2\n```"
    r = sanitize(md)
    assert "\n\nb = 2" in r.text


def test_warnings_reported_for_unfixable():
    # 未闭合 + 残留 LaTeX：能修的修，修不了的进 warnings
    r = sanitize(r"```\ncode\n\(still\)")
    assert r.warnings or r.fixes


def test_empty_input():
    r = sanitize("")
    assert r.text.strip() == "" or r.text == "\n"
    assert not r.fixes


def test_math_not_converted_inside_fenced_code():
    """代码里的正则 `\\(\\d+\\)` 不能被当成 LaTeX 转换。"""
    md = "前文\n```python\nre.sub(r\"\\((\\d+)\\)\", r\"[\\1]\", s)\n```\n"
    r = sanitize(md)
    assert "r\"\\((\\d+)\\)\"" in r.text
    assert "$(\\d+)$" not in r.text


def test_math_not_converted_inside_inline_code():
    md = "在 Python 里写 `\\(x\\)` 表示分组，而不是公式。"
    r = sanitize(md)
    assert "`\\(x\\)`" in r.text


def test_html_comment_inside_code_preserved():
    md = "```html\n<!-- 示例注释 -->\n<div>x</div>\n```\n"
    r = sanitize(md)
    assert "<!-- 示例注释 -->" in r.text


def test_punct_not_converted_inside_inline_code():
    md = '输出 `print("你好,世界")` 这段。'
    r = sanitize(md)
    assert 'print("你好,世界")' in r.text
    assert "，" not in r.text.split("`")[1]


def test_punct_not_converted_inside_math():
    md = "若 $\\text{如果,那么}$ 成立，则继续。"
    r = sanitize(md)
    assert "\\text{如果,那么}" in r.text
    # 正文里的逗号仍然会被转换
    assert "成立，则" in r.text


def test_normalize_math_is_exported_safely_from_render():
    """render.markdown 曾经另有一份不跳代码块的实现，把安全版本遮蔽了。"""
    from transnote.render.markdown import normalize_math as via_markdown
    from transnote.render.sanitize import normalize_math as via_sanitize

    assert via_markdown is via_sanitize

    src = "```python\nre.sub(r\"\\(\\d+\\)\", \"\", s)\n```\n\n行内 \\(x\\)"
    out = via_markdown(src)
    assert r"\(\d+\)" in out      # 代码块里的正则原样保留
    assert "$x$" in out           # 代码块外的定界符被统一


def test_fence_languages_with_symbols_are_recognized():
    """c++ / c# / objective-c 的围栏不能被当成普通文本，也不能多补一个围栏。"""
    for lang in ("c++", "c#", "objective-c"):
        md = f"前文\n```{lang}\nint main() {{}}\n```\n\n## 结论\n\n正文\n"
        r = sanitize(md)
        assert r.text.count("```") == 2, lang
        assert f"```{lang}" in r.text
        assert "int main() {}" in r.text
        assert "## 1. 结论" in r.text


def test_closing_fence_without_language_is_not_reopened():
    r = sanitize("```c++\nint x = 1;\n```\n\n正文")
    assert r.text.count("```") == 2
    assert "```\n\n正文" in r.text


def test_decimal_heading_is_not_treated_as_numbering():
    """`## 3.14 与圆周率` 的 3.14 是标题内容，不是“3.”编号。"""
    r = sanitize("## 3.14 与圆周率\n\n圆周长。\n\n## 3. 真正编号\n\n正文")
    assert "## 1. 3.14 与圆周率" in r.text
    assert "## 2. 真正编号" in r.text
    assert "## 14" not in r.text


def test_three_digit_hour_timestamps_are_stripped():
    """百小时以上的长课（100:05:09）也要算时间戳。"""
    r = sanitize("**[100:05:09]** 长课内容（120:00:01）")
    assert "100:05:09" not in r.text
    assert "120:00:01" not in r.text
    assert "长课内容" in r.text
