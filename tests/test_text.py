"""解析与清洗的单元测试。全部离线，不依赖网络与模型。"""

from __future__ import annotations

from pathlib import Path

from transnote.domain.models import Cue, Segment, SubtitleDoc
from transnote.enrich.normalize import normalize
from transnote.enrich.segment import build_sections
from transnote.source.subtitle import (
    evaluate,
    is_usable,
    parse_bili_json,
    parse_srt,
    pick_subtitle,
    pick_subtitle_candidates,
    subtitle_ownership,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_srt_basic():
    text = (FIXTURES / "lecture.srt").read_text(encoding="utf-8")
    cues = parse_srt(text)
    assert len(cues) == 52
    assert cues[0].start_ms == 500
    assert cues[0].text == "这一讲我们来讨论进程调度。"
    assert all(c.end_ms >= c.start_ms for c in cues)


def test_parse_srt_tolerates_bom_crlf_and_multiline():
    text = (
        "\ufeff1\r\n00:00:01,000 --> 00:00:03,500\r\n第一行\r\n第二行\r\n\r\n"
        "2\r\n00:00:04,000 --> 00:00:05,000\r\n下一句\r\n"
    )
    cues = parse_srt(text)
    assert len(cues) == 2
    assert cues[0].start_ms == 1000
    assert cues[0].text == "第一行 第二行"


def test_fmt_segments_can_include_timestamps():
    from transnote.summarize.text import fmt_segments

    seg = Segment(id="s1", start_ms=62_000, end_ms=63_000, text="正文", source="asr")
    assert fmt_segments([seg]) == "[1] 正文"
    assert fmt_segments([seg], with_ts=True) == "[1 01:02] 正文"


def test_parse_srt_accepts_vtt_short_timestamps():
    text = "00:01.000 --> 00:03.500\n短时间戳\n"
    cues = parse_srt(text)
    assert len(cues) == 1
    assert cues[0].start_ms == 1000
    assert cues[0].end_ms == 3500


def test_parse_bili_json_skips_empty():
    payload = {
        "body": [
            {"from": 0.12, "to": 3.08, "content": "你好"},
            {"from": 3.1, "to": 4.0, "content": "  "},
            {"from": 4.0, "to": 5.5, "content": "世界"},
        ]
    }
    cues = parse_bili_json(payload)
    assert [c.text for c in cues] == ["你好", "世界"]
    assert cues[0].start_ms == 120


def test_pick_subtitle_prefers_manual_and_skips_empty_url():
    subs = [
        {"lan": "ai-zh", "subtitle_url": "//a", "ai_status": 2},
        {"lan": "zh-CN", "subtitle_url": "//b"},
        {"lan": "en-US", "subtitle_url": ""},
    ]
    picked = pick_subtitle(subs, ["zh-CN", "ai-zh"])
    assert picked is not None and picked["lan"] == "zh-CN"


def test_pick_subtitle_candidates_keeps_all_ai_variants():
    """同语言可能有多条 AI 字幕，必须留给调用方按覆盖率挑。"""
    subs = [
        {"lan": "ai-zh", "id_str": "wrong", "subtitle_url": "//wrong"},
        {"lan": "zh-CN", "id_str": "manual", "subtitle_url": "//manual"},
        {"lan": "ai-zh", "id_str": "right", "subtitle_url": "//right"},
        {"lan": "ai-en", "id_str": "en", "subtitle_url": "//en"},
    ]
    out = pick_subtitle_candidates(subs, ["zh-CN", "ai-zh"])
    assert [s.get("id_str") for s in out] == ["manual", "wrong", "right", "en"]


def test_subtitle_ownership_uses_fixed_digest_length():
    """摘要可能以数字开头，不能把整段数字都当成 aid+cid。"""
    hash32 = "1234567890abcdef1234567890abcdef"
    assert len(hash32) == 32
    aid, cid = 212234657, 546786637

    good = f"//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/{aid}{cid}{hash32}.json?auth_key=x"
    assert subtitle_ownership(good, aid, cid) == "verified"

    foreign = f"//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/1133787144572592648716407319{hash32}.json"
    assert subtitle_ownership(foreign, aid, cid) == "foreign"

    # 纯摘要（自动翻译）和人工 CC 无法从 URL 证明归属，按 query 保留。
    assert (
        subtitle_ownership(f"//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/{hash32}.json", aid, cid) == "query"
    )
    assert subtitle_ownership("//i0.hdslb.com/bfs/subtitle/abc123.json", aid, cid) == "query"

    # 前缀碰撞：别的 aid+cid 恰好以本集 aid+cid 开头。
    assert (
        subtitle_ownership(
            f"//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/{aid}{cid}1234567890123456{hash32}.json", aid, cid
        )
        == "foreign"
    )


def test_pick_subtitle_candidates_drops_foreign_ai_track():
    """B 站接口串集时，必须先按 URL 归属丢弃别的视频的字幕。"""
    hash32 = "fb248602b3cf903f32031cccfb9e0b33"
    aid, cid = 212234657, 546786637
    base = "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/"
    foreign_prefix = "1133787144572592648716407319"
    subs = [
        {
            "lan": "ai-zh",
            "id_str": "foreign",
            "subtitle_url": f"{base}{foreign_prefix}{hash32}.json",
        },
        {
            "lan": "ai-zh",
            "id_str": "right",
            "subtitle_url": f"{base}{aid}{cid}{hash32}.json",
        },
    ]
    out = pick_subtitle_candidates(subs, ["ai-zh"], aid=aid, cid=cid)
    assert [s.get("id_str") for s in out] == ["right"]


def test_pick_subtitle_candidates_prefers_verified_ai_track():
    """同语言先试 URL 能证明归属的 AI 轨，再试 query 型。"""
    hash32 = "fb248602b3cf903f32031cccfb9e0b33"
    aid, cid = 212234657, 546786637
    base = "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/"
    subs = [
        {"lan": "ai-zh", "id_str": "query", "subtitle_url": f"{base}{hash32}.json"},
        {
            "lan": "ai-zh",
            "id_str": "verified",
            "subtitle_url": f"{base}{aid}{cid}{hash32}.json",
        },
    ]
    out = pick_subtitle_candidates(subs, ["ai-zh"], aid=aid, cid=cid)
    assert [s.get("id_str") for s in out] == ["verified", "query"]


def test_evaluate_flags_placeholder_and_incomplete():
    doc = evaluate([Cue(0, 1000, "嗯")] * 30, 3_600_000, source="ai-zh", lan="ai-zh", is_machine=True)
    assert not is_usable(doc)
    assert any(i.startswith("coverage") for i in doc.issues)


def test_evaluate_rejects_absurd_ai_subtitle_density():
    """P17 实测：另一条视频的 731 句被塞进 107 秒 AI 字幕。"""
    cues = [Cue(i * 100, i * 100 + 90, "内容") for i in range(700)]
    doc = evaluate(cues, 107_000, source="ai-zh", lan="ai-zh", is_machine=True)
    assert any(i.startswith("dense") for i in doc.issues)
    assert not is_usable(doc)

    manual = evaluate(cues, 107_000, source="manual", lan="zh-CN", is_machine=False)
    assert not any(i.startswith("dense") for i in manual.issues)


def test_normalize_dedupes_and_marks_noise():
    segs = [
        Segment("a", 0, 1000, "大家好", "subtitle"),
        Segment("b", 1000, 2000, "大家好", "subtitle"),
        Segment("c", 2000, 2400, "嗯", "subtitle"),
        Segment("d", 2400, 5000, "今天我们讲进程调度这个非常重要的话题", "subtitle"),
    ]
    out = normalize(segs)
    assert len(out) == 3
    assert out[0].text == "大家好"
    assert "noise" in out[1].flags
    assert [s.id for s in out] == ["seg_000001", "seg_000002", "seg_000003"]


def test_normalize_merges_short_fragments():
    segs = [
        Segment("a", 0, 300, "我们", "subtitle"),
        Segment("b", 400, 3000, "来看调度算法", "subtitle"),
    ]
    out = normalize(segs)
    assert len(out) == 1
    assert out[0].text == "我们来看调度算法"


def test_normalize_merges_english_fragments_with_space():
    segs = [
        Segment("a", 0, 300, "The", "subtitle"),
        Segment("b", 400, 3000, "result", "subtitle"),
    ]
    out = normalize(segs)
    assert len(out) == 1
    assert out[0].text == "The result"


def test_normalize_adds_space_between_cjk_and_latin():
    segs = [
        Segment("a", 0, 300, "使用", "subtitle"),
        Segment("b", 400, 3000, "Python", "subtitle"),
    ]
    out = normalize(segs)
    assert out[0].text == "使用 Python"


def test_cps_threshold_is_language_aware():
    """正常英文语速约 15–20 字符/秒，不该按中文的 12 字/秒误标。"""
    english = Segment("a", 0, 2000, "This is a fairly normal English sentence.", "subtitle")
    chinese = Segment(
        "b",
        2000,
        4000,
        "这是一段明显说得太快的中文字幕内容测试文本用来触发高语速标记",
        "subtitle",
    )

    out = normalize([english, chinese])
    assert "low_conf" not in out[0].flags
    assert "low_conf" in out[1].flags


def test_english_hesitations_are_noise_but_normal_short_words_are_not():
    um = normalize([Segment("a", 0, 800, "Um", "subtitle")])[0]
    ok = normalize([Segment("b", 800, 1600, "Okay", "subtitle")])[0]
    assert "noise" in um.flags
    assert "noise" not in ok.flags


def test_sections_from_chapters():
    segs = [Segment(f"s{i}", i * 1000, (i + 1) * 1000, "内容", "subtitle") for i in range(10)]
    chapters = [
        {"title": "第一节", "start_time": 0, "end_time": 4},
        {"title": "第二节", "start_time": 4, "end_time": 10},
    ]
    out = build_sections(segs, chapters, 10_000, window_ms=60_000, min_sections=2)
    assert [s.title for s in out] == ["第一节", "第二节"]
    assert all(s.source == "view_point" for s in out)
    assert len(out[0].seg_ids) == 4


def test_sections_fill_gap_between_chapters():
    segs = [Segment(f"s{i}", i * 1000, (i + 1) * 1000, "内容", "subtitle") for i in range(10)]
    chapters = [
        {"title": "第一章", "start_time": 0, "end_time": 3},
        {"title": "第二章", "start_time": 5, "end_time": 10},
    ]
    out = build_sections(segs, chapters, 10_000, window_ms=60_000, min_sections=2)
    assert [s.title for s in out] == ["第一章", "第二章"]
    assert {sid for sec in out for sid in sec.seg_ids} == {s.id for s in segs}


def test_section_window_snaps_to_largest_silence_without_punctuation():
    from transnote.enrich.segment import _snap_boundary

    segs = [
        Segment("s0", 0, 1_000, "没有标点", "subtitle"),
        Segment("s1", 5_000, 6_000, "也没有标点", "subtitle"),
    ]
    assert _snap_boundary(segs, 3_000, tolerance_ms=5_000) == 3_000


def test_sections_fixed_window_snaps_to_sentence():
    segs = [
        Segment("s0", 0, 9_800, "这是一句话。", "subtitle"),
        Segment("s1", 9_800, 12_000, "这是另一句，", "subtitle"),
        Segment("s2", 12_000, 20_000, "结束。", "subtitle"),
        Segment("s3", 20_000, 30_000, "第三段内容。", "subtitle"),
    ]
    out = build_sections(segs, None, 30_000, window_ms=10_000, min_sections=2)
    # 10s 处的切点应吸附到 9.8s 的句末，而不是硬切在 12s 的句子中间
    assert out[0].end_ms == 9_800


def test_sections_overlapping_chapters_assign_each_segment_once():
    """官方章节区间重叠时，同一段不能同时进两个 section（会重复渲染/计数）。"""
    segs = [Segment(f"s{i}", i * 1000, (i + 1) * 1000, "内容。", "subtitle") for i in range(10)]
    chapters = [
        {"title": "第一节", "start_time": 0, "end_time": 6},
        {"title": "第二节", "start_time": 4, "end_time": 10},
    ]
    out = build_sections(segs, chapters, 10_000, window_ms=60_000, min_sections=2)

    all_ids = [sid for sec in out for sid in sec.seg_ids]
    assert len(all_ids) == len(set(all_ids)) == 10
    # 按时间先后，先出现的章节拥有重叠区
    assert "s4" in out[0].seg_ids and "s4" not in out[1].seg_ids


def test_sections_single_when_short():
    segs = [Segment("s0", 0, 5000, "短内容。", "subtitle")]
    out = build_sections(segs, None, 5000, window_ms=600_000, min_sections=2)
    assert len(out) == 1 and out[0].title == "全文"


def test_subtitle_doc_roundtrip():
    doc = SubtitleDoc(
        source="ai-zh",
        lan="ai-zh",
        is_machine=True,
        cues=[Cue(0, 1000, "你好"), Cue(1000, 2000, "世界")],
        duration_ms=2000,
    )
    back = SubtitleDoc.from_dict(doc.to_dict())
    assert back.source == doc.source
    assert back.duration_ms == 2000
    assert back.coverage == 1.0
    assert [c.text for c in back.cues] == ["你好", "世界"]


def test_gap_ranges():
    doc = SubtitleDoc(
        source="manual",
        lan="manual",
        is_machine=False,
        cues=[Cue(0, 60_000, "a"), Cue(600_000, 660_000, "b")],
        duration_ms=900_000,
    )
    gaps = doc.gap_ranges(90_000)
    assert gaps == [(60_000, 600_000), (660_000, 900_000)]
