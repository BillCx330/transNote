"""把笔记里的 LaTeX 公式转成可读的 Unicode 纯文本。

docx 没有原生公式支持；直接把 `$...$` 和 `\\frac` 原样塞进 Word，读者看到
的会是满屏反斜杠和花括号。这里做一个刻意的“够用就好”转换：常见符号、
上下标、分式、根号、cases 转成 Unicode/括号形式；代码块和普通正文不经过
这里，避免误伤 Windows 路径或代码里的反斜杠。
"""

from __future__ import annotations

import re

_GREEK = {
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ε",
    "varepsilon": "ε",
    "zeta": "ζ",
    "eta": "η",
    "theta": "θ",
    "vartheta": "ϑ",
    "iota": "ι",
    "kappa": "κ",
    "lambda": "λ",
    "mu": "μ",
    "nu": "ν",
    "xi": "ξ",
    "pi": "π",
    "varpi": "ϖ",
    "rho": "ρ",
    "sigma": "σ",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "φ",
    "varphi": "φ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Upsilon": "Υ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
}

_SYMBOLS = {
    "times": "×",
    "div": "÷",
    "pm": "±",
    "mp": "∓",
    "cdot": "·",
    "ast": "∗",
    "le": "≤",
    "leq": "≤",
    "ge": "≥",
    "geq": "≥",
    "ne": "≠",
    "neq": "≠",
    "approx": "≈",
    "equiv": "≡",
    "sim": "∼",
    "simeq": "≃",
    "propto": "∝",
    "in": "∈",
    "notin": "∉",
    "ni": "∋",
    "subset": "⊂",
    "subseteq": "⊆",
    "supset": "⊃",
    "supseteq": "⊇",
    "cup": "∪",
    "cap": "∩",
    "setminus": "∖",
    "emptyset": "∅",
    "varnothing": "∅",
    "forall": "∀",
    "exists": "∃",
    "neg": "¬",
    "land": "∧",
    "wedge": "∧",
    "lor": "∨",
    "vee": "∨",
    "implies": "⇒",
    "Longrightarrow": "⇒",
    "iff": "⇔",
    "Leftrightarrow": "⇔",
    "rightarrow": "→",
    "to": "→",
    "longrightarrow": "→",
    "leftarrow": "←",
    "gets": "←",
    "leftrightarrow": "↔",
    "mapsto": "↦",
    "uparrow": "↑",
    "downarrow": "↓",
    "sum": "∑",
    "prod": "∏",
    "int": "∫",
    "iint": "∬",
    "iiint": "∭",
    "oint": "∮",
    "partial": "∂",
    "nabla": "∇",
    "infty": "∞",
    "angle": "∠",
    "perp": "⊥",
    "parallel": "∥",
    "cong": "≅",
    "circ": "∘",
    "dots": "…",
    "cdots": "…",
    "ldots": "…",
    "vdots": "⋮",
    "ddots": "⋱",
    "quad": " ",
    "qquad": "  ",
    "mid": "|",
    "vert": "|",
    "Vert": "‖",
    "lVert": "‖",
    "rVert": "‖",
    "langle": "⟨",
    "rangle": "⟩",
    "lfloor": "⌊",
    "rfloor": "⌋",
    "lceil": "⌈",
    "rceil": "⌉",
    "star": "⋆",
    "bullet": "•",
    "oplus": "⊕",
    "otimes": "⊗",
    "therefore": "∴",
    "because": "∵",
    "square": "□",
    "Box": "□",
}

_BLACKBOARD = {
    "R": "ℝ",
    "N": "ℕ",
    "Z": "ℤ",
    "Q": "ℚ",
    "C": "ℂ",
    "P": "ℙ",
    "F": "𝔽",
    "H": "ℍ",
    "E": "𝔼",
    "I": "𝕀",
    "S": "𝕊",
}

_CAL = {
    char: script
    for char, script in zip(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵",
        strict=False,
    )
}

_SUPER = str.maketrans(
    "0123456789+-=()niTtkmprsv",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱᵀᵗᵏᵐᵖʳˢᵛ",
)
_SUB = str.maketrans(
    "0123456789+-=()ijknmxtprsv",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ᵢⱼₖₙₘₓₜₚᵣₛᵥ",
)

_MATH_SPAN = re.compile(
    r"\$\$[\s\S]+?\$\$"
    r"|\\\[[\s\S]+?\\\]"
    r"|\\\([\s\S]+?\\\)"
    r"|(?<!\\)\$(?!\$)[^$\n]+?(?<!\\)\$(?!\d)"
)


def _strip_delimiters(text: str) -> str:
    t = text.strip()
    for left, right in (("$$", "$$"), ("\\[", "\\]"), ("\\(", "\\)"), ("$", "$")):
        if t.startswith(left) and t.endswith(right) and len(t) >= len(left) + len(right):
            return t[len(left) : -len(right)]
    return t


