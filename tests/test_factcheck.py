"""事实核查层：claim 抽取、证据验证、作者补充/纠正边界。"""

from __future__ import annotations

from transnote.domain.models import Segment
from transnote.factcheck import Claim, ClaimCheck, FactReport, SourceIndex, audit_note, normalize_text
from transnote.factcheck.claims import _claims_from_note, extract_claims
from transnote.factcheck.verify import verify_claims


class FakeFactClient:
    def __init__(
        self,
        claims: list[dict] | None = None,
        checks: list[dict] | None = None,
        patches: list[dict] | None = None,
    ):
        self.claims = list(claims or [])
        self.checks = list(checks or [])
        self.patches = list(patches or [])
        self.calls: list[str] = []
        self.efforts: list[str | None] = []

    def chat_json(self, system: str, user: str, *, max_tokens: int = 3000, reasoning_effort=None) -> dict:
        self.calls.append(user)
        self.efforts.append(reasoning_effort)
        if "事实声明抽取器" in system:
            return {"claims": self.claims}
        if "定向修复器" in system:
            return {"patches": self.patches}
        return {"checks": self.checks}


def _seg(i: int, text: str) -> Segment:
    return Segment(id=f"t{i}", start_ms=i * 1000, end_ms=i * 1000 + 900, text=text, source="asr")


def test_normalize_keeps_code_and_numbers():
    assert normalize_text("Ctrl+R，打开 12.5% 的 show2.py") == "ctrl+r打开12.5%的show2.py"


def test_index_finds_exact_and_specific_tokens():
    idx = SourceIndex.from_texts(
        [{"text": "老师演示了 show2.py 第 12 行，输出 44.67W。"}],
        visual_text="画面显示 GPT-4 Turbo",
    )
    assert idx.has_text("show2.py 第 12 行")
    hits = idx.search("show2.py 第 12 行")
    assert hits and hits[0].exact


def test_extract_claims_rejects_quotes_not_in_note():
    client = FakeFactClient(
        claims=[{"quote": "笔记里没有的句子", "relation": "video_specific", "scope": "video"}]
    )
    # 没有合法 claim 时走确定性兜底；这条兜底不会凭空生成这句话。
    claims = extract_claims(client, "## 1. 内容\n\n这是一段普通正文。")
    assert claims == []


def test_deterministic_fallback_does_not_treat_platform_names_as_video_facts():
    claims = _claims_from_note("在 Windows、Linux、macOS 上使用 JetBrains IDE 和 VSCode。")
    assert claims == []


def test_code_blocks_and_inline_images_are_not_claims():
    note = (
        "## 1. 示例\n\n"
        "```python\nprint('show2.py 第 12 行')\n```\n\n"
        "![画面 00:01](frames/frame_000001000.jpg)\n\n"
        "老师说这里要按 Ctrl+R。\n"
    )
    claims = _claims_from_note(note)
    assert [c.quote for c in claims] == ["老师说这里要按 Ctrl+R。"]


def test_summary_hotkey_facts_are_checked_but_advice_is_exempt():
    """小结里的快捷键抄表是工具事实，不能整体当作者补充跳过。"""
    note = (
        "## 15. 小结\n\n"
        "- `Ctrl+F` 搜当前文件，`Ctrl+Shift+F` 搜整个项目。\n"
        "- 一次只加一个快捷键。\n"
        "- 这周只把 `Ctrl+Alt+L` 和 `Shift+F6` 用顺手。\n"
    )
    claims = {c.quote: c for c in _claims_from_note(note)}
    fact = claims["- `Ctrl+F` 搜当前文件，`Ctrl+Shift+F` 搜整个项目。"]
    assert fact.relation == "general_fact"
    assert fact.kind == "api"
    assert claims["- 一次只加一个快捷键。"].relation == "author_supplement"
    assert claims["- 这周只把 `Ctrl+Alt+L` 和 `Shift+F6` 用顺手。"].kind == "api"


def test_misattribution_without_evidence_blocks():
    claim = Claim(
        "c1", "老师说 Ctrl+R 是打开替换栏", kind="attribution", scope="video", relation="source_attribution"
    )
    client = FakeFactClient(
        checks=[{"claim_id": "c1", "status": "misattributed", "confidence": "high", "detail": "原文没有"}]
    )
    idx = SourceIndex.from_texts([{"text": "今天我们讲编辑器快捷键。"}])
    report = verify_claims(client, [claim], idx)
    assert report.blocking and report.blocking[0].status == "misattributed"


