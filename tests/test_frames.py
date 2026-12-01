"""按需截图：线索挑选、笔记插图、资源随笔记导出、视觉请求结构。"""

from __future__ import annotations

import base64
from pathlib import Path

from tests.test_render import _build
from transnote.config import Config
from transnote.domain.models import Section, Segment
from transnote.enrich.frames import pick_frame_requests
from transnote.llm.client import LlmClient
from transnote.pipeline.stages import _visual_brief
from transnote.render.markdown import export_note, render_note


def _seg(i: int, text: str, start: int, flags: list[str] | None = None) -> Segment:
    return Segment(
        id=f"s{i}",
        start_ms=start,
        end_ms=start + 5000,
        text=text,
        source="asr",
        flags=flags or [],
    )


def test_pick_frame_requests_dedupes_and_caps() -> None:
    segs = [
        _seg(1, "大家看这张图", 1_000),
        _seg(2, "如图所示的流程", 3_000),  # 8 秒内，去重
        _seg(3, "这段代码要注意", 20_000),
        _seg(4, "普通的一句话", 30_000),
        _seg(5, "我们看公式", 40_000),
        _seg(6, "（音乐）看图", 50_000, ["noise"]),
    ]
    secs = [Section(id="s1", idx=1, title="第一章", start_ms=0, end_ms=60_000)]
    out = pick_frame_requests(segs, secs, max_frames=2, min_gap_ms=8000)
    assert len(out) == 2
    assert all(x.section_title == "第一章" for x in out)
    assert out[0].at_ms < out[1].at_ms


def test_pick_frame_requests_single_slot() -> None:
    """上限为 1 时只取第一个，不能因为均分公式除零。"""
    segs = [
        _seg(1, "大家看这张图", 1_000),
        _seg(2, "这段代码要注意", 20_000),
        _seg(3, "我们看公式", 40_000),
    ]
    secs = [Section(id="s1", idx=1, title="第一章", start_ms=0, end_ms=60_000)]
    out = pick_frame_requests(segs, secs, max_frames=1, min_gap_ms=8000)
    assert len(out) == 1
    assert out[0].at_ms == segs[0].start_ms + 1500


def test_visual_brief_skips_no_information_markers() -> None:
    """落盘/旧数据里的"没有可读信息"不能混进写作提示词。"""
    frames = [
        {"at_ms": 1000, "text": "无有效画面信息"},
        {"at_ms": 2000, "text": "（画面里没有可读信息）"},
        {"at_ms": 3000, "text": "公式 $E=mc^2$"},
    ]
    brief = _visual_brief(frames)
    assert "无有效画面信息" not in brief
    assert "没有可读信息" not in brief
    assert "$E=mc^2$" in brief


def test_visual_brief_gives_every_frame_a_share() -> None:
    """12 帧时不能只让前几帧吃完预算；后半节课的画面也要露脸。"""
    frames = [{"at_ms": i * 60_000, "text": f"画面{i}：" + ("公式和代码说明" * 100)} for i in range(12)]
    brief = _visual_brief(frames)
    assert all(f"[{i:02d}:00]" in brief for i in range(12))
    assert len(brief) <= 6000


def test_visual_brief_keeps_line_breaks() -> None:
    frames = [{"at_ms": 5000, "text": "def f():\n    return 1\n\n| A | B |\n|---|---|"}]
    brief = _visual_brief(frames)
    assert "def f():\n    return 1" in brief
    assert "| A | B |" in brief


def test_visual_brief_scales_budget_for_long_videos() -> None:
    """长课帧数多时预算要放大，不能只让前十几帧露脸。"""
    frames = [{"at_ms": i * 60_000, "text": f"画面{i}：" + ("公式和代码说明" * 100)} for i in range(40)]
    brief = _visual_brief(frames)
    assert all(f"[{i:02d}:00]" in brief for i in range(40))
    assert 6000 < len(brief) <= 24000


def test_long_video_frame_chunks_cover_whole_timeline() -> None:
    from transnote.pipeline.stages import _frame_chunks

    segs = [
        Segment(
            id=f"c{i}",
            start_ms=i * 60_000,
            end_ms=i * 60_000 + 59_000,
            text="内容",
            source="asr",
        )
        for i in range(180)
    ]
    chunks = _frame_chunks(segs, 180 * 60_000)
    assert len(chunks) == 9
    assert chunks[0][2] == 20 * 60_000
    assert chunks[-1][1] < 180 * 60_000 <= chunks[-1][2]
    assert sum(len(part) for part, _a, _b in chunks) == len(segs)


def test_screen_hash_dedupes_only_near_identical_frames() -> None:
    from transnote.pipeline.stages import _same_screen_hash

    assert _same_screen_hash("0123456789abcdef", "0123456789abcdef")
    assert _same_screen_hash("0123456789abcdef", "0123456789abcdee")
    assert not _same_screen_hash("0000000000000000", "ffffffffffffffff")
    assert not _same_screen_hash("", "0000000000000000")


def test_frame_chunks_snap_to_section_boundary() -> None:
    from transnote.domain.models import Section
    from transnote.pipeline.stages import _frame_chunks

    segs = [
        Segment(
            id=f"s{i}",
            start_ms=i * 60_000,
            end_ms=i * 60_000 + 59_000,
            text="内容",
            source="asr",
        )
        for i in range(180)
    ]
    sections = [
        Section(id="sec_01", idx=1, title="第一章", start_ms=18 * 60_000, end_ms=40 * 60_000, seg_ids=[]),
    ]
    chunks = _frame_chunks(segs, 180 * 60_000, sections)
    assert chunks[0][2] == 18 * 60_000


