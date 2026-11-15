"""领域模型：纯数据，无 IO，无第三方依赖。

约定：
- 所有时间一律毫秒整数（`*_ms`），不出现 float 秒。
- 每个模型都能 `to_dict()`，跨阶段只传 JSON，不传对象。
- `schema_version` 出现在落盘结构里，便于以后迁移。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1


@dataclass(slots=True)
class Page:
    """分 P / 合集的一集。

    `bvid` 只在 UGC 合集里有意义：合集里每一集可能是**不同稿件**，
    所以不能只靠 course.bvid 定位。
    """

    cid: int
    page: int
    title: str
    duration_ms: int
    bvid: str | None = None
    url_page: int | None = None
    """URL 里的 `?p=` 值。None 表示该集是独立稿件，不需要分 P 参数。

    注意它和 `page` 不是一回事：`page` 是处理顺序（1..N），`url_page` 是
    真实的分 P 号。UGC 合集里两者经常不相等，混用会导致取到错误分集的音频。
    """


@dataclass(slots=True)
class Course:
    """一次提交的课程 = 一个多 P 稿件或一个 UGC 合集。"""

    id: str
    source_url: str
    bvid: str
    title: str
    up_name: str
    cover_url: str
    structure: str  # pages | ugc_season | manual
    pages: list[Page] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": self.id,
            "source_url": self.source_url,
            "bvid": self.bvid,
            "title": self.title,
            "up_name": self.up_name,
            "cover_url": self.cover_url,
            "structure": self.structure,
            "pages": [
                {
                    "cid": p.cid,
                    "page": p.page,
                    "title": p.title,
                    "duration_ms": p.duration_ms,
                    "bvid": p.bvid,
                    "url_page": p.url_page,
                }
                for p in self.pages
            ],
        }


@dataclass(slots=True)
class Episode:
    id: str
    course_id: str
    idx: int
    bvid: str
    cid: int
    title: str
    duration_ms: int
    page_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": self.id,
            "course_id": self.course_id,
            "idx": self.idx,
            "bvid": self.bvid,
            "cid": self.cid,
            "title": self.title,
            "duration_ms": self.duration_ms,
            "page_url": self.page_url,
        }


@dataclass(slots=True)
class Cue:
    """一条字幕/转写片段。"""

    start_ms: int
    end_ms: int
    text: str

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, Any]:
        # 唯一的例外：字幕 JSON 沿用 B 站原始的"秒"（from/to），便于和
        # 上游接口/导入文件对照；其余所有模型一律毫秒。
        return {"from": self.start_ms / 1000, "to": self.end_ms / 1000, "text": self.text}


@dataclass(slots=True)
class SubtitleDoc:
    """字幕文档：原始 cue + 质量评估结果。"""

    source: str  # manual | ai-zh | asr
    lan: str
    is_machine: bool
    cues: list[Cue]
    duration_ms: int
    issues: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        if not self.duration_ms or not self.cues:
            return 0.0
        return min(1.0, self.cues[-1].end_ms / self.duration_ms)

    @property
    def complete(self) -> bool:
        return self.coverage >= 0.90

    def gap_ranges(self, threshold_ms: int = 90_000) -> list[tuple[int, int]]:
        """找出字幕的空洞区间（用于只转写缺口）。"""
        if not self.cues:
            return [(0, self.duration_ms)]
        gaps: list[tuple[int, int]] = []
        cursor = 0
        for c in self.cues:
            if c.start_ms - cursor >= threshold_ms:
                gaps.append((cursor, c.start_ms))
            cursor = max(cursor, c.end_ms)
        if self.duration_ms - cursor >= threshold_ms:
            gaps.append((cursor, self.duration_ms))
        return gaps

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "source": self.source,
            "lan": self.lan,
            "is_machine": self.is_machine,
            "duration_ms": self.duration_ms,
            "coverage": round(self.coverage, 4),
            "complete": self.complete,
            "cue_count": len(self.cues),
            "issues": self.issues,
            "cues": [c.to_dict() for c in self.cues],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SubtitleDoc":
        cues = [
            Cue(start_ms=int(round(c["from"] * 1000)), end_ms=int(round(c["to"] * 1000)), text=c["text"])
            for c in d.get("cues", [])
        ]
        doc = cls(
            source=d.get("source", "unknown"),
            lan=d.get("lan", ""),
            is_machine=bool(d.get("is_machine", False)),
            cues=cues,
            duration_ms=int(d.get("duration_ms") or (cues[-1].end_ms if cues else 0)),
            issues=list(d.get("issues") or []),
        )
        return doc


@dataclass(slots=True)
class Segment:
    """转写 + 清洗后的最小语义单元，全系统的时间锚点载体。"""

    id: str
    start_ms: int
    end_ms: int
    text: str
    source: str  # subtitle | asr
    confidence: float | None = None
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "source": self.source,
            "confidence": self.confidence,
            "flags": self.flags,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Segment":
        return cls(
            id=d["id"],
            start_ms=int(d["start_ms"]),
            end_ms=int(d["end_ms"]),
            text=d["text"],
            source=d.get("source", "subtitle"),
            confidence=d.get("confidence"),
            flags=list(d.get("flags") or []),
        )


@dataclass(slots=True)
class Section:
    id: str
    idx: int
    title: str
    start_ms: int
    end_ms: int
    seg_ids: list[str] = field(default_factory=list)
    source: str = "fixed"  # view_point | page | semantic | fixed

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "idx": self.idx,
            "title": self.title,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "seg_ids": self.seg_ids,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Section":
        return cls(
            id=d["id"],
            idx=int(d["idx"]),
            title=d["title"],
            start_ms=int(d["start_ms"]),
            end_ms=int(d["end_ms"]),
            seg_ids=list(d.get("seg_ids") or []),
            source=d.get("source", "fixed"),
        )
