"""docx 的 LaTeX→Unicode 边界：不能改变数学含义。"""

from __future__ import annotations

from transnote.render.latex_text import latex_to_text, render_math_text


def test_high_order_root_is_not_downgraded_to_square_root():
    assert "∛(8)" in latex_to_text(r"$\sqrt[3]{8}$")


def test_textcolor_keeps_the_content_group():
    out = latex_to_text(r"$\textcolor{red}{x+y}$")
    assert "x+y" in out
    assert "{" not in out and "}" not in out


def test_mathcal_is_script_not_blackboard_bold():
    out = latex_to_text(r"$\mathcal{P}$")
    assert "𝒫" in out
    assert "ℙ" not in out


def test_braces_and_matrix_delimiters_are_preserved():
    assert "a+b（n）" in latex_to_text(r"$\overbrace{a+b}^{n}$")
    matrix = latex_to_text(r"$\begin{pmatrix}1&2\\3&4\end{pmatrix}$")
    assert matrix.startswith("(") and matrix.endswith(")")
    assert "1 2" in matrix and "3 4" in matrix


def test_nested_scripts_and_common_subscripts():
    nested = latex_to_text(r"$e^{x^{2}}$")
    assert "{" not in nested and "}" not in nested
    assert "Aᵀ" in latex_to_text(r"$A^T$")
    assert "aᵢ" in latex_to_text(r"$a_i$")


def test_commands_without_braces_keep_their_argument():
    assert "(1)/(2)" in latex_to_text(r"$\frac12$")
    assert "√(x)" in latex_to_text(r"$\sqrt x$")


def test_common_math_wrappers_are_readable():
    assert "x" in latex_to_text(r"$\bm{x}$")
    assert "θ" in latex_to_text(r"$\boldsymbol{\theta}$")
    assert "ℝ" in latex_to_text(r"$\mathbb R$")
    assert latex_to_text(r"$\tag{1}x$") == "x"
    assert latex_to_text(r"$\tag*{1}x$") == "x"


def test_overset_multi_char_mark_stays_grouped():
    assert latex_to_text(r"$\overset{def}{=}$") == "=^(def)"
    assert latex_to_text(r"$\underset{x\to 0}{\lim}$").replace(" ", "") == "lim_(x→0)"


def test_empty_function_parentheses_are_kept():
    assert "f()" in latex_to_text(r"$f()$")


def test_currency_prices_are_not_treated_as_math():
    text = "从 $10 到 $20，价格另算。"
    assert render_math_text(text) == text
