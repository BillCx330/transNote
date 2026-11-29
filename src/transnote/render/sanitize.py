"""笔记卫生层：渲染前的规范化与自检。

设计原则：**机械可查的交给代码，语义判断交给 LLM**。

LaTeX 定界符、代码围栏闭合、表格列数、标题编号、时间戳残留——这些一旦漏掉
就变成用户眼里的"乱码"，但它们根本不需要模型判断。集中在这里有两个好处：

1. 将来再冒出同类问题，只改这一处
2. 能自动修的就修，修不了的进 warnings 让人知道

所有规则都必须**跳过代码块内部**：代码里的 ```、|、\\[ 都是合法内容。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_MATH_PAREN_INLINE = re.compile(r"\\\((.+?)\\\)", re.S)
_MATH_PAREN_BLOCK = re.compile(r"\\\[(.+?)\\\]", re.S)
_HTML_ANCHOR = re.compile(r'<a\s+id="[^"]*"\s*></a>\s*', re.I)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_TIMESTAMP = re.compile(r"\*{0,2}\[\d{1,3}:\d{2}(?::\d{2})?\]\*{0,2}")
_TIMESTAMP_PAREN = re.compile(r"[（(]\d{1,3}:\d{2}(?::\d{2})?[）)]")
# 围栏语言标记不能只认 \w：c++ / c# / objective-c 都是合法 info string。
FENCE_RE = re.compile(r"^(\s*)(`{3,})([A-Za-z0-9_+#.-]*)\s*$")
_FENCE = FENCE_RE
_HEADING = re.compile(r"^(#{1,6})(?:\s+(.*))?$")
# 规划里的 role 是给写作/覆盖检查用的，不该出现在最终标题里。
_ROLE_TAG = re.compile(r"\s*［(?:定义|规则|示例|对比|步骤|易错|练习|背景|延伸)］\s*$")
# 编号只剥 `3. 标题` / `3、标题` / `3 标题`；`3.14` 是数学内容，不是编号。
# `3 种方法` / `3 步搞定` 里的数字是标题语义，不能当编号剥掉。
_H2_NUM_BODY = (
    r"\d{1,3}(?:[.、](?=\s|$|[\u4e00-\u9fff])|"
    r"\s+(?!(?:种|步|位|个|条|类|大|小|部分|章|节|点|倍|次|张|页|行|"
    r"年|天|周|月|秒|分钟|小时|人|遍|套|款|项|组|层|维|元|块|米|克|"
    r"斤|升|度|%)))"
)
_HEADING_NUM = re.compile(r"^" + _H2_NUM_BODY)
_NUMBERED_H2 = re.compile(r"^##\s+" + _H2_NUM_BODY)
_TABLE_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
_HALF_PUNCT = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；"}
# 行内受保护片段：行内代码、块级公式、行内公式。这些地方一个字符都不能改。
_INLINE_PROTECT = re.compile(r"(`+[^`]*?`+|\$\$[\s\S]*?\$\$|\$[^$\n]*?\$)")
_FRONTMATTER = re.compile(
    r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.S
)


def _split_frontmatter(md: str) -> tuple[str, str]:
    """frontmatter 是 YAML 元数据，不是正文：卫生规则不能改它。"""
    m = _FRONTMATTER.match(md)
    if not m or ":" not in m.group(0):
        return "", md
    return m.group(0), md[m.end():]


def _is_fence(line: str) -> bool:
    """宽松围栏判定：语言标记不限（c++ / c# / objective-c 都算）。

    `FENCE_RE` 负责可改写的“整行围栏”；这里只判断“这一行开始/结束代码块”，
    保持和 CommonMark 一样宽松。
    """
    return line.lstrip().startswith("```")


def _split_fences(md: str) -> list[tuple[bool, str]]:
    """按围栏代码块切分：[(是否代码, 文本片段)]。

    多行 HTML 注释、多行公式都不能按行处理，所以要保留跨行片段。
    """
    parts: list[tuple[bool, str]] = []
    buf: list[str] = []
    in_fence = False
    for ln in md.split("\n"):
        is_fence = _is_fence(ln)
        if is_fence and not in_fence:
            if buf:
                parts.append((False, "\n".join(buf)))
            buf, in_fence = [ln], True
        elif is_fence and in_fence:
            buf.append(ln)
            parts.append((True, "\n".join(buf)))
            buf, in_fence = [], False
        else:
            buf.append(ln)
    if buf:
        parts.append((in_fence, "\n".join(buf)))
    return parts


def _apply_outside_code(md: str, fn) -> str:
    """只对代码块之外的文本应用 fn；行内代码与公式也跳过。"""
    out: list[str] = []
    for is_code, seg in _split_fences(md):
        if is_code:
            out.append(seg)
            continue
        chunks = _INLINE_PROTECT.split(seg)
        # split 带捕获组：偶数位是普通文本，奇数位是要原样保留的片段
        out.append("".join(c if i % 2 else fn(c) for i, c in enumerate(chunks)))
    return "\n".join(out)


@dataclass
class SanitizeReport:
    text: str
    fixes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


_MATH_CODE = re.compile(r"`(\$[^`\n]+\$)`")
_TEMPLATE_PLACEHOLDERS = {"END", "SEL", "CURSOR", "TM_FILENAME", "TM_DIRECTORY"}


def _looks_like_math_code(inner: str) -> bool:
    """判断行内代码里包的是不是公式，而不是普通代码/模板占位符。"""
    text = inner.strip()
    # docx 会对所有行内代码调用这里；只有 `$...$` 才是公式。
    if len(text) < 3 or not (text.startswith("$") and text.endswith("$")):
        return False
    body = text[1:-1].strip()
    if not body or body.startswith("{") or body in _TEMPLATE_PLACEHOLDERS:
        return False
    # $HOME$ / $PATH$ 更像模板变量；$A$、$x$、$0,1$ 更像公式。
    if body.isupper() and len(body) >= 3:
        return False
    return True


def _unwrap_math_code(md: str, fixes: list[str]) -> str:
    """模型偶尔把公式写成 `` `$0,1$` ``；行内代码会让 KaTeX/docx 都按原文显示。"""
    out: list[str] = []
    in_fence = False
    changed = 0
    for line in md.splitlines():
        if _is_fence(line):
            in_fence = not in_fence
        if not in_fence:
            def repl(m: re.Match) -> str:
                nonlocal changed
                inner = m.group(1)
                if not _looks_like_math_code(inner):
                    return m.group(0)
                changed += 1
                return inner

            line = _MATH_CODE.sub(repl, line)
        out.append(line)
    if changed:
        fixes.append(f"拆掉公式外多余的行内代码（{changed} 处）")
    return "\n".join(out)


def normalize_math(text: str) -> str:
    r"""`\(...\)` / `\[...\]` → `$...$` / `$$...$$`。

    各家渲染器对前者支持不一（Obsidian/Typora/KaTeX 行，GitHub 不行），
    统一成 $ / $$ 一套，别处贴出去也最不容易变成"乱码"。

    代码块和行内代码里绝不能转：`re.sub(r"\((\d+)\)")` 这种正则会变成 `$...$`。
    """
    def _conv(s: str) -> str:
        s = _MATH_PAREN_BLOCK.sub(r"$$\1$$", s)
        return _MATH_PAREN_INLINE.sub(r"$\1$", s)

    return _apply_outside_code(text, _conv)


def _is_list_line(s: str) -> bool:
    return bool(re.match(r"^([-*+] |\d+\. )", s))


def _is_table_line(s: str) -> bool:
    return s.lstrip().startswith("|")


def _tidy_blank_lines(md: str) -> str:
    """去掉"两侧同属列表/表格"之间的空行，保留其它空行。

    Markdown 对空行极其敏感：列表项之间有空行会变成松散列表，
    表格行之间有空行会把表拆成多个表。代码块内部不动。
    """
    lines = [ln.rstrip() for ln in md.split("\n")]
    out: list[str] = []
    in_fence = False
    for i, ln in enumerate(lines):
        if _is_fence(ln):
            in_fence = not in_fence
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue
        if ln == "":
            prev = next((x for x in reversed(out) if x), "")
            nxt = next((x for x in lines[i + 1 :] if x), "")
            if (_is_list_line(prev) and _is_list_line(nxt)) or (
                _is_table_line(prev) and _is_table_line(nxt)
            ):
                continue
            if out and out[-1] == "":
                continue
        out.append(ln)
    return "\n".join(out).strip() + "\n"


def _number_headings(md: str) -> str:
    out: list[str] = []
    n = 0
    in_fence = False
    for line in md.splitlines():
        if _is_fence(line):
            in_fence = not in_fence
        if not in_fence and line.startswith("## ") and not _NUMBERED_H2.match(line):
            n += 1
            out.append(f"## {n}. {line[3:].strip()}")
        elif not in_fence and line.startswith("## ") and _NUMBERED_H2.match(line):
            # 已有编号：保留前缀结构，但把序号重排成连续的 n
            n += 1
            out.append(f"## {n}. {_NUMBERED_H2.sub('', line).strip()}")
        else:
            out.append(line)
    return "\n".join(out)


def _fix_code_fences(md: str, fixes: list[str], warnings: list[str]) -> str:
    """围栏闭合 + 语言标记。

    奇数个 ``` 会让后面全部内容被当成代码渲染——这是"整篇变乱码"的经典原因。
    """
    lines = md.split("\n")
    out: list[str] = []
    open_at = -1
    open_indent = ""
    for ln in lines:
        m = _FENCE.match(ln)
        if not m:
            out.append(ln)
            continue
        indent, ticks, lang = m.groups()
        if open_at < 0:
            open_at, open_indent = len(out), indent
            if not lang:
                lang = _guess_lang("\n".join(lines[len(out) + 1 : len(out) + 30]))
                if lang:
                    fixes.append(f"代码块补语言标记：{lang}")
                    ln = f"{indent}{ticks}{lang}"
        else:
            open_at = -1
        out.append(ln)
    if open_at >= 0:
        fixes.append("代码围栏未闭合，已补 ```")
        out.append(open_indent + "```")
    return "\n".join(out)


