"""课程类型预设：把"这门课大概是什么"变成 ASR / 术语表 / 思考强度的默认值。

原则：
- 纯规则，不额外调用模型；识别错了用户可以手动改。
- 只填"用户没显式指定"的项：quality.overrides、asr.initial_prompt、
  llm.reasoning_effort 里已经有值时不覆盖。
- ASR 模型只在 balanced 档升级（small → medium）。draft/fast 仍用 tiny，
  thorough 本来就是 medium，custom 交给用户自己。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class CourseType:
    key: str
    label: str
    asr_model: str
    reasoning_effort: str | None
    base_glossary: str
    keywords: tuple[str, ...]


PROGRAMMING = CourseType(
    key="programming",
    label="编程",
    asr_model="medium",
    reasoning_effort="high",
    base_glossary=(
        "Python、PyCharm、变量、函数、类、对象、列表、元组、字典、集合、"
        "模块、包、异常、接口、数据库、算法、数据结构"
    ),
    keywords=(
        "python",
        "java",
        "javascript",
        "typescript",
        "c++",
        "c语言",
        "go语言",
        "编程",
        "代码",
        "算法",
        "数据结构",
        "前端",
        "后端",
        "数据库",
        "机器学习",
        "深度学习",
        "开发",
        "框架",
        "爬虫",
        "运维",
        "linux",
        "sql",
        "mysql",
        "sqlite",
        "postgresql",
        "react",
        "vue",
    ),
)

MATH = CourseType(
    key="math",
    label="数学",
    asr_model="medium",
    reasoning_effort="high",
    base_glossary=(
        "矩阵、行列式、向量、特征值、特征向量、秩、逆矩阵、转置、"
        "线性方程组、导数、积分、概率、分布、期望、方差"
    ),
    keywords=(
        "数学",
        "线性代数",
        "矩阵",
        "微积分",
        "概率",
        "统计",
        "高等数学",
        "离散数学",
        "几何",
        "方程",
        "函数",
        "导数",
        "积分",
    ),
)

LANGUAGE = CourseType(
    key="language",
    label="语言",
    asr_model="small",
    reasoning_effort="medium",
    base_glossary="",
    keywords=(
        "英语",
        "日语",
        "韩语",
        "法语",
        "德语",
        "西班牙语",
        "单词",
        "语法",
        "口语",
        "听力",
        "阅读",
        "写作",
        "雅思",
        "托福",
        "四六级",
        "cet",
    ),
)

GENERAL = CourseType(
    key="general",
    label="通识",
    asr_model="small",
    reasoning_effort=None,
    base_glossary="",
    keywords=(),
)

PROFILES: dict[str, CourseType] = {
    PROGRAMMING.key: PROGRAMMING,
    MATH.key: MATH,
    LANGUAGE.key: LANGUAGE,
    GENERAL.key: GENERAL,
}

PROFILE_CHOICES = ("auto", "programming", "math", "language", "general", "none")

# 课程标题里常见、但对 ASR 没帮助的词
_STOP_LATIN = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "course",
    "video",
    "part",
    "episode",
    "full",
    "hd",
    "p",
    "bv",
    "www",
    "com",
    "http",
    "https",
    "mp",
    "ai",
    "min",
    "max",
    "sec",
    "hour",
    "hr",
    "vs",
    "ep",
    "vol",
    "no",
    "data",
    "code",
    "file",
    "text",
    "image",
    "audio",
    "app",
    "main",
    "true",
    "false",
    "none",
    "null",
    "name",
    "id",
    "ad",
    "nice",
    "ok",
    "pc",
    "english",
    "chinese",
    "hello",
    "world",
    "please",
    "thanks",
    "right",
    "wrong",
    "first",
    "second",
    "third",
    "using",
    "value",
    "result",
    "print",
    "boss",
    "carbon",
    "flash",
    "cloud",
    "bug",
    "note",
}
_ACRONYM_ALLOW = {
    "AI",
    "API",
    "SQL",
    "CPU",
    "GPU",
    "LLM",
    "HTTP",
    "URL",
    "SDK",
    "IDE",
    "CLI",
    "PDF",
    "CSV",
    "JSON",
    "HTML",
    "CSS",
    "JS",
    "TS",
    "GPT",
    "RAG",
    "NLP",
    "CV",
    "ML",
    "DL",
    "VR",
    "AR",
    "USB",
    "IP",
    "DNS",
    "SSH",
}
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]{1,}")

# 这些词在别的学科标题里也常出现（"机器学习中的矩阵方法"），给低权重，
# 避免纯子串计分把数学课判成编程课。其它关键词仍按长度计分：越长越具体。
_BROAD_TERMS = {
    "机器学习",
    "深度学习",
    "算法",
    "数据结构",
    "框架",
    "开发",
    "代码",
}


def _keyword_hit(text: str, keyword: str) -> bool:
    """中文按子串匹配；纯英文关键词加词边界，避免 cet 命中 delete。"""
    kw = keyword.lower()
    if kw.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) is not None
    return kw in text


def _keyword_score(text: str, key: str) -> int:
    score = 0
    for kw in PROFILES[key].keywords:
        if not _keyword_hit(text, kw):
            continue
        score += 1 if kw.lower() in _BROAD_TERMS else len(kw)
    return score


@dataclass(frozen=True)
class ProfileInfo:
    key: str
    label: str
    auto: bool
    asr_model: str | None
    glossary: str
    reasoning_effort: str | None

    @property
    def summary(self) -> str:
        bits = [f"{self.label}（{'自动' if self.auto else '手动'}）"]
        if self.asr_model:
            bits.append(f"ASR {self.asr_model}")
        if self.glossary:
            bits.append(f"术语表 {len(self.glossary.split('、'))} 项")
        if self.reasoning_effort:
            bits.append(f"思考 {self.reasoning_effort}")
        return " · ".join(bits)


def infer_profile(title: str, episode_titles: list[str] | tuple[str, ...] = ()) -> str:
    """按课程标题 + 分集标题里的关键词判断课程类型。

    标题的权重远高于分集：一个 50 集的 AI 资讯合集里偶尔出现「代码/开发」，
    不应该把整门课判成编程课。只有标题没有线索时，才看分集关键词，
    并且要求足够多的命中（>= 8 分）才下结论。
    """
    title_text = (title or "").lower()
    title_scores = {key: _keyword_score(title_text, key) for key in ("programming", "math", "language")}
    if title_scores and max(title_scores.values()) > 0:
        return max(title_scores, key=title_scores.get)

    text = " ".join(episode_titles).lower()
    scores = {key: _keyword_score(text, key) for key in ("programming", "math", "language")}
    best = max(scores, key=scores.get) if scores else "general"
    return best if scores.get(best, 0) >= 8 else "general"


def _latin_parts(texts: list[str] | tuple[str, ...]):
    """从文本里切出候选英文词，过滤编号和常见噪声。"""
    for raw in _LATIN.findall(" ".join(texts)):
        # "Python+AI" 拆成两个词；C++ / C# 这种语言名保留原样
        parts = [raw] if raw.endswith(("++", "+#")) else raw.split("+")
        for part in parts:
            term = part.strip(".-")
            key = term.lower()
            if len(key) < 2 or key in _STOP_LATIN:
                continue
            # P1 / P46 / BV1... 这类编号不是术语
            if re.fullmatch(r"[a-z]\d+", key) or key.startswith("bv"):
                continue
            yield term, key


def _latin_terms(texts: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for term, key in _latin_parts(texts):
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
    return out


def _term_frequencies(texts: list[str] | tuple[str, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for term, _key in _latin_parts(texts):
        counts[term] = counts.get(term, 0) + 1
    return counts


def _join_terms(parts: list[str], limit: int) -> str:
    """按词项边界拼术语表，绝不从词中间截断（"tensorfl"）。"""
    out: list[str] = []
    used = 0
    for raw in parts:
        part = raw.strip().strip("、")
        if not part:
            continue
        extra = len(part) + (1 if out else 0)
        if used + extra > limit:
            break
        out.append(part)
        used += extra
    return "、".join(out)


def augment_glossary_from_subtitles(
    base: str,
    title: str = "",
    episode_title: str = "",
    cue_texts: list[str] | tuple[str, ...] = (),
    *,
    limit: int = 500,
) -> str:
    """从已有字幕里提取课程专名，补到标题术语表后面。

    字幕是这门课自己的用词，比网上通用术语表更贴近 ASR 的实际上下文。
    只加英文/缩写/产品名，中文通用词不在这里硬塞。
    """
    counts = _term_frequencies([title, episode_title, *cue_texts])
    if not counts:
        return base
    existing = {x.strip().lower() for x in (base or "").split("、") if x.strip()}
    # 重复出现 >=2 次的词优先；只出现一次但像专名（含大写/数字/较长）也保留
    ranked = sorted(
        counts.items(),
        key=lambda kv: (-kv[1], -len(kv[0]), kv[0].lower()),
    )
    picked: list[str] = []
    for term, n in ranked:
        key = term.lower()
        if key in existing:
            continue
        # 字幕里的英文噪声很多（ASR 会把听错的名字拼成 JMINEXHDEN）。
        # 保守规则：重复出现 >=2 次的词可收；只出现一次时只收
        # 内部有大写（ChatGPT / PyCharm）、已知缩写（GPT / API）或
        # 字母+版本号（GPT6.1）的专名。
        if n >= 2 and len(term) >= 4:
            looks_named = True
        elif term.isupper():
            looks_named = term in _ACRONYM_ALLOW
        elif any(ch.isdigit() for ch in term):
            looks_named = bool(re.fullmatch(r"[A-Z]{2,5}\d(?:\.\d+)?", term))
        else:
            looks_named = any(ch.isupper() for ch in term[1:]) and len(term) >= 3
        if not looks_named:
            continue
        picked.append(term)
        existing.add(key)
    if not picked:
        return base
    parts = [x for x in (base or "").split("、") if x.strip()] + picked
    return _join_terms(parts, limit)


def build_glossary(
    profile: str,
    title: str = "",
    episode_titles: list[str] | tuple[str, ...] = (),
    *,
    limit: int = 500,
) -> str:
    """拼一份能塞进 Whisper initial_prompt 的术语表。"""
    p = PROFILES.get(profile, GENERAL)
    parts: list[str] = [x.strip() for x in p.base_glossary.split("、") if x.strip()]
    parts.extend(_latin_terms([title, *episode_titles]))
    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return _join_terms(out, limit)


def resolve_profile(name: str | None, title: str, episode_titles: list[str] | tuple[str, ...]) -> str:
    """把 auto/none/具体类型归一成具体 key；none 返回 none。"""
    key = (name or "auto").strip().lower()
    if key in {"", "auto"}:
        return infer_profile(title, episode_titles)
    if key == "none":
        return "none"
    return key if key in PROFILES else "general"


def apply_course_profile(cfg, course, name: str | None):
    """把课程类型预设叠到 Config 上，返回 (新配置, ProfileInfo|None)。

    只覆盖"没有显式指定"的项。ASR 模型只在 balanced 档升级，
    避免用户选 draft/fast 时被悄悄改回 medium。
    """
    wanted = (name or "auto").strip().lower()
    if wanted == "none":
        return cfg, None
    key = resolve_profile(wanted, course.title, [p.title for p in course.pages])
    if key not in PROFILES:
        key = "general"
    p = PROFILES[key]
    auto = wanted in {"", "auto"}

    data = cfg.model_dump()
    changes: dict[str, object] = {}
    tier_key = cfg.quality_spec.key

    quality = dict(data.get("quality") or {})
    overrides = dict(quality.get("overrides") or {})
    if (
        tier_key == "balanced"
        and "asr_model" not in overrides
        and p.asr_model
        and p.asr_model != cfg.quality_spec.asr_model
    ):
        overrides["asr_model"] = p.asr_model
        changes["asr_model"] = p.asr_model
    quality["overrides"] = overrides
    data["quality"] = quality

    asr = dict(data.get("asr") or {})
    mode = str(asr.get("glossary_mode") or "title+subtitle")
    glossary = ""
    if mode in {"title", "title+subtitle"}:
        glossary = build_glossary(key, course.title, [p.title for p in course.pages])
    if glossary and not str(asr.get("initial_prompt") or "").strip():
        asr["initial_prompt"] = glossary
        changes["glossary"] = glossary
    data["asr"] = asr

    llm = dict(data.get("llm") or {})
    if p.reasoning_effort and tier_key in {"balanced", "thorough"} and not llm.get("reasoning_effort"):
        llm["reasoning_effort"] = p.reasoning_effort
        changes["reasoning_effort"] = p.reasoning_effort
    data["llm"] = llm

    data["course_profile"] = key
    data["base_dir"] = str(cfg.base_dir)
    from .config import Config

    new_cfg = Config(**data)
    info = ProfileInfo(
        key=key,
        label=p.label,
        auto=auto,
        asr_model=changes.get("asr_model") if isinstance(changes.get("asr_model"), str) else None,
        glossary=changes.get("glossary") if isinstance(changes.get("glossary"), str) else "",
        reasoning_effort=(
            changes.get("reasoning_effort") if isinstance(changes.get("reasoning_effort"), str) else None
        ),
    )
    return new_cfg, info
