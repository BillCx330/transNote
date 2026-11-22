"""笔记质检指标：只锁确定性判断，不评价"写得好不好"。

这些指标是跨版本比较的依据（改提示词/改分段策略后跑同几集对比），
所以口径必须稳定：同一份输入永远得到同一组数字。
"""

from __future__ import annotations

from transnote.domain.models import Section, Segment
from transnote.summarize.quality import analyze
from transnote.summarize.schema import NotePlan, PlanSection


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


def test_moderate_duplicate_is_soft_not_blocking():
    """15–30% 的复述先让审校判断；只有严重复述才硬拦。"""
    p1 = "第一段讲行列式按行展开，用代数余子式逐项计算，并说明每一项的符号是怎么确定的，这一步很关键。"
    p2 = "第二段讲矩阵可对角化的条件，要求有足够多的线性无关特征向量，并说明重根怎么处理。"
    p3 = "第三段讲相似变换不改变迹与行列式，举例说明计算高次幂时如何先对角化再化简，可以减少很多计算。"
    p4 = "第四段讲特征值的几何意义，以及特征向量张成特征空间，并区分可对角化与不可对角化。"
    p5 = p2
    note = "## 1. 复习\n\n" + "\n\n".join([p1, p2, p3, p4, p5])
    r = analyze(note)
    assert 0.15 <= r.duplicate_ratio < 0.30
    assert any("复述" in w for w in r.warnings)
    assert not any("复述" in w for w in r.hard_warnings)


def test_emoji_and_length_ratio_warnings():
    secs, segs = _sections()
    note = "## 1. 行列式\n\n短。\n\n## 2. 特征值\n\n短。\n"
    r = analyze(note, sections=secs, segments=segs)
    assert r.emoji_headings == 0
    assert any("emoji" in w for w in r.warnings)
    assert r.char_ratio < 0.12
    assert any("篇幅" in w for w in r.warnings)


def test_fewer_sections_than_plan_is_soft_warning():
    """相邻知识点可以合法合并；小节数少不等于漏写，不能硬拦。"""
    secs, segs = _sections()
    r = analyze(GOOD_NOTE, sections=secs, segments=segs, plan_sections=5)
    assert any("小节数" in w for w in r.warnings)
    assert not any("小节数" in w for w in r.hard_warnings)


def test_coverage_accepts_matching_heading_even_with_noisy_terms():
    secs, segs = _sections()
    note = (
        "## 1. 📦 行列式的计算\n\n这一节按标题已对上，正文措辞与转写不完全一致。\n\n"
        "## 2. 🧮 特征值与对角化\n\n这一节也按标题对上，避免 ASR 噪声误报。\n"
    )
    r = analyze(note, sections=secs, segments=segs)
    assert r.coverage == 1.0
    assert r.missing_sections == []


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


def test_raw_transcript_details_are_not_counted_as_body():
    """include_raw_subtitle 附加的整段转写不属于正文，不能抬高字数/重复度。"""
    body = "## 1. 📦 元组\n\n元组用小括号定义，一旦创建就不能修改。\n"
    raw = (
        "<details>\n<summary>原始转写（2 段）</summary>\n\n"
        "元组用小括号定义。\n元组不能修改。\n\n</details>\n"
    )
    plain = analyze(body)
    with_raw = analyze(body + "\n" + raw)
    assert with_raw.chars == plain.chars
    assert with_raw.paragraphs == plain.paragraphs
    assert with_raw.duplicate_ratio == plain.duplicate_ratio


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


def test_code_only_section_is_not_empty():
    """只放代码块的“示例”小节是合法结构，不能判成空小节。"""
    note = "## 1. 示例\n\n```python\nprint('hello')\n```\n"
    r = analyze(note)
    assert not any("空小节" in w for w in r.warnings)
    assert not any("空小节" in w for w in r.hard_warnings)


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


def _plan_fixture() -> tuple[NotePlan, list[Segment]]:
    det = "行列式 行列式 按行展开 按行展开 代数余子式 代数余子式 计算 计算 余子式"
    eig = "特征值 特征值 特征向量 特征向量 矩阵 矩阵 对角化 对角化 相似 相似 迹"
    segs = [
        _seg("p1", det, 0),
        _seg("p2", det, 10_000),
        _seg("p3", eig, 20_000),
        _seg("p4", eig, 30_000),
    ]
    plan = NotePlan(sections=[
        PlanSection(title="行列式的计算", role="定义", from_line=1, to_line=2),
        PlanSection(title="特征值与对角化", role="规则", from_line=3, to_line=4),
    ])
    return plan, segs