def test_misattribution_with_strong_evidence_is_downgraded():
    claim = Claim(
        "c1", "老师说 Ctrl+R 是打开替换栏", kind="attribution", scope="video", relation="source_attribution"
    )
    client = FakeFactClient(checks=[{"claim_id": "c1", "status": "misattributed", "confidence": "high"}])
    idx = SourceIndex.from_texts([{"text": "老师说 Ctrl+R 是打开替换栏。"}])
    report = verify_claims(client, [claim], idx)
    assert not report.blocking
    assert report.checks[0].status in {"uncertain", "supported"}


def test_video_specific_without_evidence_blocks():
    claim = Claim(
        "c1", "show2.py 第 12 行有 dataclass", kind="file", scope="video", relation="video_specific"
    )
    client = FakeFactClient(
        checks=[{"claim_id": "c1", "status": "unsupported_video_specific", "confidence": "high"}]
    )
    idx = SourceIndex.from_texts([{"text": "老师打开了一个文件，但没有说行号。"}])
    report = verify_claims(client, [claim], idx)
    assert report.blocking


def test_author_correction_is_allowed_without_source():
    claim = Claim(
        "c1",
        "更准确地说，Ctrl+R 实际是打开替换栏。",
        kind="fact",
        scope="general",
        relation="author_correction",
    )
    client = FakeFactClient(
        checks=[{"claim_id": "c1", "status": "unsupported_video_specific", "confidence": "high"}]
    )
    idx = SourceIndex.from_texts([{"text": "老师说 Ctrl+R 是逐个替换。"}])
    report = verify_claims(client, [claim], idx)
    assert not report.blocking
    assert report.checks[0].status == "author_correction_allowed"


def test_teacher_error_plus_supplement_does_not_block():
    note = (
        "## 1. 快捷键\n\n老师说 Ctrl+R 是逐个替换。\n\n补充：这里老师说得不准确，Ctrl+R 实际是打开替换栏。\n"
    )
    claims = [
        {
            "quote": "老师说 Ctrl+R 是逐个替换。",
            "kind": "attribution",
            "scope": "video",
            "relation": "source_attribution",
        },
        {
            "quote": "补充：这里老师说得不准确，Ctrl+R 实际是打开替换栏。",
            "kind": "fact",
            "scope": "general",
            "relation": "author_correction",
        },
    ]
    client = FakeFactClient(
        claims=claims,
        checks=[
            {
                "claim_id": "c1",
                "status": "supported",
                "source_quote": "老师说 Ctrl+R 是逐个替换。",
                "confidence": "high",
            },
            {"claim_id": "c2", "status": "author_correction_allowed", "confidence": "high"},
        ],
    )
    segs = [_seg(1, "老师说 Ctrl+R 是逐个替换。")]
    report, fixed = audit_note(client, note, segs)
    assert fixed == note
    assert not report.blocking


def test_invalid_source_quote_is_downgraded():
    claim = Claim("c1", "运行结果是 44.67W", kind="number", scope="video", relation="video_specific")
    client = FakeFactClient(
        checks=[
            {
                "claim_id": "c1",
                "status": "contradicted",
                "source_quote": "运行结果是 50W",
                "confidence": "high",
            }
        ]
    )
    idx = SourceIndex.from_texts([{"text": "画面显示输出 44.67W。"}])
    report = verify_claims(client, [claim], idx)
    assert not report.blocking
    assert report.checks[0].status in {"uncertain", "supported"}


def test_derived_number_is_not_blocked():
    claim = Claim("c1", "重量差是 0.23 kg。", kind="number", scope="video", relation="video_specific")
    client = FakeFactClient(
        checks=[{"claim_id": "c1", "status": "unsupported_video_specific", "confidence": "high"}]
    )
    idx = SourceIndex.from_texts([{"text": "新款 1.38 kg，老款 1.61 kg。"}])
    report = verify_claims(client, [claim], idx)
    assert not report.blocking
    assert report.checks[0].status == "author_correction_allowed"


def test_inference_phrase_is_advisory_not_blocking():
    claim = Claim(
        "c1",
        "参数表上看不出来的隐藏升级。",
        kind="fact",
        scope="video",
        relation="video_specific",
    )
    client = FakeFactClient(
        checks=[{"claim_id": "c1", "status": "unsupported_video_specific", "confidence": "high"}]
    )
    idx = SourceIndex.from_texts([{"text": "苹果官方好像没有提及，是我自己发现的。"}])
    report = verify_claims(client, [claim], idx)
    assert not report.blocking
    assert report.checks[0].status == "uncertain"