def _guess_lang(sample: str) -> str:
    if re.search(r"\b(def |class \w+\(|import \w+|print\()", sample):
        return "python"
    if re.search(r"\b(public |class \w+\{|System\.out)", sample):
        return "java"
    if re.search(r"\b(SELECT |INSERT INTO|CREATE TABLE)", sample, re.I):
        return "sql"
    return ""


def _split_table_cells(row: str) -> list[str]:
    """按未受保护的 `|` 切表格行。

    行内代码、`$...$` / `$$...$$` 和转义竖线 `\\|` 里的 `|` 都是内容，
    不能当成列分隔符；否则 `$|A|$`、`P(A|B)`、`` `a|b` `` 会把表格劈开。
    """
    text = row.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    math = 0  # 0=无，1=行内公式，2=块级公式
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            buf.append("\\|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
            i += 1
            continue
        if not in_code and ch == "$":
            if text.startswith("$$", i):
                math = 0 if math == 2 else 2
                buf.append("$$")
                i += 2
                continue
            math = 0 if math == 1 else 1
            buf.append("$")
            i += 1
            continue
        if ch == "|" and not in_code and math == 0:
            cells.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf))
    return cells


def _fix_tables(md: str, fixes: list[str], warnings: list[str]) -> str:
    """表格列数对齐。列数不齐是"表格散架"的主因。"""
    lines = md.split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        ln = lines[i]
        if _is_fence(ln):
            in_fence = not in_fence
            out.append(ln)
            i += 1
            continue
        if in_fence or not _is_table_line(ln):
            out.append(ln)
            i += 1
            continue

        block: list[str] = []
        while i < len(lines) and _is_table_line(lines[i]):
            block.append(lines[i])
            i += 1

        widths = [len(_split_table_cells(r)) for r in block]
        target = max(set(widths), key=widths.count)
        if len(set(widths)) > 1:
            fixed = []
            for r in block:
                cells = _split_table_cells(r)
                if len(cells) < target:
                    cells += [""] * (target - len(cells))
                elif len(cells) > target:
                    # 宁可把溢出的内容并进最后一列，也不静默丢列。
                    cells = cells[: target - 1] + [
                        "；".join(c.strip() for c in cells[target - 1 :])
                    ]
                fixed.append("| " + " | ".join(c.strip() for c in cells) + " |")
            fixes.append(f"表格列数不齐（{sorted(set(widths))}）→ 对齐到 {target} 列")
            block = fixed
        out.extend(block)
    return "\n".join(out)


