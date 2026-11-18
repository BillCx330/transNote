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
        "python", "java", "javascript", "typescript", "c++", "c语言", "go语言",
        "编程", "代码", "算法", "数据结构", "前端", "后端", "数据库", "机器学习",
        "深度学习", "开发", "框架", "爬虫", "运维", "linux", "sql", "react", "vue",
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
        "数学", "线性代数", "矩阵", "微积分", "概率", "统计", "高等数学",
        "离散数学", "几何", "方程", "函数", "导数", "积分",
    ),
)

LANGUAGE = CourseType(
    key="language",
    label="语言",
    asr_model="small",
    reasoning_effort="medium",
    base_glossary="",
    keywords=(
        "英语", "日语", "韩语", "法语", "德语", "西班牙语", "单词", "语法",
        "口语", "听力", "阅读", "写作", "雅思", "托福", "四六级", "cet",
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
    "the", "and", "for", "with", "from", "course", "video", "part", "episode",
    "full", "hd", "p", "bv", "www", "com", "http", "https", "mp", "ai",
    "min", "max", "sec", "hour", "hr", "vs", "ep", "vol", "no",
}
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]{1,}")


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
    title_scores = {
        key: sum(len(kw) for kw in PROFILES[key].keywords if kw.lower() in title_text)
        for key in ("programming", "math", "language")
    }
    if title_scores and max(title_scores.values()) > 0:
        return max(title_scores, key=title_scores.get)

    text = " ".join(episode_titles).lower()
    scores: dict[str, int] = {}
    for key in ("programming", "math", "language"):
        hits = [kw for kw in PROFILES[key].keywords if kw.lower() in text]
        # 长关键词更有区分度（"线性代数" 比 "函数" 更可信）
        scores[key] = sum(len(kw) for kw in hits)
    best = max(scores, key=scores.get) if scores else "general"
    return best if scores.get(best, 0) >= 8 else "general"


def _latin_terms(texts: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in _LATIN.findall(" ".join(texts)):
        # "Python+AI" 拆成两个词；C++ / C# 这种语言名保留原样
        parts = [raw] if raw.endswith(("++", "+#")) else raw.split("+")
        for part in parts:
            key = part.lower().strip(".-")
            if len(key) < 2 or key in _STOP_LATIN or key in seen:
                continue
            # P1 / P46 / BV1... / 20min 这类编号和时长不是术语
            if re.fullmatch(r"[a-z]\d+", key) or key.startswith("bv"):
                continue
            seen.add(key)
            out.append(part)
    return out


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
    text = "、".join(out)
    return text[:limit].rstrip("、")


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

    quality = dict(data.get("quality") or {})
    overrides = dict(quality.get("overrides") or {})
    if (
        cfg.quality.profile == "balanced"
        and "asr_model" not in overrides
        and p.asr_model
        and p.asr_model != cfg.quality_spec.asr_model
    ):
        overrides["asr_model"] = p.asr_model
        changes["asr_model"] = p.asr_model
    quality["overrides"] = overrides
    data["quality"] = quality

    asr = dict(data.get("asr") or {})
    glossary = build_glossary(key, course.title, [p.title for p in course.pages])
    if glossary and not str(asr.get("initial_prompt") or "").strip():
        asr["initial_prompt"] = glossary
        changes["glossary"] = glossary
    data["asr"] = asr

    llm = dict(data.get("llm") or {})
    if (
        p.reasoning_effort
        and cfg.quality.profile in {"balanced", "thorough"}
        and not llm.get("reasoning_effort")
    ):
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
            changes.get("reasoning_effort")
            if isinstance(changes.get("reasoning_effort"), str)
            else None
        ),
    )
    return new_cfg, info