def test_supported_claims_are_not_surfaced_as_audit_noise():
    claims = [Claim(f"c{i}", f"句子 {i}", relation="general_fact") for i in range(12)]
    checks = [ClaimCheck(c.id, "supported") for c in claims]
    report = FactReport(claims=claims, checks=checks)
    assert report.blocking == []
    assert report.audit_issues() == []


def test_general_fact_uncertain_is_not_audit_noise_but_video_specific_is():
    claims = [
        Claim("c1", "Ctrl+F 是文件内搜索", kind="api", relation="general_fact"),
        Claim("c2", "第 12 行有 dataclass", kind="file", scope="video", relation="video_specific"),
    ]
    checks = [
        ClaimCheck("c1", "uncertain", confidence="high", detail="证据未覆盖，但未与原文矛盾"),
        ClaimCheck("c2", "unsupported_video_specific", confidence="high", detail="原文/画面没有这条具体信息"),
    ]
    report = FactReport(claims=claims, checks=checks)
    issues = report.audit_issues()
    assert [i["claim"]["id"] for i in issues] == ["c2"]


def test_normal_hotkey_fact_is_extracted_without_author_heading():
    claims = _claims_from_note("按 `Ctrl+F` 可以搜索当前文件。")
    assert claims and claims[0].relation == "general_fact"
    assert claims[0].kind == "api"


def test_prompt_heading_does_not_mark_whole_section_as_author():
    note = "## Prompt 提示词工程\n\n`Ctrl+F` 是搜索。\n\n## 小结\n\n一次只加一个快捷键。\n"
    claims = {c.quote: c for c in _claims_from_note(note)}
    assert claims["`Ctrl+F` 是搜索。"].relation == "general_fact"
    assert claims["一次只加一个快捷键。"].relation == "author_supplement"


def test_teacher_attribution_beats_casual_correction_word():
    claims = _claims_from_note("实际上老师说 Ctrl+R 是逐个替换。")
    assert claims and claims[0].relation == "source_attribution"


def test_explicit_supplement_with_teacher_attribution_is_checked():
    claims = _claims_from_note("补充：老师在课上说过 Ctrl+R 是逐个替换。")
    assert claims and claims[0].relation == "source_attribution"


def test_explicit_correction_with_source_attribution_is_checked():
    claims = _claims_from_note("更准确地说，原文写的是 Ctrl+R 逐个替换。")
    assert claims and claims[0].relation == "source_attribution"


def test_explicit_correction_beats_teacher_attribution():
    claims = _claims_from_note("纠正：老师原话写的是 Ctrl+R 逐个替换，实际应为 Ctrl+H。")
    assert claims and claims[0].relation == "author_correction"


def test_generic_teacher_framing_is_not_blocked_as_attribution():
    assert _claims_from_note("老师先花时间讲了逻辑的来龙去脉。") == []
    assert _claims_from_note("老师用围棋 AI 说明这套东西的威力。") == []


def test_teacher_emphasis_is_still_checked_as_attribution():
    claims = _claims_from_note("老师特别强调这部分考试必考。")
    assert claims and claims[0].relation == "source_attribution"
    claims = _claims_from_note("老师提醒大家不要背公式。")
    assert claims and claims[0].relation == "source_attribution"


def test_source_marker_still_blocks_attribution():
    claims = _claims_from_note("原文提到语课堂平台。")
    assert claims and claims[0].relation == "source_attribution"


def test_math_correction_is_not_extracted_as_attribution():
    claims = _claims_from_note("“说离散数学老师不好是不正确的”可写成 $\\neg\\neg p$，等价于 $p$。")
    assert claims == []


def test_bold_correction_is_not_treated_as_attribution():
    claims = _claims_from_note("**纠正**：老师原话写的是 Ctrl+R，实际应为 Ctrl+H。")
    assert claims and claims[0].relation == "author_correction"


def test_author_subheading_does_not_reset_author_section():
    claims = _claims_from_note("## 学习建议\n\n### 具体做法\n\n批大小设为 32 个。\n")
    assert claims and claims[0].relation == "author_supplement"


def test_decimal_is_not_a_strong_specific_token():
    from transnote.factcheck.claims import _STRONG_SPECIFIC

    assert _STRONG_SPECIFIC.search("0.01") is None
    assert _STRONG_SPECIFIC.search("main.py") is not None