def _read_group(text: str, start: int) -> tuple[str, int]:
    """从 start 的 `{` 开始读一个平衡花括号组，返回 (内容, 结束位置)。"""
    if start >= len(text) or text[start] != "{":
        return "", start
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1 : i], i + 1
    return text[start + 1 :], len(text)


def _read_arg(text: str, start: int) -> tuple[str, int]:
    """读命令参数：支持 `{...}`、单个字符和 `\\alpha` 这类无花括号写法。"""
    while start < len(text) and text[start].isspace():
        start += 1
    if start >= len(text):
        return "", start
    if text[start] == "{":
        return _read_group(text, start)
    if text[start] == "\\":
        j = start + 1
        if j < len(text) and text[j].isalpha():
            while j < len(text) and text[j].isalpha():
                j += 1
        else:
            j = min(len(text), j + 1)
        return text[start:j], j
    return text[start], start + 1


def _script(value: str, table: dict[int, str], marker: str) -> str:
    value = value.strip()
    if value and all(ord(ch) in table for ch in value):
        return value.translate(table)
    return f"{marker}({value})" if value else ""


def _convert_commands(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            i += 1
            continue
        if text[i + 1] == "\\":
            # 行内换行/ cases 分行：用分号比保留两个反斜杠可读。
            out.append("；")
            i += 2
            continue
        j = i + 1
        if text[j].isalpha():
            while j < n and (text[j].isalpha() or text[j] == "*"):
                j += 1
            name = text[i + 1 : j]
        else:
            name = text[j]
            j += 1

        # 显式文本模式：保留中文/标点，内部只做轻量转换。
        if name in {"text", "mathrm", "mathbf", "textit", "textbf", "operatorname", "mbox"}:
            if j < n and text[j] == "{":
                inner, j = _read_group(text, j)
                out.append(_convert_commands(inner))
            i = j
            continue
        if name in {"bm", "boldsymbol"}:
            inner, j = _read_arg(text, j)
            out.append(_convert_commands(inner))
            i = j
            continue
        if name in {
            "displaystyle",
            "textstyle",
            "scriptstyle",
            "limits",
            "nolimits",
            "nonumber",
            "notag",
        }:
            i = j
            continue
        if name in {"tag", "tag*"}:
            _arg, j = _read_arg(text, j)
            i = j
            continue
        if name in {"overset", "underset", "stackrel"}:
            top, j = _read_arg(text, j)
            base, j = _read_arg(text, j)
            body = _convert_commands(base)
            mark = _convert_commands(top)
            marker = "underset" if name == "underset" else "overset"
            out.append(f"{body}_{{{mark}}}" if marker == "underset" else f"{body}^{{{mark}}}")
            i = j
            continue
        if name in {"mathbb", "mathcal"}:
            inner, j = _read_arg(text, j)
            if inner:
                table = _BLACKBOARD if name == "mathbb" else _CAL
                mapped = "".join(table.get(c, c) for c in inner.strip())
                out.append(mapped)
            i = j
            continue
        if name in {"frac", "dfrac", "tfrac"}:
            a, j = _read_arg(text, j)
            b, j = _read_arg(text, j)
            if a or b:
                out.append(f"({_convert_commands(a)})/({_convert_commands(b)})")
            i = j
            continue
        if name == "binom":
            a, j = _read_arg(text, j)
            b, j = _read_arg(text, j)
            if a or b:
                out.append(f"C({_convert_commands(a)},{_convert_commands(b)})")
            i = j
            continue
        if name in {"sqrt"}:
            index = ""
            if j < n and text[j] == "[":
                close = text.find("]", j + 1)
                if close != -1:
                    index = text[j + 1 : close].strip()
                    j = close + 1
            inner, j = _read_arg(text, j)
            if inner:
                body = _convert_commands(inner)
                if index == "3":
                    out.append(f"∛({body})")
                elif index:
                    out.append(f"root({index}, {body})")
                else:
                    out.append(f"√({body})")
            i = j
            continue
        if name in {"overline", "bar", "hat", "vec", "dot", "ddot", "tilde", "widehat", "widetilde"}:
            if j < n and text[j] == "{":
                inner, j = _read_group(text, j)
                body = _convert_commands(inner)
                mark = {
                    "overline": "\u0305",
                    "bar": "\u0304",
                    "hat": "\u0302",
                    "widehat": "\u0302",
                    "vec": "\u20d7",
                    "dot": "\u0307",
                    "ddot": "\u0308",
                    "tilde": "\u0303",
                    "widetilde": "\u0303",
                }[name]
                out.append(body + mark)
            i = j
            continue
        if name in {"underbrace", "overbrace"}:
            if j < n and text[j] == "{":
                inner, j = _read_group(text, j)
                body = _convert_commands(inner)
                label = ""
                if j < n and text[j] in {"_", "^"} and j + 1 < n and text[j + 1] == "{":
                    label, j = _read_group(text, j + 1)
                out.append(body + (f"（{_convert_commands(label)}）" if label else ""))
            i = j
            continue
        if name in {"begin", "end"}:
            if j < n and text[j] == "{":
                kind, j = _read_group(text, j)
                kind = kind.strip()
                delimiters = {
                    "pmatrix": ("(", ")"),
                    "bmatrix": ("[", "]"),
                    "vmatrix": ("|", "|"),
                    "Vmatrix": ("‖", "‖"),
                }
                if kind in delimiters:
                    out.append(delimiters[kind][0 if name == "begin" else 1])
            i = j
            continue
        if name in {"left", "right", "middle", "big", "Big", "bigg", "Bigg"}:
            i = j
            continue
        if name in {"color", "textcolor"}:
            if j < n and text[j] == "{":
                _color, j = _read_group(text, j)
            if name == "textcolor" and j < n and text[j] == "{":
                inner, j = _read_group(text, j)
                out.append(_convert_commands(inner))
            i = j
            continue
        if name in {"pmod"}:
            if j < n and text[j] == "{":
                inner, j = _read_group(text, j)
                out.append(f" (mod {_convert_commands(inner)})")
            i = j
            continue
        if name in {",", ";", ":", "!", " "}:
            out.append(" " if name in {";", ":", " "} else "")
            i = j
            continue
        if name in {"%", "_", "&", "#", "{", "}"}:
            out.append(name)
            i = j
            continue
        if name in _GREEK:
            out.append(_GREEK[name])
        elif name in _SYMBOLS:
            out.append(_SYMBOLS[name])
        else:
            # 未知命令不要留下反斜杠；保留命令名至少还能读。
            out.append(name)
        i = j
    return "".join(out)


def latex_to_text(text: str) -> str:
    """把一段 LaTeX（可带 `$`/`\\(...\\)` 定界符）转成可读文本。"""
    t = _strip_delimiters(str(text or ""))
    t = t.replace("\\{", "\x00LBRACE\x00").replace("\\}", "\x00RBRACE\x00")
    # cases 里的 \\[6pt] 是行距参数，不是内容。
    t = re.sub(r"\\\\\[[^\]]*\]", "；", t)
    t = t.replace("&", " ").replace("\\\\", "；")
    t = _convert_commands(t)
    t = t.replace("\x00LBRACE\x00", "{").replace("\x00RBRACE\x00", "}")

    # 上下标：简单数字/字母转 Unicode；复杂表达式保留 ^(...) / _(...)。
    def _sup(m: re.Match) -> str:
        return _script(m.group(1), _SUPER, "^")

    def _sub(m: re.Match) -> str:
        return _script(m.group(1), _SUB, "_")

    # 嵌套上下标 e^{x^{2}} 需要多轮从内向外处理。
    for _ in range(3):
        new = re.sub(r"\^\{([^{}]*)\}", _sup, t)
        new = re.sub(r"_\{([^{}]*)\}", _sub, new)
        if new == t:
            break
        t = new
    # 不要吞掉 fallback 生成的 ^(...) / _(...)。
    t = re.sub(r"\^([0-9A-Za-z+\-=])", lambda m: _script(m.group(1), _SUPER, "^"), t)
    t = re.sub(r"_([0-9A-Za-z+\-=])", lambda m: _script(m.group(1), _SUB, "_"), t)

    # 收尾清理：多余空格、残留的转义空格。`f()` 是函数调用，不能当空括号删。
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\s+([，。；：、])", r"\1", t)
    t = re.sub(r"\s*([|≤≥≠≈∈∉⊂⊆⊃⊇])\s*", r"\1", t)
    return t.strip()


def render_math_text(text: str) -> str:
    """只转换正文中的数学片段，普通文本（含 Windows 路径）原样保留。"""
    return _MATH_SPAN.sub(lambda m: latex_to_text(m.group(0)), str(text or ""))


def protect_math(text: str) -> tuple[str, list[str]]:
    """把数学片段换成占位符，避免 `*`/`_` 被 Markdown 行内语法误切。"""
    store: list[str] = []

    def repl(m: re.Match) -> str:
        store.append(m.group(0))
        return f"@@TRANSNOTE_MATH_{len(store) - 1}@@"

    return _MATH_SPAN.sub(repl, str(text or "")), store


def restore_math(text: str, store: list[str]) -> str:
    def repl(m: re.Match) -> str:
        i = int(m.group(1))
        return store[i] if 0 <= i < len(store) else ""

    return re.sub(r"@@TRANSNOTE_MATH_(\d+)@@", repl, text)