def _clean_headings(md: str, fixes: list[str]) -> str:
    """去空标题、合并连续重复标题、编号二级标题。"""
    lines = md.split("\n")
    out: list[str] = []
    in_fence = False
    prev_h = ""
    for ln in lines:
        if _is_fence(ln):
            in_fence = not in_fence
            out.append(ln)
            prev_h = ""
            continue
        if in_fence:
            out.append(ln)
            continue
        m = _HEADING.match(ln)
        if m:
            level = m.group(1)
            title = (m.group(2) or "").strip()
            if not title:
                fixes.append("删除空标题")
                continue
            if title == prev_h:
                fixes.append(f"删除重复标题：{title[:16]}")
                continue
            prev_h = title
            # 只给二级标题去编号；`### 1. 定义` 是作者自己的层级编号。
            if level == "##":
                title = _HEADING_NUM.sub("", title).strip()
            cleaned = _ROLE_TAG.sub("", title).strip()
            if cleaned != title:
                fixes.append("去掉标题里的角色标记")
                title = cleaned
            ln = f"{level} {title}"
        out.append(ln)
    return _number_headings("\n".join(out))


def _strip_noise(md: str, fixes: list[str], *, timestamps: bool = False) -> str:
    """清掉渲染端不认的 HTML 噪声与时间戳残留。

    timestamps=True 时保留时间戳（用户明确要了时间轴/时间标记），
    此时 `[02:31]` 是有效内容而不是噪声。

    代码块里的 `<!-- ... -->` 可能是示例代码的一部分，必须原样保留。
    """
    before = md

    def _clean(s: str) -> str:
        s = _HTML_ANCHOR.sub("", s)
        s = _HTML_COMMENT.sub("", s)
        if not timestamps:
            s = _TIMESTAMP.sub("", s)
            s = _TIMESTAMP_PAREN.sub("", s)
        return s

    md = _apply_outside_code(md, _clean)
    md = re.sub(r"\n{3,}", "\n\n", md)
    if md != before:
        fixes.append("清除 HTML 锚点/注释/时间戳残留")
    return md