def test_local_support_respects_negation_polarity():
    from transnote.factcheck.verify import _local_supported

    claim = Claim(
        "c1",
        "不要把端口设成 120",
        kind="number",
        scope="video",
        relation="video_specific",
    )
    idx = SourceIndex.from_texts([{"text": "端口设成 120。"}])
    assert not _local_supported(claim, idx)


def test_numeric_and_file_claims_get_specific_kind():
    claims = {
        c.quote: c for c in _claims_from_note("默认超时是 120 秒。\n打开 main.py。\n调用 requests.get()。")
    }
    assert claims["默认超时是 120 秒。"].kind == "number"
    assert claims["打开 main.py。"].kind == "file"
    assert claims["调用 requests.get()。"].kind == "api"


def test_numeric_general_fact_is_sent_to_model():
    client = FakeFactClient(
        checks=[
            {
                "claim_id": "c1",
                "status": "uncertain",
                "confidence": "low",
                "detail": "原文没有超时说明",
            }
        ]
    )
    claim = Claim(
        "c1",
        "默认超时是 120 秒",
        kind="number",
        relation="general_fact",
    )
    index = SourceIndex.from_texts([{"text": "这里没有超时说明。"}])
    report = verify_claims(client, [claim], index)
    assert client.calls
    assert report.checks


def test_verify_does_not_force_low_reasoning_by_default():
    client = FakeFactClient(
        checks=[
            {
                "claim_id": "c1",
                "status": "supported",
                "confidence": "medium",
                "detail": "ok",
                "source_quote": "无关",
                "source_span_ids": ["t0001"],
            }
        ]
    )
    claim = Claim("c1", "main.py 返回 999", kind="number", scope="video", relation="video_specific")
    index = SourceIndex.from_texts([{"text": "这里只有无关内容。"}])
    verify_claims(client, [claim], index)
    assert client.efforts == [None]


def test_numeric_local_support_uses_token_boundaries():
    from transnote.factcheck.verify import _local_supported

    claim = Claim(
        "c1",
        "main.py 返回 1",
        kind="number",
        scope="video",
        relation="video_specific",
    )
    idx = SourceIndex.from_texts([{"text": "打开 main.py，返回 100。"}])
    assert not _local_supported(claim, idx)


def test_visual_index_splits_long_video_timestamps():
    from transnote.factcheck.index import _visual_chunks

    chunks = _visual_chunks("[100:00] 第一帧\n[100:01] 第二帧\n[3:01:54] 第三帧\n")
    assert len(chunks) == 3
    assert chunks[0].startswith("[100:00]")

    idx = SourceIndex.from_texts(
        [],
        visual_text="[100:00] 长课第一帧\n[100:01] 长课第二帧",
    )
    assert idx.has_text("长课第一帧")
    assert idx.has_text("长课第二帧")


def test_visual_index_keeps_multiline_frame_together():
    idx = SourceIndex.from_texts(
        [],
        visual_text="[00:01] 第一行\n第二行\n第三行\n\n[00:05] 另一帧",
    )
    assert idx.has_text("第一行 第二行 第三行")


def test_source_index_matches_cross_sentence_quote():
    idx = SourceIndex.from_texts([{"text": "默认超时"}, {"text": "是 120 秒"}, {"text": "超过后会重试"}])
    assert idx.has_text("默认超时是 120 秒")


def test_local_supported_requires_tokens_in_same_span():
    from transnote.factcheck.verify import _local_supported

    claim = Claim(
        "c1",
        "main.py 的第 12 行输出了 999",
        kind="file",
        scope="video",
        relation="video_specific",
    )
    split = SourceIndex.from_texts(
        [
            {"text": "打开 main.py"},
            {"text": "这里讲别的内容"},
            {"text": "继续讲别的内容"},
            {"text": "还是别的内容"},
            {"text": "第 12 行是循环"},
        ]
    )
    assert not _local_supported(claim, split)
    same = SourceIndex.from_texts([{"text": "main.py 第 12 行输出了 999"}])
    assert _local_supported(claim, same)


def test_real_filename_plus_fake_number_still_blocks():
    claim = Claim(
        "c1",
        "运行 main.py 输出了 999",
        kind="file",
        scope="video",
        relation="video_specific",
    )
    client = FakeFactClient(
        checks=[{"claim_id": "c1", "status": "unsupported_video_specific", "confidence": "high"}]
    )
    idx = SourceIndex.from_texts([{"text": "打开 main.py，运行后输出 123。"}])
    report = verify_claims(client, [claim], idx)
    assert report.blocking