def test_frame_budget_reserves_one_for_each_remaining_chunk() -> None:
    from transnote.pipeline.stages import _share_frame_budget

    remaining, left = 10, 6
    allocated = []
    while left:
        budget = _share_frame_budget(remaining, left)
        allocated.append(budget)
        remaining -= budget
        left -= 1
    assert sum(allocated) == 10
    assert all(budget >= 1 for budget in allocated)


def test_visual_brief_can_include_markdown_images() -> None:
    frames = [{"at_ms": 5000, "image": "ep/frames/f.jpg", "text": "电路图"}]
    assert "frames/" not in _visual_brief(frames)
    with_img = _visual_brief(frames, include_images=True)
    assert "![画面 00:05](frames/f.jpg)" in with_img


def test_render_includes_frame_section() -> None:
    course, ep, doc, segs, secs, cfg, summary = _build(timestamps=False)
    md = render_note(
        course,
        ep,
        doc,
        segs,
        secs,
        cfg,
        summary=summary,
        frames=[
            {
                "at_ms": 50_000,
                "section_title": "概念",
                "image": "x/frames/frame_01.jpg",
                "text": "公式：$a^2+b^2=c^2$",
            }
        ],
    )
    assert "画面摘录" in md
    assert "🖼" not in md
    assert "### [画面 00:50]" in md
    assert "![画面 00:50](frames/frame_01.jpg)" in md
    assert "$a^2+b^2=c^2$" in md


def test_export_note_copies_frame_assets(tmp_path: Path) -> None:
    course, ep, doc, _segs, _secs, _cfg, _summary = _build(timestamps=False)
    cfg = Config(render={"export_dir": tmp_path})
    src = tmp_path / "ep" / "frames" / "frame_01.jpg"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"\xff\xd8\xff\xd9")
    out = export_note(
        "![画面 00:01](frames/frame_01.jpg)",
        cfg,
        course,
        ep,
        frames=[{"image": "ep/frames/frame_01.jpg"}],
        frames_root=tmp_path,
    )
    assert out is not None
    assert (out.parent / "assets" / ep.id / "frame_01.jpg").is_file()
    assert f"assets/{ep.id}/frame_01.jpg" in out.read_text(encoding="utf-8")


def test_chat_vision_does_not_inherit_text_reasoning(tmp_path: Path) -> None:
    """看图主要是 OCR；文本侧开高思考不能把视觉也拖进思考模式。"""
    img = tmp_path / "x.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    client = LlmClient("https://example.com/v1", "deepseek-flash", "sk-test", reasoning_effort="high")
    seen: dict = {}

    def fake_post(payload: dict) -> dict:
        seen.update(payload)
        return {
            "choices": [{"message": {"content": "42"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }

    client._post = fake_post  # type: ignore[method-assign]
    assert client.chat_vision("sys", "图里是什么", [img]) == "42"
    assert "reasoning_effort" not in seen


def test_visual_full_keeps_more_than_prompt_brief() -> None:
    from transnote.pipeline.stages import _visual_brief, _visual_full

    frame = {"at_ms": 5000, "text": "公式开头 " + "很长的画面细节" * 200}
    brief = _visual_brief([frame])
    full = _visual_full([frame])
    assert len(brief) < 1600
    assert len(full) > len(brief)
    assert "很长的画面细节" * 20 in full


def test_chat_vision_retries_empty_content_once(tmp_path: Path) -> None:
    """偶发空正文要重试一次，不能直接丢掉这一帧的画面文字。"""
    img = tmp_path / "x.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    client = LlmClient("https://example.com/v1", "deepseek-flash", "sk-test")
    calls: list[dict] = []

    def fake_post(payload: dict) -> dict:
        calls.append(dict(payload))
        if len(calls) == 1:
            return {
                "choices": [{"message": {"content": ""}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 0},
            }
        return {
            "choices": [{"message": {"content": "42"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }

    client._post = fake_post  # type: ignore[method-assign]
    assert client.chat_vision("sys", "图里是什么", [img]) == "42"
    assert len(calls) == 2
    assert calls[1]["max_tokens"] > calls[0]["max_tokens"]


def test_chat_vision_payload(tmp_path: Path) -> None:
    img = tmp_path / "x.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    client = LlmClient("https://example.com/v1", "deepseek-flash", "sk-test")
    seen: dict = {}

    def fake_post(payload: dict) -> dict:
        seen.update(payload)
        return {
            "choices": [{"message": {"content": "42"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }

    client._post = fake_post  # type: ignore[method-assign]
    assert client.chat_vision("sys", "图里是什么", [img]) == "42"
    content = seen["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "图里是什么"}
    assert content[1]["type"] == "image_url"
    url = content[1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == b"\xff\xd8\xff\xd9"


def test_render_frame_section_without_emoji(tmp_path: Path) -> None:
    """emoji 关掉后，「画面摘录」标题也不该带 🖼。"""
    course, ep, doc, segs, secs, _cfg, summary = _build(timestamps=False)
    cfg = Config(render={"emoji_headings": False})
    md = render_note(
        course,
        ep,
        doc,
        segs,
        secs,
        cfg,
        summary=summary,
        frames=[{"at_ms": 50_000, "section_title": "概念", "image": "x.jpg", "text": "内容"}],
    )
    assert "画面摘录" in md
    assert "🖼" not in md
