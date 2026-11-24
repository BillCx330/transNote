"""事实核查入口：抽取 claim → 检索证据 → 验证 → 可选定向修复。"""

from __future__ import annotations

from ..domain.models import Segment
from .claims import extract_claims
from .index import SourceIndex
from .models import FactReport
from .repair import apply_replacements, propose_repairs
from .verify import verify_claims


def audit_note(
    client,
    note: str,
    segments: list[Segment],
    *,
    visual: str = "",
    course: str = "",
    episode: str = "",
    max_claims: int = 60,
) -> tuple[FactReport, str]:
    """返回 (fact report, 可能被定向修复后的笔记)。

    核查/修复失败不回滚正文；调用方应把异常或阻塞项写入审计。
    """
    index = SourceIndex.from_texts(
        [s.to_dict() for s in segments],
        visual_text=visual,
    )
    claims = extract_claims(client, note, course=course, episode=episode)
    report = verify_claims(client, claims, index, note=note, max_claims=max_claims)
    if not report.blocking:
        return report, note

    fixed, applied = apply_replacements(note, report, claims)
    remaining = [c for c in report.blocking if c.claim_id not in applied]
    if remaining:
        # 有些 claim 自带 replacement，有些没有；只把还没修的那几条交给
        # 定向修复，不能因为修好了 1 条就跳过其余 4 条。
        fixed, more = propose_repairs(
            client, fixed, report, claims, checks=remaining
        )
        applied |= more
    if not applied:
        return report, note

    # 只对修复后的正文重跑一次；不无限修复。
    claims2 = extract_claims(client, fixed, course=course, episode=episode)
    report2 = verify_claims(client, claims2, index, note=fixed, max_claims=max_claims)
    return report2, fixed


__all__ = ["FactReport", "audit_note"]