def test_repair_does_not_touch_code_fence():
    from transnote.factcheck.repair import apply_replacements

    note = "## 结果\n\n```python\nprint(50)\n```\n"
    claim = Claim(
        "c1",
        "print(50)",
        kind="number",
        scope="video",
        relation="video_specific",
    )
    report = FactReport(
        claims=[claim],
        checks=[
            ClaimCheck(
                "c1",
                "unsupported_video_specific",
                confidence="high",
                replacement="print(44)",
            )
        ],
    )
    fixed, applied = apply_replacements(note, report, [claim])
    assert fixed == note
    assert not applied


def test_repair_handles_remaining_claims_after_some_replacements():
    note = "## 结果\n\n运行 main.py 输出了 50W。\n\n第 12 行有 dataclass。\n"
    client = FakeFactClient(
        claims=[
            {
                "quote": "运行 main.py 输出了 50W。",
                "kind": "number",
                "scope": "video",
                "relation": "video_specific",
            },
            {
                "quote": "第 12 行有 dataclass。",
                "kind": "file",
                "scope": "video",
                "relation": "video_specific",
            },
        ],
        checks=[
            {
                "claim_id": "c1",
                "status": "unsupported_video_specific",
                "confidence": "high",
                "replacement": "运行 main.py 输出了 44W。",
            },
            {"claim_id": "c2", "status": "unsupported_video_specific", "confidence": "high"},
        ],
        patches=[{"claim_id": "c2", "find": "第 12 行有 dataclass。", "replace": "第 12 行是循环。"}],
    )
    report, fixed = audit_note(client, note, [_seg(1, "原文")])
    assert "44W" in fixed and "第 12 行是循环。" in fixed


def test_repair_can_ask_model_for_minimal_patch():
    note = "## 1. 结果\n\n运行结果是 50W。\n"
    client = FakeFactClient(
        claims=[
            {
                "quote": "运行结果是 50W。",
                "kind": "number",
                "scope": "video",
                "relation": "video_specific",
            }
        ],
        checks=[
            {
                "claim_id": "c1",
                "status": "unsupported_video_specific",
                "confidence": "high",
                "detail": "画面没有 50W",
            }
        ],
        patches=[
            {
                "claim_id": "c1",
                "find": "运行结果是 50W。",
                "replace": "运行结果是 44.67W。",
                "reason": "画面显示 44.67W",
            }
        ],
    )
    segs = [_seg(1, "画面显示输出 44.67W。")]
    report, fixed = audit_note(client, note, segs)
    assert "50W" not in fixed
    assert "44.67W" in fixed


def test_low_confidence_verdict_cannot_block():
    assert not ClaimCheck("c1", "misattributed", confidence="low").blocking
    assert not ClaimCheck("c1", "unsupported_video_specific", confidence="low").blocking
    assert ClaimCheck("c1", "misattributed", confidence="high").blocking


def test_unrelated_repair_patch_is_ignored():
    note = "## 1. 结果\n\n运行结果是 50W。\n\n## 2. 保留\n\n不要删这段。\n"
    client = FakeFactClient(
        claims=[
            {
                "quote": "运行结果是 50W。",
                "kind": "number",
                "scope": "video",
                "relation": "video_specific",
            }
        ],
        checks=[
            {
                "claim_id": "c1",
                "status": "unsupported_video_specific",
                "confidence": "high",
            }
        ],
        patches=[
            {
                "claim_id": "c1",
                "find": "不要删这段。",
                "replace": "被误删。",
            }
        ],
    )
    segs = [_seg(1, "画面显示输出 44.67W。")]
    _report, fixed = audit_note(client, note, segs)
    assert fixed == note


def test_repair_applies_exact_replacement():
    note = "## 1. 结果\n\n运行结果是 50W。\n"
    client = FakeFactClient(
        claims=[
            {
                "quote": "运行结果是 50W。",
                "kind": "number",
                "scope": "video",
                "relation": "video_specific",
            }
        ],
        checks=[
            {
                "claim_id": "c1",
                "status": "contradicted",
                "source_quote": "画面显示输出 44.67W",
                "confidence": "high",
                "replacement": "运行结果是 44.67W。",
            }
        ],
    )
    segs = [_seg(1, "画面显示输出 44.67W。")]
    report, fixed = audit_note(client, note, segs)
    assert "50W" not in fixed
    assert "44.67W" in fixed
    assert fixed != note
