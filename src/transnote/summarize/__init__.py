"""笔记生成入口：三轮 LLM 生成，失败则抽句式兜底。

分派逻辑刻意做得很"软"：任何一层失败都不该让整集笔记出不来。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable

from ..config import Config
from ..domain.models import Course, Episode, Section, Segment
from ..errors import AUTH_ERRORS, ErrorCode, TransNoteError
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


def _tag_settings(summary: NoteSummary, cfg: Config) -> NoteSummary:
    """把"这稿是用什么生成"写进 usage，方便跨版本/跨供应商比较。"""
    glossary = cfg.asr.initial_prompt or ""
    summary.usage.setdefault(
        "settings",
        {
            "llm_preset": cfg.llm.active_preset or "",
            "base_url": cfg.llm.base_url,
            "model": cfg.llm.model,
            "prompt_version": cfg.llm.prompt_version,
            "asr_model": cfg.quality_spec.asr_model,
            "glossary_chars": len(glossary),
            "glossary_hash": (
                hashlib.sha1(glossary.encode("utf-8")).hexdigest()[:12] if glossary else ""
            ),
            "course_profile": cfg.course_profile,
            "factcheck": cfg.factcheck.enabled,
            "factcheck_prompt_version": 1,
        },
    )
    return summary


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
    visual: str = "",
    grab=None,
    grab_many=None,
    visual_getter: Callable[[], str] | None = None,
    plan: NotePlan | None = None,
    partial_dir: Path | None = None,
    partial_salt: str = "",
    frame_snapshot=None,
    frame_restore=None,
) -> NoteSummary:
    """`visual` 是从视频截图提取的文字（有的话）。写正文时会用它纠正听错的产品名/公式。"""
    profile_label = {
        "programming": "编程",
        "math": "数学",
        "language": "语言",
        "general": "通识",
    }.get(cfg.course_profile, "")
    def _say(msg: str) -> None:
        if log:
            log(msg)

    if force_extractive or not cfg.llm.enabled:
        _say("使用抽取式摘要")
        return _tag_settings(summarize_extractive(episode.title, sections, segments), cfg)

    client = build_client(cfg.llm, session_id=f"transnote-{course.id}-{episode.id}")
    if client is None:
        _say("未找到 API Key（环境变量或 secrets/llm_key.txt），改用抽取式摘要")
        return _tag_settings(summarize_extractive(episode.title, sections, segments), cfg)

    # 课程前情：目录是上一次任务结束时生成的；第一次全量跑时还没有，就为空。
    # 它刻意不进入 summarize 幂等键：否则前面任何一集重写都会把后面所有集
    # 判成过期，重跑成本会级联放大。它是软上下文，不是可复现的硬输入。
    course_map = ""
    try:
        from ..render.markdown import read_course_index

        course_map = read_course_index(cfg, course, before_idx=episode.idx)
    except Exception:
        course_map = ""
    if course_map:
        _say(f"  课程前情：{len(course_map)} 字")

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
            visual=visual,
            grab=grab,
            grab_many=grab_many,
            write_tools=cfg.llm.write_tools,
            emoji=cfg.render.emoji_headings,
            course_profile=profile_label,
            glossary=(cfg.asr.initial_prompt or "").strip(),
            course_map=course_map,
            inline_frames=cfg.render.inline_frames,
            factcheck=cfg.factcheck.enabled,
            factcheck_max_claims=cfg.factcheck.max_claims,
            visual_getter=visual_getter,
            plan=plan,
            partial_dir=partial_dir,
            partial_salt=partial_salt,
            frame_snapshot=frame_snapshot,
            frame_restore=frame_restore,
            log=log,
            on_progress=on_progress,
        )
    except TransNoteError as e:
        # 登录态失效、配置错误：重试也不会好，而且"降级成抽取式"会把问题
        # 伪装成"这集笔记质量一般"。上抛让队列按 AUTH 熔断停下。
        if e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID:
            raise
        _say(f"大模型生成失败（{e}），改用抽取式摘要")
        return _tag_settings(summarize_extractive(episode.title, sections, segments), cfg)
    except Exception as e:
        _say(f"大模型生成失败（{type(e).__name__}: {e}），改用抽取式摘要")
        return _tag_settings(summarize_extractive(episode.title, sections, segments), cfg)
    finally:
        client.close()

    if summary.mode == "none" or not summary.markdown.strip():
        _say("大模型没有产出有效正文，改用抽取式摘要")
        return _tag_settings(summarize_extractive(episode.title, sections, segments), cfg)

    u = summary.usage
    score = u.get("quality_score") or 0
    fact = u.get("factcheck") if isinstance(u.get("factcheck"), dict) else {}
    if fact:
        blocking = fact.get("blocking_count")
        if blocking is None:
            blocking = len(fact.get("blocking") or [])
        if fact.get("error"):
            fact_bits = f"事实核查失败：{str(fact['error'])[:80]}"
        else:
            fact_bits = f"事实核查 {blocking} 条阻塞"
        _say(
            f"生成完成：{summary.heading_count} 个小节、{len(summary.markdown)} 字，"
            f"{fact_bits}，{u.get('calls', 0)} 次调用，"
            f"{u.get('prompt_tokens', 0) + u.get('completion_tokens', 0)} tokens"
        )
    else:
        _say(
            f"生成完成：{summary.heading_count} 个小节、{len(summary.markdown)} 字，"
            f"自评 {score} 分，{u.get('calls', 0)} 次调用，"
            f"{u.get('prompt_tokens', 0) + u.get('completion_tokens', 0)} tokens"
        )
    return _tag_settings(summary, cfg)
