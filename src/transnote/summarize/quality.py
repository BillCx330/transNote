"""笔记质检：机械可查的质量指标。

分工原则和 `render/sanitize.py` 一样：**确定性判断交给代码，语义判断交给模型**。

- 覆盖率：某个章节讲的内容，词有没有出现在笔记里？→ 发现"整节漏写"
- 重复度：有没有大段复述同一件事？→ 发现"分段落撰写后合并失败"
- 结构：二级标题数量、emoji 是否按约定加上
- 篇幅比：笔记字数 / 转写字数，过低=压缩，过高=注水
- 知识点覆盖：规划里每一块对应的转写，在笔记里找不找得到
- 证据可追溯：版本号/百分比/价格/英文专名是否在转写或画面里出现过

这些数字不评价"写得好不好"（那是审校轮的活），但它们**可跨版本比较**——
改提示词、改分段策略之后，跑同几集对比 `summary.json` 里的 quality 块即可。

指标同时会回灌给审校轮：疑似漏写的小节名会进 review prompt，让模型在
下一轮优先补全，而不是靠人工发现。

警告分两级：`hard_warnings` 是"必须再改一轮"的收敛阻塞项（结构、语法、
漏写、复述、篇幅异常），`warnings` 里还包含纯提示性的软警告（emoji、
转写置信度、证据待核实等）。
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..domain.models import Section, Segment
from .schema import NotePlan

# 中文没有分词，用"字符二元组"当关键词近似：够用来判断"这个词有没有出现过"
_PUNCT = re.compile(r"[\s，。！？、；：\"'“”‘’（）()\[\]【】《》…—·,.!?;:/\\|*#`~$^&+=<>-]+")
_EMOJI = re.compile("[\U0001f300-\U0001faff\u2600-\u27bf\u2b00-\u2bff]")
# 纯 ASCII 的二元组是英文单词碎片（CELINE → CE/EL/LI/IN/NE），当关键词会让
# 覆盖率归零：实跑里 1 分钟新闻把 Copilot 听成 CELINE，笔记写 Copilot 就全不命中。
_ASCII2 = re.compile(r"^[A-Za-z]{2}$")
_STOP = {
    "我们", "你们", "他们", "这个", "那个", "什么", "就是", "然后", "所以", "因为",
    "可以", "一个", "没有", "这样", "那么", "如果", "还是", "已经", "但是", "而且",
    "不是", "时候", "现在", "知道", "大家", "这里", "那里", "一下", "东西", "问题",
}
# 含这些字的二元组基本是"跨词碎片"（式的、的计、我们…），当关键词会把覆盖率算低
_FUNC_CHARS = set("的了是在和就都也很与及或者我你他她它这那有没个们上下来去到说要做对给被把从以")
_PARA_SKIP = ("#", "|", "```", ">", "-", "*", "!", "[")
_ORDERED_PREFIX = re.compile(r"^\d+[.、]\s")

# 证据抽查：只抽"具体到可以被转写证实/证伪"的 token。
# 版本号（1.2 / 3.14.15）、百分比、价格、英文专名。
_EVIDENCE_TOKEN = re.compile(
    r"(?P<price>[¥$€]\s?\d+(?:\.\d+)?)"
    r"|(?P<percent>\d+(?:\.\d+)?%)"
    r"|(?P<version>\d{1,4}(?:\.\d{1,3}){2,3})"
    r"|(?P<name>[A-Za-z][A-Za-z0-9+#._-]{2,})"
)
_EVIDENCE_STOP = {
    "http", "https", "www", "com", "html", "css", "json", "yaml", "markdown",
    "int", "str", "list", "dict", "true", "false", "none", "self", "print",
    "return", "import", "class", "def", "for", "while", "if", "else", "try",
    "except", "null", "undefined", "this", "new", "var", "let", "const", "void",
    # 编辑器快捷键/格式名是操作说明，不是需要转写证实的事实主张
    "tab", "shift", "ctrl", "f-string", "fstring",
    # 平台、IDE、通用开发术语属于背景知识，不该要求老师在课上逐字念出来
    "ide", "jetbrains", "pycharm", "intellij", "webstorm", "vscode",
    "visual", "studio", "code", "vim", "neovim", "emacs", "sublime", "notepad",
    "windows", "linux", "macos", "mac", "osx", "unix", "ubuntu", "android", "ios",
    "command", "cmd", "option", "alt", "meta", "keymap", "hotkey", "shortcut", "fn",
    "api", "sdk", "cli", "gui", "ui", "ux", "sql", "git", "github", "docker",
    "pep", "append", "extend", "insert", "optimize", "imports", "fixme", "todo",
    "open", "explorer", "live", "template", "breakpoint", "debug", "debugger",
    "step", "run", "build", "terminal", "console", "tool", "window", "panel",
    "settings", "preferences",
}
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_MD_LINK = re.compile(r"!?\[[^\]]*\]\([^)]*\)|!?\[[^\]]*\]\[[^\]]*\]")
_RAW_URL = re.compile(r"(?:https?://|www\.)\S+")
# 原始转写是渲染模板附在文末的 HTML，不属于"笔记正文"；数学公式里的 x_1、
# pmatrix 也不是事实性专名。旁证抽查必须先去掉这三类，否则误报会淹没审校。
_DETAILS_BLOCK = re.compile(r"<details\b[\s\S]*?</details>", re.I)
_RAW_TRANSCRIPT_BLOCK = re.compile(
    r"<details\b[^>]*>\s*<summary>[^<]*原始转写[\s\S]*?</details>", re.I
)
_HTML_TAG = re.compile(r"<[^>]+>")
_MATH_SPAN = re.compile(
    r"\$\$[\s\S]+?\$\$|\$[^$\n]+?\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)"
)
_LATEX_CMD = re.compile(r"\\[A-Za-z]+")


def _strip_fences(md: str) -> str:
    out, in_fence = [], False
    for ln in md.splitlines():
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(ln)
    return "\n".join(out)


def _structure_body(md: str) -> str:
    """结构检查用正文：代码块用占位行保留“这里确实有内容”。

    旧逻辑直接 `_strip_fences` 删掉代码，导致 `## 示例` 下面只有代码块时
    被误判成空小节。占位行不参与公式/标题检查，但能让空小节判断正确。
    """
    out: list[str] = []
    in_fence = False
    for ln in md.splitlines():
        if ln.lstrip().startswith("```"):
            if not in_fence:
                out.append("[代码块]")
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(ln)
    return "\n".join(out)


def _structure_issues(md: str) -> tuple[list[str], dict[str, int]]:
    """确定性结构检查：代码围栏、公式分隔符、空小节、重复小节标题。"""
    lines = md.splitlines()
    fences = sum(1 for ln in lines if ln.lstrip().startswith("```"))
    body = _structure_body(md)

    info = {"fences": fences, "empty_sections": 0, "dup_headings": 0}
    issues: list[str] = []
    if fences % 2:
        issues.append(f"代码围栏未闭合（{fences} 个 ```）")
    if body.count("$$") % 2:
        issues.append("公式块 $$ 未闭合")
    if body.replace("$$", "").count("$") % 2:
        issues.append("行内公式 $ 未闭合")

    titles: list[str] = []
    empty = 0
    cur_title, buf = None, []
    for ln in body.splitlines() + ["## __END__"]:
        if ln.startswith("## "):
            if cur_title is not None:
                titles.append(cur_title)
                if not any(x.strip() and not x.startswith("#") for x in buf):
                    empty += 1
            cur_title, buf = _heading_text(ln), []
        elif cur_title is not None:
            buf.append(ln)
    info["empty_sections"] = empty
    if empty:
        issues.append(f"空小节 {empty} 个（有标题没内容）")
    dup = len(titles) - len(set(titles))
    info["dup_headings"] = dup
    if dup:
        issues.append(f"重复小节标题 {dup} 个")
    return issues, info


def _fenced_blocks(md: str):
    """按行提取围栏代码块，并标记是否位于「画面摘录」。

    画面摘录是视觉模型从截图里读出来的片段，经常只有半截代码（从屏幕中间开始），
    对它做语法检查只会制造噪声；正文里的代码块才要求能解析。
    """
    lang = ""
    lines: list[str] = []
    start = 0
    in_visual = False
    in_fence = False
    for i, ln in enumerate(md.splitlines(), start=1):
        stripped = ln.lstrip()
        if stripped.startswith("## "):
            in_visual = "画面摘录" in _heading_text(ln)
            continue
        if stripped.startswith("```"):
            if in_fence:
                yield lang, "\n".join(lines), start, in_visual
                lang, lines, start, in_fence = "", [], 0, False
            else:
                lang = stripped[3:].strip().lower()
                start = i + 1
                in_fence = True
            continue
        if in_fence:
            lines.append(ln)
    if in_fence:
        yield lang, "\n".join(lines), start, in_visual


def _python_issues(code: str) -> list[str]:
    issues: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"Python 代码无法解析（第 {e.lineno} 行：{e.msg}）"]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "print":
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        value = node.args[0].value
        if not isinstance(value, str) or "{" not in value or "}" not in value:
            continue
        # print("x={x}") 是漏了 f；print("{}".format(x)) 是合法写法。
        if ".format(" in value:
            continue
        issues.append(f"print 字符串含 {{...}} 但漏了 f 前缀（第 {node.lineno} 行）")
    return issues


def _syntax_issues(md: str) -> tuple[list[str], dict[str, int]]:
    r"""代码块与 LaTeX 的确定性检查。

    这些是"机器一定能查"的问题，不该丢给审校模型：
    - Python 代码块能否 ast.parse；
    - print("...{x}...") 是否漏 f；
    - JSON 代码块能否 json.loads；
    - LaTeX \begin/\end、\left/\right 是否配对。
    """
    info = {"code_blocks": 0, "code_errors": 0, "latex_errors": 0}
    issues: list[str] = []
    for lang, code, start, in_visual in _fenced_blocks(md):
        info["code_blocks"] += 1
        if in_visual:
            continue
        if lang in {"python", "py"}:
            found = _python_issues(code)
            if found:
                info["code_errors"] += len(found)
                issues.extend(
                    f"代码块第 {start} 行起：{msg}" for msg in found[:2]
                )
        elif lang == "json":
            try:
                json.loads(code)
            except json.JSONDecodeError as e:
                info["code_errors"] += 1
                issues.append(f"JSON 代码块无法解析（第 {start + e.lineno - 1} 行：{e.msg}）")

    body = _strip_fences(md)
    begin = len(re.findall(r"\\begin\{", body))
    end = len(re.findall(r"\\end\{", body))
    left = len(re.findall(r"\\left(?![a-zA-Z])", body))
    right = len(re.findall(r"\\right(?![a-zA-Z])", body))
    if begin != end:
        info["latex_errors"] += 1
        issues.append(f"LaTeX 环境不配对（begin {begin} / end {end}）")
    if left != right:
        info["latex_errors"] += 1
        issues.append(f"LaTeX \\left/\\right 不配对（{left} / {right}）")
    return issues, info


@dataclass
class QualityReport:
    chars: int = 0
    paragraphs: int = 0
    sections: int = 0
    subsections: int = 0
    emoji_headings: int = 0
    duplicate_ratio: float = 0.0
    coverage: float = 1.0
    char_ratio: float = 0.0
    missing_sections: list[str] = field(default_factory=list)
    missing_plan_sections: list[str] = field(default_factory=list)
    unsupported_evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hard_warnings: list[str] = field(default_factory=list)
    structure: dict[str, int] = field(default_factory=dict)

    def warn(self, text: str, *, hard: bool = False) -> None:
        """记一条警告。`hard` = 收敛阻塞项，审校轮必须继续改。"""
        self.warnings.append(text)
        if hard:
            self.hard_warnings.append(text)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chars": self.chars,
            "paragraphs": self.paragraphs,
            "sections": self.sections,
            "subsections": self.subsections,
            "emoji_headings": self.emoji_headings,
            "duplicate_ratio": round(self.duplicate_ratio, 3),
            "coverage": round(self.coverage, 3),
            "char_ratio": round(self.char_ratio, 3),
            "missing_sections": self.missing_sections[:8],
            "missing_plan_sections": self.missing_plan_sections[:8],
            "unsupported_evidence": self.unsupported_evidence[:8],
            "warnings": self.warnings[:6],
            "hard_warnings": self.hard_warnings[:6],
            "structure": self.structure,
        }

    def summary_line(self) -> str:
        bits = [f"{self.sections} 节", f"{self.chars} 字"]
        if self.coverage < 0.999:
            bits.append(f"覆盖 {self.coverage * 100:.0f}%")
        if self.duplicate_ratio > 0:
            bits.append(f"重复 {self.duplicate_ratio * 100:.0f}%")
        if self.warnings:
            bits.append("⚠ " + "；".join(self.warnings[:2]))
        return " · ".join(bits)


def _normalize(text: str) -> str:
    return _PUNCT.sub("", text)


def _bigrams(text: str) -> set[str]:
    clean = _normalize(text)
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _strip_frontmatter(md: str) -> str:
    """落盘的 note.md 带 YAML frontmatter；它不计入正文指标。

    不加这一步，"生成时算一遍、事后从磁盘重算一遍"会得到两个数字
    （实测差 380 字，正好是 frontmatter 的长度）。
    """
    if md.startswith("---"):
        end = md.find("\n---", 3)
        if end != -1:
            return md[end + 4 :].lstrip("\n")
    return md


def _body(md: str) -> str:
    """去掉围栏代码块和模板附带的原始转写：它们不该算"正文"。"""
    md = _RAW_TRANSCRIPT_BLOCK.sub("", md)
    out: list[str] = []
    in_fence = False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _heading_text(line: str) -> str:
    """去掉 `## ` 与自动编号，拿到标题正文（用来判断有没有 emoji）。"""
    return re.sub(r"^##\s+(?:\d+[.、]\s+)?", "", line).strip()


def _title_key(text: str) -> str:
    """标题比较键：去掉 emoji、角色标记、老师补充/延伸等前缀。

    规划标题可能写「老师补充：编辑器与AI提效」，笔记标题写
    「编辑器与 AI 提效［延伸］」；它们说的是同一个知识点，不能让硬告警
    因为字符串不同而误报漏写。
    """
    s = str(text or "")
    s = re.sub(r"［[^］]*］\s*$", "", s)      # 末尾 ［步骤］/［延伸］
    s = _EMOJI.sub("", s)
    s = _normalize(s)
    s = re.sub(r"^(老师补充|老师延伸|延伸|补充|案例|示例)", "", s)
    return s


def _title_matches(title: str, headings: list[str]) -> bool:
    key = _title_key(title)
    if not key:
        return False
    for heading in headings:
        h = _title_key(heading)
        if not h:
            continue
        if key == h:
            return True
        # 允许「编辑器与AI提效」与「编辑器与AI提效技巧」这类轻微扩写，
        # 但太短的词（如“小结”）不做包含匹配，避免误吞。
        if len(key) >= 4 and len(h) >= 4 and (key in h or h in key):
            return True
    return False


def _paragraphs(md: str) -> list[str]:
    body = _body(md)
    blocks = re.split(r"\n\s*\n", body)
    picked: list[str] = []
    for block in blocks:
        text = " ".join(ln.strip() for ln in block.splitlines() if ln.strip())
        if len(text) < 40:
            continue
        if text.startswith(_PARA_SKIP) or _ORDERED_PREFIX.match(text):
            continue
        picked.append(text)
    return picked


def _duplicate_ratio(paragraphs: list[str], *, threshold: float = 0.82) -> float:
    if len(paragraphs) < 3:
        return 0.0
    grams = [_bigrams(p) for p in paragraphs]
    dup = 0
    # 只和前面 40 段比较：长笔记里跨得很远的重复，语义上也不该算"复述"
    for i, g in enumerate(grams):
        window = grams[max(0, i - 40) : i]
        if any(_jaccard(g, prev) >= threshold for prev in window):
            dup += 1
    return dup / len(paragraphs)


def _top_terms(segments: list[Segment], limit: int = 10) -> list[str]:
    """一段转写里"有区分度"的二元组（按出现频次取前 N）。"""
    freq: dict[str, int] = {}
    for seg in segments:
        if "noise" in seg.flags:
            continue
        for g in _bigrams(seg.text):
            freq[g] = freq.get(g, 0) + 1
    # 至少在 2 段里出现，避免把口癖当关键词；再排掉高频虚词
    def _ok(g: str, *, strict: bool) -> bool:
        if len(g) != 2 or _ASCII2.match(g) or g in _STOP:
            return False
        if strict and (set(g) & _FUNC_CHARS):
            return False
        return True

    terms = {g for g, n in freq.items() if n >= 2 and _ok(g, strict=True)}
    if not terms:
        terms = {g for g in freq if _ok(g, strict=True)}
    if not terms:
        terms = {g for g in freq if _ok(g, strict=False)}
    ranked = sorted(terms, key=lambda g: (-freq[g], g))
    # "相似 / 似相"这类互为倒序的碎片只留一个，否则同一个词会被扣两次分
    out: list[str] = []
    seen: set[str] = set()
    for g in ranked:
        key = min(g, g[::-1])
        if key in seen:
            continue
        seen.add(key)
        out.append(g)
        if len(out) >= limit:
            break
    return out


def _plan_coverage(
    md: str, plan: NotePlan | None, plan_segments: list[Segment] | None
) -> list[str]:
    """知识点级漏写检查：规划里每块对应的转写词，在笔记正文里找不找得到。

    时间窗覆盖（`_coverage`）看的是"整节有没有写"，这里看的是"规划里的
    知识点有没有写"。只有 1 个可检查的点时同样不下结论——没有区分力。
    """
    if plan is None or not plan.sections or not plan_segments:
        return []
    note = _normalize(_body(md))
    headings = [line for line in md.splitlines() if line.startswith("## ")]
    checked = 0
    missing: list[str] = []
    seen: set[str] = set()
    for sec in plan.sections:
        if sec.from_line < 1 or sec.to_line < sec.from_line:
            continue
        chunk = plan_segments[sec.from_line - 1 : sec.to_line]
        if not chunk:
            continue
        terms = _top_terms(chunk)
        if not terms:
            continue
        checked += 1
        title = (sec.title or "").strip()
        # 标题就是知识点本身。ASR 片段的关键词命中率会被噪声碎片拉低，
        # 只要笔记里已有同名 ## 小节，就不再报“漏写知识点”。
        if _title_matches(title, headings):
            continue
        hit = sum(1 for t in terms if t in note) / len(terms)
        if hit >= 0.3:
            continue
        if title and title not in seen:
            seen.add(title)
            missing.append(title)
    if checked < 2:
        return []
    return missing


def _strip_named_sections(md: str, names: tuple[str, ...]) -> str:
    """去掉「画面摘录」「时间轴」这类小节（有无 emoji 都算）。"""
    out: list[str] = []
    skipping = False
    for line in md.splitlines():
        if line.startswith("## "):
            skipping = any(name in _heading_text(line) for name in names)
            if skipping:
                continue
        if not skipping:
            out.append(line)
    return "\n".join(out)


def _evidence_text(md: str) -> str:
    """证据抽查只看正文：frontmatter/代码/链接/URL/画面摘录/时间轴都不算。"""
    text = _strip_frontmatter(md)
    text = _DETAILS_BLOCK.sub(" ", text)  # 模板附带的原始转写
    text = _strip_named_sections(text, ("画面摘录", "时间轴", "原始转写"))
    text = _body(text)                    # 围栏代码块
    text = _INLINE_CODE.sub(" ", text)    # 行内代码
    text = _MD_LINK.sub(" ", text)        # Markdown 链接/图片
    text = _RAW_URL.sub(" ", text)        # 裸 URL
    text = _HTML_TAG.sub(" ", text)       # 锚点/表格等内联 HTML
    text = _MATH_SPAN.sub(" ", text)      # $x_1$ / $$...$$ / \(...\)
    text = _LATEX_CMD.sub(" ", text)      # \begin \pmatrix ...
    return text


def _skip_evidence_number(token: str) -> bool:
    """裸的 1-2 位整数和 1900-2099 的年份信息量太低，不作为证据要求。"""
    if not token.isdigit():
        return False
    if len(token) <= 2:
        return True
    return len(token) == 4 and 1900 <= int(token) <= 2099


def _evidence_name_ok(token: str) -> bool:
    low = token.lower()
    if low in _EVIDENCE_STOP:
        return False
    # Shift+Tab / Ctrl+D 这类快捷键组合不是专名
    parts = re.split(r"\+", low)
    if len(parts) > 1 and all(
        p in {"shift", "ctrl", "alt", "cmd", "meta", "tab", "enter", "esc", "delete", "backspace", "space"}
        or len(p) == 1
        for p in parts
    ):
        return False
    if re.fullmatch(r"[a-z]+_?\d+", low):   # x_1 / sec_01：公式变量或锚点
        return False
    if re.fullmatch(r"[a-z]-\d+", low):     # n-1 / i-2：公式里的相对下标
        return False
    if low in {
        "begin", "end", "pmatrix", "bmatrix", "vmatrix", "frac", "sqrt",
        "left", "right", "cdot", "times", "sum", "int", "lim", "infty",
        "alpha", "beta", "gamma", "lambda", "theta", "sigma", "omega",
    }:
        return False
    # 小写普通单词（int/str/def 这类）不查；专名靠大写/数字，长词靠长度
    if not (any(c.isupper() or c.isdigit() for c in token) or len(token) >= 6):
        return False
    return len(_normalize(token)) >= 2


def _evidence_tokens(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in _EVIDENCE_TOKEN.finditer(text):
        token = m.group(0)
        if m.lastgroup == "name":
            token = token.rstrip("._-")
            if not _evidence_name_ok(token):
                continue
        elif _skip_evidence_number(token):
            continue
        if len(_normalize(token)) < 2:
            continue
        if token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def filter_evidence_tokens(tokens: list[str]) -> list[str]:
    """按当前降噪口径过滤旧 summary 里已经存下的待核实 token。

    旧笔记的 `unsupported_evidence` 是当时算出来的；后来加了平台/IDE/键名
    等通用背景词，读旧笔记时也要按新口径再筛一遍，不能继续显示旧误报。
    """
    out: list[str] = []
    for token in tokens or []:
        if not isinstance(token, str):
            continue
        if _evidence_tokens(token):
            out.append(token)
    return out


def _unsupported_evidence(
    md: str, segments: list[Segment], visual: str
) -> list[str]:
    """笔记里的具体数字/专名，在原始转写和画面文字里都找不到依据。"""
    tokens = _evidence_tokens(_evidence_text(md))
    if not tokens:
        return []
    haystack = _normalize(
        "\n".join(seg.text for seg in segments) + "\n" + (visual or "")
    )
    out: list[str] = []
    for token in tokens:
        if _normalize(token) in haystack:
            continue
        out.append(token)
        if len(out) >= 8:
            break
    return out


def _coverage(md: str, sections: list[Section], segments: list[Segment]) -> tuple[float, list[str]]:
    """覆盖率 = "写到的小节数 / 有内容的小节数"。

    不用"关键词命中率"当对外指标：中文没有分词，二元组里必然混进跨词碎片
    （开余、式代），好笔记的命中率也只有五六成，读起来像"写砸了"。
    对外只报"有多少小节被覆盖"，内部仍用命中率判定某个小节是否漏写。
    笔记已有同名 `##` 标题时直接视为覆盖，避免 ASR 噪声导致误报。
    """
    if not sections or not segments:
        return 1.0, []
    by_id = {s.id: s for s in segments}
    note = _normalize(_body(md))
    headings = [line for line in md.splitlines() if line.startswith("## ")]
    considered = 0
    covered = 0
    missing: list[str] = []
    for sec in sections:
        segs = [by_id[i] for i in sec.seg_ids if i in by_id]
        text = "".join(s.text for s in segs)
        if len(text) < 80:
            continue
        if _title_matches(sec.title, headings):
            considered += 1
            covered += 1
            continue
        terms = _top_terms(segs)
        if not terms:
            continue
        considered += 1
        hit = sum(1 for t in terms if t in note) / len(terms)
        if hit >= 0.3:
            covered += 1
        else:
            missing.append(sec.title)
    if not considered:
        return 1.0, []
    # 只有一个章节时，"覆盖率"没有区分力：要么整篇都在，要么整篇都不在。
    # 这种情况直接报 1.0（未知），别给用户一个 0% 的假警报。
    if considered < 2:
        return 1.0, []
    return covered / considered, missing


def _math_format_issues(body: str, content_type: str) -> list[str]:
    """数学笔记把公式写成裸文本（A^T / a_ij / |A|）时提示。

    这类问题不会让渲染器报错，只会让预览里出现一堆 ^/_——必须当成格式问题。
    """
    if content_type != "math":
        return []
    dollars = body.count("$")
    sup = len(re.findall(r"[A-Za-z0-9)\]}]\s*\^\s*[\w{(]", body))
    sub = len(re.findall(r"[A-Za-z)]_\s*[\w{]", body))
    raw = sup + sub
    if raw >= 3 and dollars < max(4, raw // 2):
        return [f"数学公式未用 LaTeX 定界符（{raw} 处 ^/_，$ 仅 {dollars} 个）"]
    return []


def analyze(
    markdown: str,
    *,
    sections: list[Section] | None = None,
    segments: list[Segment] | None = None,
    plan_sections: int = 0,
    require_emoji: bool = True,
    content_type: str = "",
    plan: NotePlan | None = None,
    plan_segments: list[Segment] | None = None,
    visual: str = "",
) -> QualityReport:
    """算一份质量报告。纯函数，不联网、不调用模型。"""
    raw_md = markdown or ""
    if not content_type:
        m = re.search(r'^\s*content_type:\s*"?([A-Za-z_-]+)"?', raw_md, re.M)
        content_type = m.group(1) if m else ""
    md = _strip_frontmatter(raw_md)
    body = _body(md)
    lines = body.splitlines()
    h2 = [ln for ln in lines if ln.startswith("## ")]
    h3 = [ln for ln in lines if ln.startswith("### ")]
    emoji = sum(1 for ln in h2 if _EMOJI.match(_heading_text(ln)))

    report = QualityReport(
        chars=len(_normalize(body)),
        paragraphs=len(_paragraphs(md)),
        sections=len(h2),
        subsections=len(h3),
        emoji_headings=emoji,
    )
    paragraphs = _paragraphs(md)
    report.duplicate_ratio = _duplicate_ratio(paragraphs)
    if report.paragraphs == 0 and report.chars > 500:
        report.warn("正文以列表/短句为主，重复检测不适用")

    transcript_chars = sum(len(s.text) for s in (segments or []) if "noise" not in s.flags)
    if transcript_chars:
        report.char_ratio = report.chars / transcript_chars

    report.coverage, report.missing_sections = _coverage(md, sections or [], segments or [])

    struct_issues, report.structure = _structure_issues(md)  # 用原文：围栏没闭合本身就是问题
    for issue in struct_issues:
        report.warn(issue, hard=True)

    syntax_issues, syntax_info = _syntax_issues(md)
    report.structure.update(syntax_info)
    for issue in syntax_issues:
        report.warn(issue, hard=True)

    math_issues = _math_format_issues(body, content_type)
    report.structure.update({"math_format_errors": len(math_issues)})
    for issue in math_issues:
        report.warn(issue, hard=True)

    # 转写置信度普遍偏低：后面的笔记都在沙子上盖楼
    low = [s for s in (segments or []) if "low_conf" in s.flags]
    if len(low) >= 3 and len(segments or []) and len(low) / len(segments) > 0.3:
        report.warn(f"转写置信度偏低 {len(low)}/{len(segments)} 段")

    # 下面这些是"看一眼就该管"的信号，写进日志和 summary.json
    if plan_sections and report.sections and report.sections < plan_sections - 1:
        # 相邻知识点可以合法合并；是否真的漏写由 missing_plan_sections 判断。
        report.warn(f"小节数 {report.sections} 少于规划 {plan_sections}（可能合并了相邻知识点）")
    if require_emoji and h2 and emoji < len(h2) * 0.8:
        report.warn(f"emoji 标题 {emoji}/{len(h2)}")
    if report.duplicate_ratio >= 0.30:
        report.warn(f"严重复述 {report.duplicate_ratio * 100:.0f}%", hard=True)
    elif report.duplicate_ratio >= 0.15:
        # 轻微重复交给审校判断；不因为过了 15% 就机械打回。
        report.warn(f"疑似复述 {report.duplicate_ratio * 100:.0f}%")
    if transcript_chars and report.char_ratio < 0.08:
        report.warn(f"篇幅严重偏短（笔记/转写 {report.char_ratio * 100:.0f}%）", hard=True)
    elif transcript_chars and report.char_ratio < 0.12:
        report.warn(f"篇幅偏短（笔记/转写 {report.char_ratio * 100:.0f}%）")
    # 短转写的结构开销（标题、表格、列表）本来占比就高，光看倍数会天天报警。
    # 用"3 倍 + 1500 字"兜底：1 分钟新闻写 2200 字不报，写到 5000 字才报。
    if transcript_chars and report.chars > transcript_chars * 3 + 1500:
        # 只在日志/审校提示里出现，不阻塞收敛：歌词解读、MV 拆解这类
        # 视觉内容天然比稀疏转写长，硬拦会把好笔记反复打回。
        report.warn(f"疑似补写过多（笔记是转写的 {report.char_ratio:.1f} 倍）")
    if report.missing_sections:
        report.warn(f"疑似漏写：{'、'.join(report.missing_sections[:3])}", hard=True)

    # 规划知识点级覆盖：时间窗漏写看"节"，这里看"点"
    report.missing_plan_sections = _plan_coverage(md, plan, plan_segments)
    if report.missing_plan_sections:
        report.warn(
            f"疑似漏写知识点：{'、'.join(report.missing_plan_sections[:3])}",
            hard=True,
        )

    # 证据可追溯：软提示，只要求人工/下一轮核实，不阻塞收敛
    report.unsupported_evidence = _unsupported_evidence(md, segments or [], visual)
    if report.unsupported_evidence:
        report.warn(
            "以下内容在原始转写/画面中找不到依据（需核实）："
            + "、".join(report.unsupported_evidence)
        )
    return report
