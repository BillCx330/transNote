"""笔记生成入口：三轮 LLM 生成，失败则抽句式兜底。

分派逻辑刻意做得很"软"：任何一层失败都不该让整集笔记出不来。
"""

from __future__ import annotations

from ..config import Config
from ..domain.models import Course, Episode, Section, Segment
from ..llm.client import build_client
from .author import author_note, plan_note, refine, review_once, write_note
from .extractive import summarize_extractive
from .schema import NotePlan, NoteSummary, PlanSection

__all__ = [
    "NotePlan",
    "NoteSummary",
    "PlanSection",
    "author_note",
    "plan_note",
    "refine",
    "review_once",
    "summarize",
    "summarize_extractive",
    "write_note",
]


def summarize(
    cfg: Config,
    course: Course,
    episode: Episode,
    sections: list[Section],
    segments: list[Segment],
    *,
    log=None,
    on_progress=None,
    force_extractive: bool = False,
) -> NoteSummary:
    def _say(msg: str) -> None:
        if log:
            log(msg)

    if force_extractive or not cfg.llm.enabled:
        _say("使用抽取式摘要")
        return summarize_extractive(episode.title, sections, segments)

    client = build_client(cfg.llm)
    if client is None:
        _say("未找到 API Key（环境变量或 secrets/llm_key.txt），改用抽取式摘要")
        return summarize_extractive(episode.title, sections, segments)

    try:
        summary = author_note(
            client,
            course.title,
            episode.title,
            segments,
            max_review_rounds=cfg.quality_spec.review_rounds,
            quality_threshold=cfg.quality_spec.review_threshold,
            max_chars=cfg.llm.max_transcript_chars,
            sections=sections,
            log=log,
            on_progress=on_progress,
        )
    except Exception as e:
        _say(f"大模型生成失败（{type(e).__name__}: {e}），改用抽取式摘要")
        return summarize_extractive(episode.title, sections, segments)

    if summary.mode == "none" or not summary.markdown.strip():
        _say("大模型没有产出有效正文，改用抽取式摘要")
        return summarize_extractive(episode.title, sections, segments)

    u = summary.usage
    score = u.get("quality_score") or 0
    _say(
        f"生成完成：{summary.heading_count} 个小节、{len(summary.markdown)} 字，"
        f"自评 {score} 分，{u.get('calls', 0)} 次调用，"
        f"{u.get('prompt_tokens', 0) + u.get('completion_tokens', 0)} tokens"
    )
    return summary
