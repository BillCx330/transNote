"""笔记质检指标：只锁确定性判断，不评价"写得好不好"。

这些指标是跨版本比较的依据（改提示词/改分段策略后跑同几集对比），
所以口径必须稳定：同一份输入永远得到同一组数字。
"""

from __future__ import annotations

from transnote.domain.models import Section, Segment
from transnote.summarize.quality import analyze


def _seg(sid: str, text: str, start: int = 0, flags: list[str] | None = None) -> Segment:
    return Segment(
        id=sid, start_ms=start, end_ms=start + 10_000, text=text, source="asr",
        flags=flags or [],
    )


def _sections() -> tuple[list[Section], list[Segment]]:
    det = "行列式 行列式 行列式 的计算 计算 计算 展开 展开 展开 余子式 余子式 代数余子式 代数余子式"
    rank = "特征值 特征值 特征向量 特征向量 矩阵 矩阵 对角化 对角化 相似 相似 迹 迹"
    segs = [
        _seg("a1", det * 2, 0),
        _seg("a2", det * 2, 10_000),
        _seg("b1", rank * 2, 20_000),
        _seg("b2", rank * 2, 30_000),
    ]
    secs = [
        Section(id="s1", idx=1, title="行列式的计算", start_ms=0, end_ms=20_000,
                seg_ids=["a1", "a2"], source="view_point"),
        Section(id="s2", idx=2, title="特征值与对角化", start_ms=20_000, end_ms=40_000,
                seg_ids=["b1", "b2"], source="view_point"),
    ]
    return secs, segs


GOOD_NOTE = """## 1. 📦 行列式的计算

行列式按第一行展开，用代数余子式逐项相乘再相加。余子式是划掉某行某列后的行列式。

## 2. 🧮 特征值与对角化

特征值满足 Ax=λx；特征向量张成特征空间。矩阵可对角化当且仅当有足够多的线性无关特征向量，
相似变换不改变迹与行列式。
"""

PARTIAL_NOTE = """## 1. 📦 行列式的计算

行列式按第一行展开，用代数余子式逐项相乘再相加。余子式是划掉某行某列后的行列式。
"""


def test_clean_note_scores_full_coverage():
    secs, segs = _sections()
    r = analyze(GOOD_NOTE, sections=secs, segments=segs, plan_sections=2)
    assert r.sections == 2
    assert r.coverage == 1.0
    assert r.missing_sections == []
    assert r.duplicate_ratio == 0.0
    assert r.emoji_headings == 2
    assert r.warnings == []


def test_missing_section_is_detected():
    secs, segs = _sections()
    r = analyze(PARTIAL_NOTE, sections=secs, segments=segs, plan_sections=2)
    assert "特征值与对角化" in r.missing_sections
    assert r.coverage == 0.5
    assert any("漏写" in w for w in r.warnings)


def test_duplicate_paragraphs_are_flagged():
    para = (
        "矩阵可对角化当且仅当有足够多的线性无关特征向量，相似变换不改变迹与行列式，"
        "这一点在计算高次幂时非常有用。"
    )
    note = f"## 1. 对角化\n\n{para}\n\n## 2. 幂运算\n\n{para}\n\n## 3. 小结\n\n{para}\n"
    secs, segs = _sections()
    r = analyze(note, sections=secs, segments=segs)
    assert r.duplicate_ratio >= 0.5
    assert any("复述" in w for w in r.warnings)


def test_emoji_and_length_ratio_warnings():
    secs, segs = _sections()
    note = "## 1. 行列式\n\n短。\n\n## 2. 特征值\n\n短。\n"
    r = analyze(note, sections=secs, segments=segs)
    assert r.emoji_headings == 0
    assert any("emoji" in w for w in r.warnings)
    assert r.char_ratio < 0.12
    assert any("篇幅" in w for w in r.warnings)


def test_fewer_sections_than_plan_is_flagged():
    secs, segs = _sections()
    r = analyze(GOOD_NOTE, sections=secs, segments=segs, plan_sections=5)
    assert any("小节数" in w for w in r.warnings)


def test_code_block_is_ignored_by_duplicate_check():
    code = "```python\n" + "print('x')\n" * 30 + "```"
    note = f"## 1. 代码\n\n{code}\n\n## 2. 说明\n\n" + "这是一段与代码无关的说明文字，" * 4
    secs, segs = _sections()
    r = analyze(note, sections=secs, segments=segs)
    assert r.duplicate_ratio == 0.0


def test_noise_segments_do_not_dilute_coverage():
    secs, segs = _sections()
    noisy = segs + [_seg("n1", "嗯嗯啊啊" * 20, 40_000, ["noise"])]
    base = analyze(GOOD_NOTE, sections=secs, segments=segs)
    with_noise = analyze(GOOD_NOTE, sections=secs, segments=noisy)
    assert with_noise.coverage == base.coverage
    assert with_noise.char_ratio <= base.char_ratio


