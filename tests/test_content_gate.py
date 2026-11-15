"""低内容判定：不能把"话少但有干货"的短课误杀，也不能放过 MV。"""

from __future__ import annotations

from transnote.domain.models import Segment
from transnote.pipeline.stages import low_content_reason


def _segs(texts: list[str], step_ms: int = 5000) -> list[Segment]:
    return [
        Segment(id=f"s{i}", start_ms=i * step_ms, end_ms=(i + 1) * step_ms, text=t, source="asr")
        for i, t in enumerate(texts)
    ]


def test_empty_transcript_is_low_content() -> None:
    assert low_content_reason([], 180_000)


def test_mv_lyrics_fragment_is_low_content() -> None:
    """只有一两句歌词碎片，即使时长不短也算低内容。"""
    segs = _segs(["啦——", "（音乐）"], step_ms=3000)
    reason = low_content_reason(segs, 240_000)
    assert reason is not None
    assert "字" in reason


def test_short_but_meaningful_is_not_low_content() -> None:
    """2 段话、10 秒钟，但信息量足够：不该被判成 MV。"""
    text = (
        "这一节只讲一件事：为什么要用索引。没有索引时，数据库要逐行扫描整张表，"
        "数据量一大就会明显变慢；有了索引，查询可以只读取命中的那一小部分，"
        "代价是写入时要多维护一份结构。"
    )
    segs = _segs([text[: len(text) // 2], text[len(text) // 2 :]])
    assert low_content_reason(segs, 30_000) is None


def test_long_silence_with_short_text_is_low_content() -> None:
    """20 分钟里只有十几秒说话（约 70 字）：更像是画面演示，判定低内容。"""
    segs = [
        Segment(id="s0", start_ms=0, end_ms=15_000, text="这是一个演示。" * 10, source="asr")
    ]
    assert low_content_reason(segs, 1_200_000)
