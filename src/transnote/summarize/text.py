"""写作/审校共用的文本格式化小工具。"""

from __future__ import annotations

from ..domain.models import Segment
from ..util.timefmt import ms_to_ts
from .schema import NotePlan


def fmt_segments(segs: list[Segment], *, with_ts: bool = False) -> str:
    """带编号的转写行；编号只用于定位，不写进笔记。

    `with_ts=True` 时再附上 `mm:ss`，写作模型才能可靠地调用取帧工具。
    """
    if with_ts:
        return "\n".join(
            f"[{i} {ms_to_ts(s.start_ms)}] {s.text}"
            for i, s in enumerate(segs, start=1)
        )
    return "\n".join(f"[{i}] {s.text}" for i, s in enumerate(segs, start=1))


def plan_lines(plan: NotePlan) -> str:
    if not plan.sections:
        return "（无）"
    return "\n".join(
        f"{i}. {s.title}［{s.role or '内容'}］{('：' + s.hint) if s.hint else ''}"
        for i, s in enumerate(plan.sections, start=1)
    )


def strip_h1(md: str) -> str:
    """去掉模型多写的一级标题，正文从 ## 开始。"""
    lines = list(md.strip().splitlines())
    while lines and (not lines[0].strip() or lines[0].startswith("# ")):
        lines.pop(0)
    return "\n".join(lines).strip()