def _normalize_punct(md: str) -> str:
    """中文语境里的半角标点换成全角。

    只处理中文紧邻的标点，并且跳过代码与公式——
    ``print("你好,世界")`` 里的逗号是代码，不是排版问题。
    """
    def _conv(s: str) -> str:
        chars = []
        for i, ch in enumerate(s):
            if ch in _HALF_PUNCT and i > 0 and "\u4e00" <= s[i - 1] <= "\u9fff":
                chars.append(_HALF_PUNCT[ch])
            else:
                chars.append(ch)
        return "".join(chars)

    return _apply_outside_code(md, _conv)


def sanitize(md: str, *, timestamps: bool = False) -> SanitizeReport:
    """渲染前的统一规范化。返回处理后的文本 + 做了什么/还有什么。"""
    fixes: list[str] = []
    warnings: list[str] = []

    front, body = _split_frontmatter(md)
    text = _strip_noise(body, fixes, timestamps=timestamps)
    text = _unwrap_math_code(text, fixes)
    text = normalize_math(text)
    text = _fix_code_fences(text, fixes, warnings)
    text = _fix_tables(text, fixes, warnings)
    text = _clean_headings(text, fixes)
    text = _normalize_punct(text)
    text = _tidy_blank_lines(text)

    # 兜底检查：这些问题修不了，只报出来
    if text.count("```") % 2:
        warnings.append("代码围栏数量仍为奇数")
    if re.search(r"\\\(|\\\[", text):
        warnings.append("仍有未转换的 LaTeX 定界符")
    if timestamps is False and _TIMESTAMP.search(text):
        warnings.append("正文中仍出现时间戳")

    if front:
        text = front.rstrip("\n") + "\n\n" + text.strip() + "\n"
    else:
        text = text.strip() + "\n"
    return SanitizeReport(text=text, fixes=fixes, warnings=warnings)