def test_hard_and_soft_warnings_are_separated():
    para = (
        "矩阵可对角化当且仅当有足够多的线性无关特征向量，相似变换不改变迹与行列式，"
        "这一点在计算高次幂时非常有用。"
    )
    note = f"## 1. 📦 对角化\n\n{para}\n\n## 2. 🧮 幂运算\n\n{para}\n\n## 3. 📝 小结\n\n{para}\n"
    dup = analyze(note)
    assert any("复述" in w for w in dup.hard_warnings)
    assert any("复述" in w for w in dup.warnings)

    soft = analyze("## 1. 标题\n\n" + "这是一段足够长的正文内容，用于触发段落统计。" * 3)
    assert any("emoji" in w for w in soft.warnings)
    assert soft.hard_warnings == []

    broken = analyze("## 1. 代码\n\n```python\nprint(1)\n")
    assert any("代码围栏未闭合" in w for w in broken.hard_warnings)


def test_plan_section_keeps_from_to_roundtrip():
    plan = NotePlan.from_dict(
        {
            "content_type": "math",
            "sections": [
                {"title": "行列式", "role": "定义", "hint": "展开", "from": "1", "to": 2},
            ],
        }
    )
    assert plan.sections[0].from_line == 1
    assert plan.sections[0].to_line == 2
    dumped = plan.to_dict()["sections"][0]
    assert dumped["from"] == 1 and dumped["to"] == 2


def test_plan_knowledge_point_coverage_flags_missing_point():
    plan, plan_segs = _plan_fixture()
    note = (
        "## 1. 📦 行列式的计算\n\n"
        "行列式按行展开，用代数余子式逐项计算，余子式是划掉行列后的行列式。\n"
    )
    r = analyze(note, plan=plan, plan_segments=plan_segs)
    assert r.missing_plan_sections == ["特征值与对角化"]
    assert any("疑似漏写知识点" in w and "特征值与对角化" in w for w in r.warnings)
    assert any("疑似漏写知识点" in w for w in r.hard_warnings)


def test_plan_coverage_accepts_title_match_when_asr_terms_are_noisy():
    """知识点标题已在笔记里出现时，不因 ASR 关键词命中率低而误报漏写。"""
    plan = NotePlan(
        sections=[
            PlanSection(title="行列式的计算", role="定义", from_line=1, to_line=1),
            PlanSection(title="PyCharm 缩进与复制快捷键", role="步骤", from_line=2, to_line=3),
        ]
    )
    det = "行列式 按行展开 代数余子式 计算 余子式"
    noisy = [
        _seg("p2", "这一块是不是有大量的缩进啊 唉我想把它顶到最前面 顶格对齐", 10_000),
        _seg("p3", "你按你的制表符 也就是这个 table 键 它是往后走", 20_000),
    ]
    plan_segs = [_seg("p1", det, 0)] + noisy
    note = (
        "## 1. 📦 行列式的计算\n\n按行展开，用代数余子式逐项计算。\n\n"
        "## 2. ⌨️ PyCharm 缩进与复制快捷键\n\n"
        "选中多行后按 Tab，按 Shift+Tab 顶格对齐；按 Ctrl+D 复制当前行。\n"
    )
    r = analyze(note, plan=plan, plan_segments=plan_segs)
    assert r.missing_plan_sections == []


def test_plan_coverage_strips_teacher_prefix_and_role_suffix():
    plan = NotePlan(
        sections=[
            PlanSection(title="行列式的计算", from_line=1, to_line=1),
            PlanSection(title="老师补充：编辑器与AI提效", from_line=2, to_line=2),
        ]
    )
    segs = [
        _seg("p1", "行列式 按行展开 代数余子式 计算", 0),
        _seg("p2", "编辑器 缩进 快捷键 提效", 10_000),
    ]
    note = (
        "## 1. 📦 行列式的计算\n\n按行展开，用代数余子式计算。\n\n"
        "## 2. 🧑‍🏫 编辑器与 AI 提效［延伸］\n\nTab 缩进，Shift+Tab 顶格。\n"
    )
    r = analyze(note, plan=plan, plan_segments=segs)
    assert r.missing_plan_sections == []


def test_plan_knowledge_point_coverage_accepts_covered_note():
    plan, plan_segs = _plan_fixture()
    note = (
        "## 1. 📦 行列式的计算\n\n"
        "行列式按行展开，用代数余子式逐项计算，余子式是划掉行列后的行列式。\n\n"
        "## 2. 🧮 特征值与对角化\n\n"
        "特征值满足 Ax=λx，特征向量张成特征空间，矩阵可对角化，相似变换不改变迹。\n"
    )
    r = analyze(note, plan=plan, plan_segments=plan_segs)
    assert r.missing_plan_sections == []
    assert not any("知识点" in w for w in r.warnings)


def test_plan_coverage_single_point_has_no_verdict():
    """只有一个可检查的知识点时，覆盖检查没有区分力，不能报假警报。"""
    segs = [_seg("p1", "行列式 行列式 按行展开 按行展开 代数余子式 代数余子式", 0)]
    plan = NotePlan(sections=[PlanSection(title="行列式的计算", from_line=1, to_line=1)])
    r = analyze("## 1. 📦 别的\n\n完全没有提到规划里的内容。", plan=plan, plan_segments=segs)
    assert r.missing_plan_sections == []
    assert not any("知识点" in w for w in r.warnings)