def test_analyze_handles_empty_inputs():
    r = analyze("")
    assert r.sections == 0 and r.coverage == 1.0
    r2 = analyze("## 1. 标题\n\n正文。", sections=[], segments=[])
    assert r2.sections == 1
    assert r2.missing_sections == []


def test_ascii_word_fragments_are_not_keywords():
    """英文被 ASR 听成陌生词时，不能把 CELINE 切成 CE/EL/LI 当关键词。"""
    from transnote.summarize.quality import _top_terms

    segs = [
        _seg("a1", "微软公布了 CELINE 的模型 " * 8, 0),
        _seg("a2", "CELINE 的功能 功能 将会 加入 加入", 10_000),
    ]
    terms = _top_terms(segs)
    assert terms
    assert not [t for t in terms if t.isascii()]


def test_single_section_has_no_coverage_verdict():
    """只有一节时覆盖率没有区分力，不能报 0% 假警报。"""
    segs = [
        _seg("a1", "这是一段很长的讲稿，讲了矩阵的秩和线性方程组的关系，也讲了怎么求基础解系。" * 3, 0),
        _seg("a2", "接着讲特征值和特征向量，以及相似对角化的条件。" * 3, 10_000),
    ]
    sec = Section(id="s1", idx=1, title="全文", start_ms=0, end_ms=20_000,
                  seg_ids=["a1", "a2"], source="view_point")
    r = analyze("## 1. 别的完全不相关的内容\n\n随便写点东西。", sections=[sec], segments=segs)
    assert r.coverage == 1.0
    assert r.missing_sections == []


def test_over_expansion_is_flagged():
    """1 分钟新闻的转写 300 字、笔记 3000 字：多出来的是模型自己的知识。"""
    segs = [_seg("a1", "微软发布了新功能" * 30, 0)]
    note = "## 1. 背景\n\n" + ("这是模型补充的行业背景知识，原文并没有讲。" * 200)
    r = analyze(note, segments=segs)
    assert r.char_ratio > 3
    assert any("补写过多" in w for w in r.warnings)


def test_moderate_expansion_on_short_transcript_is_not_flagged():
    """1 分钟讲稿写 2000 字属于结构化开销，不该天天报警。"""
    segs = [_seg("a1", "微软发布了新功能" * 20, 0)]        # 160 字
    note = "## 1. 概览\n\n" + ("结构化说明与步骤。" * 100)   # 约 900 字
    r = analyze(note, segments=segs)
    assert r.char_ratio > 3
    assert not any("补写过多" in w for w in r.warnings)


def test_frontmatter_is_not_counted_as_body():
    """生成时算的是草稿、事后从 note.md 重算时带 frontmatter，两者必须一致。"""
    body = "## 1. 标题\n\n" + "正文内容。" * 20
    with_fm = "---\ntitle: x\ncoverage: 0.9\n---\n\n" + body
    assert analyze(with_fm).chars == analyze(body).chars
    assert analyze(with_fm).sections == analyze(body).sections


def test_structure_checks_catch_broken_markdown():
    md = (
        "## 1. 代码\n\n```python\nprint(1)\n```\n\n"
        "## 2. 空小节\n\n"
        "## 3. 公式\n\n$$a+b\n\n"
        "## 3. 公式\n\n重复标题\n"
    )
    r = analyze(md)
    joined = "；".join(r.warnings)
    assert "空小节" in joined
    assert "$$" in joined
    assert "重复小节标题" in joined
    assert r.structure["dup_headings"] == 1


def test_unclosed_code_fence_is_flagged():
    md = "## 1. 代码没闭合\n\n```python\nprint(1)\n"
    r = analyze(md)
    assert any("代码围栏未闭合" in w for w in r.warnings)


def test_low_conf_ratio_is_warned():

    segs = [
        _seg(f"a{i}", "这是一句转写内容 " * 4, i * 1000, ["low_conf"] if i < 4 else [])
        for i in range(6)
    ]
    r = analyze("## 1. 内容\n\n正文。", segments=segs)
    assert any("置信度" in w for w in r.warnings)


def test_list_heavy_note_flags_duplicate_metric_as_not_applicable():
    md = "## 1. 📋 问答\n\n" + "\n".join(
        f"- 这是第 {i} 条回答，内容足够长，用于说明列表型笔记不适合用段落重复率判断。"
        for i in range(24)
    )
    r = analyze(md)
    assert r.paragraphs == 0
    assert any("重复检测不适用" in w for w in r.warnings)
