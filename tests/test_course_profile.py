"""课程类型预设：识别、术语表、与显式选项的优先级。"""

from __future__ import annotations

from transnote.config import Config
from transnote.course_profile import apply_course_profile, build_glossary, infer_profile
from transnote.domain.models import Course, Page


def _course(title: str, episodes: list[str] | None = None) -> Course:
    return Course(
        id="BVx",
        source_url="u",
        bvid="BVx",
        title=title,
        up_name="up",
        cover_url="",
        structure="pages",
        pages=[
            Page(cid=i, page=i, title=t, duration_ms=60_000)
            for i, t in enumerate(episodes or ["第一讲"], start=1)
        ],
    )


def test_infer_programming_and_glossary() -> None:
    course = _course(
        "黑马程序员Python+AI零基础入门到大神全套视频课程",
        ["01. Python启航-初识Python", "46. 核心语法-数据容器-元组tuple"],
    )
    assert infer_profile(course.title, [p.title for p in course.pages]) == "programming"
    glossary = build_glossary("programming", course.title, [p.title for p in course.pages])
    assert "Python" in glossary
    assert "tuple" in glossary
    assert len(glossary) <= 500
    assert glossary.count("Python") == 1


def test_subtitle_glossary_adds_course_specific_terms() -> None:
    from transnote.course_profile import augment_glossary_from_subtitles

    base = "Python、PyCharm"
    merged = augment_glossary_from_subtitles(
        base,
        "Python 编程课",
        "元组",
        [
            "打开 PyCharm 新建项目",
            "这里用 tuple 保存数据",
            "tuple 是不可变的",
            "20min 后我们看 P1",
            "English name id nice CHINESE",
        ],
    )
    assert "tuple" in merged
    for junk in ("min", "P1", "name", "id", "nice", "English", "CHINESE"):
        assert junk not in merged.split("、"), junk
    assert merged.count("PyCharm") == 1
    assert len(merged) <= 500


def test_glossary_truncates_on_term_boundary() -> None:
    """limit 只能砍完整词项，不能留下 "tensorfl" 这种半截词。"""
    glossary = build_glossary("programming", "TensorFlow 课程", limit=19)
    assert glossary == "Python、PyCharm、变量"
    assert all(term.strip() for term in glossary.split("、"))


def test_profile_respects_glossary_mode() -> None:
    course = _course("Python 编程课", ["Python 基础"])
    cfg = Config(quality={"profile": "balanced"}, asr={"glossary_mode": "off"})
    new, info = apply_course_profile(cfg, course, "programming")
    assert info is not None
    assert new.asr.initial_prompt is None
    assert new.quality_spec.asr_model == "medium"

    cfg2 = Config(quality={"profile": "balanced"}, asr={"glossary_mode": "title"})
    new2, _ = apply_course_profile(cfg2, course, "programming")
    assert "Python" in (new2.asr.initial_prompt or "")

    cfg3 = Config(quality={"profile": "balanced"}, asr={"glossary_mode": "subtitle"})
    new3, _ = apply_course_profile(cfg3, course, "programming")
    assert new3.asr.initial_prompt is None


def test_infer_math_language_and_general() -> None:
    math = _course("【矩阵】入门到精通！线性代数", ["矩阵运算", "行列式"])
    assert infer_profile(math.title, [p.title for p in math.pages]) == "math"

    # "机器学习" 里也带技术词，但标题落点是矩阵方法，应判数学而不是编程
    matrix = _course("机器学习中的矩阵方法", ["特征值分解", "矩阵求导"])
    assert infer_profile(matrix.title, [p.title for p in matrix.pages]) == "math"

    ai_code = _course("Python 机器学习实战：从数据处理到模型部署", [])
    assert infer_profile(ai_code.title, [p.title for p in ai_code.pages]) == "programming"

    # 英文词边界不应把 MySQL 里的 sql 漏掉
    mysql = _course("MySQL 实战", [])
    assert infer_profile(mysql.title, [p.title for p in mysql.pages]) == "programming"

    lang = _course("零基础英语语法课", ["一般现在时", "单词记忆"])
    assert infer_profile(lang.title, [p.title for p in lang.pages]) == "language"

    general = _course("影视飓风 1800 万粉丝 Q&A", ["第一期 Q&A"])
    assert infer_profile(general.title, [p.title for p in general.pages]) == "general"

    # 50 集 AI 资讯合集里偶尔出现「代码」，不能把整门课判成编程
    news = _course(
        "54分钟提速变8分钟！Gemini 4 Hydrogen 实测，效果跟得上吗？",
        ["实测", "代码生成对比", "前端工具", "日常使用"],
    )
    assert infer_profile(news.title, [p.title for p in news.pages]) == "general"


def test_balanced_programming_upgrades_asr_and_glossary() -> None:
    cfg = Config(
        quality={"profile": "balanced"},
        asr={"initial_prompt": None},
        llm={"reasoning_effort": None},
    )
    course = _course("Python 编程课", ["Python 基础", "元组 tuple"])
    new, info = apply_course_profile(cfg, course, "auto")
    assert info is not None
    assert info.key == "programming"
    assert new.quality_spec.asr_model == "medium"
    assert "Python" in (new.asr.initial_prompt or "")
    assert "tuple" in (new.asr.initial_prompt or "")
    assert new.llm.reasoning_effort == "high"


def test_draft_keeps_fast_model_but_gets_glossary() -> None:
    """选 draft 就是明确要快，不能被课程预设悄悄换成 medium。"""
    cfg = Config(quality={"profile": "draft"}, asr={"initial_prompt": None})
    course = _course("Python 编程课", ["Python 基础"])
    new, info = apply_course_profile(cfg, course, "auto")
    assert info is not None
    assert new.quality_spec.asr_model == "tiny"
    assert "Python" in (new.asr.initial_prompt or "")


def test_explicit_options_win_over_profile() -> None:
    cfg = Config(
        quality={"profile": "balanced", "overrides": {"asr_model": "small"}},
        asr={"initial_prompt": "我自己的术语表"},
        llm={"reasoning_effort": "low"},
    )
    course = _course("Python 编程课", ["Python 基础"])
    new, info = apply_course_profile(cfg, course, "programming")
    assert info is not None
    assert new.quality_spec.asr_model == "small"
    assert new.asr.initial_prompt == "我自己的术语表"
    assert new.llm.reasoning_effort == "low"


def test_general_does_not_add_an_asr_override() -> None:
    cfg = Config(quality={"profile": "balanced"}, asr={"initial_prompt": None})
    course = _course("影视飓风 1800 万粉丝 Q&A", ["第一期 Q&A"])
    new, info = apply_course_profile(cfg, course, "auto")
    assert info is not None
    assert info.key == "general"
    assert "asr_model" not in new.quality.overrides
    assert new.quality_spec.asr_model == "small"


def test_none_profile_changes_nothing() -> None:
    cfg = Config(quality={"profile": "balanced"}, asr={"initial_prompt": None})
    course = _course("Python 编程课", ["Python 基础"])
    new, info = apply_course_profile(cfg, course, "none")
    assert info is None
    assert new is cfg


def test_balanced_alias_gets_the_same_profile_upgrade() -> None:
    """配置里写 default/standard 等别名时，课程预设仍应识别为标准档。"""
    cfg = Config(quality={"profile": "default"}, asr={"initial_prompt": None})
    course = _course("Python 编程课", ["Python 基础"])
    new, info = apply_course_profile(cfg, course, "programming")
    assert info is not None
    assert new.quality_spec.key == "balanced"
    assert new.quality_spec.asr_model == "medium"
    assert new.llm.reasoning_effort == "high"