def test_evidence_missing_from_transcript_is_flagged():
    note = "## 1. 📦 更新\n\nOpenAI 发布了 GPT-4 Turbo，准确率提升到 80%。\n"
    segs = [_seg("t1", "今天我们讲模型更新和准确率提升。", 0)]
    r = analyze(note, segments=segs)
    assert "GPT-4" in r.unsupported_evidence
    assert "Turbo" in r.unsupported_evidence
    assert "80%" in r.unsupported_evidence
    assert any("找不到依据" in w for w in r.warnings)
    assert not any("找不到依据" in w for w in r.hard_warnings)


def test_evidence_present_in_visual_is_not_flagged():
    note = "## 1. 📦 更新\n\nGPT-4 Turbo 的准确率提升到 80%。\n"
    r = analyze(
        note,
        segments=[_seg("t1", "今天我们讲模型更新。", 0)],
        visual="画面文字：GPT-4 Turbo，准确率 80%",
    )
    assert r.unsupported_evidence == []
    assert not any("找不到依据" in w for w in r.warnings)


def test_computed_decimals_and_shortcut_names_are_not_evidence_claims():
    """计算输出和编辑器快捷键不是“事实主张”，不应要求转写佐证。"""
    note = (
        "## 1. 📦 浮点格式\n\n"
        "`275 / 3` 输出 91.66666666666667，保留一位小数得到 91.7。\n\n"
        "按 Tab 缩进，Shift+Tab 顶格，Ctrl+D 复制当前行；f-string 写法见代码。\n"
    )
    r = analyze(note, segments=[_seg("t1", "我们用除法算平均分，然后格式化输出。", 0)])
    assert r.unsupported_evidence == []


def test_code_only_tokens_are_not_evidence_claims():
    note = (
        "## 1. 📦 示例\n\n"
        "```text\nGPT-4 Turbo 80%\n```\n\n"
        "正文把 `GPT-4` 写在行内代码里，只是举例。\n"
    )
    r = analyze(note)
    assert r.unsupported_evidence == []


def test_links_urls_and_visual_sections_are_not_evidence_claims():
    note = (
        "## 1. 📦 更新\n\n"
        "[GPT-4 发布说明](https://example.com/GPT-4) 与 ![截图](https://example.com/x.png) 见原文。\n\n"
        "## 🖼 画面摘录\n\nGPT-4 Turbo 80%\n\n"
        "## ⏱ 时间轴\n\n0:00 开场\n"
    )
    r = analyze(note)
    assert r.unsupported_evidence == []


def test_raw_transcript_math_and_anchors_are_not_evidence_claims():
    """模板附带的原始转写、公式变量和锚点不是"笔记里的事实主张"。"""
    note = (
        "## 1. 📦 矩阵\n\n"
        '<a id="sec_01"></a>\n\n'
        "未知数 $x_1,x_2$ 写成 $$\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$。\n\n"
        "<details><summary>原始转写</summary>\n\n"
        "ASR 把 Copilot 听成 CELINE，把 GPT-4 Turbo 听成 GB14top，准确率 80%。\n\n"
        "</details>\n"
    )
    r = analyze(note, segments=[_seg("t1", "矩阵与行列式", 0)])
    assert r.unsupported_evidence == []


def test_common_platform_and_editor_terms_are_not_evidence_gaps():
    """平台名、IDE 名和键名是通用背景，不该要求老师在转写里逐字念过。"""
    note = (
        "## 1. 📦 编辑器\n\n"
        "在 Windows、Linux、macOS 上使用 JetBrains IDE；VSCode、Vim 也能完成。\n"
        "macOS 上的 Command / Option 键与 Windows 的 Ctrl / Alt 对应。\n"
    )
    r = analyze(note, segments=[_seg("t1", "这里只讲 PyCharm 的补全", 0)])
    assert r.unsupported_evidence == []


def test_old_evidence_tokens_are_filtered_by_current_allowlist():
    from transnote.summarize.quality import filter_evidence_tokens

    assert filter_evidence_tokens(
        ["JetBrains", "IDE", "Windows", "Linux", "macOS", "Command", "VSCode", "Vim", "GPT-4"]
    ) == ["GPT-4"]


def test_over_expansion_is_soft_not_a_convergence_blocker():
    """歌词解读/视觉拆解天然比稀疏转写长，不能把它当成必须打回的硬告警。"""
    segs = [_seg("a1", "微软发布了新功能" * 30, 0)]
    note = "## 1. 背景\n\n" + ("这是模型补充的行业背景知识，原文并没有讲。" * 200)
    r = analyze(note, segments=segs)
    assert any("补写过多" in w for w in r.warnings)
    assert not any("补写过多" in w for w in r.hard_warnings)
