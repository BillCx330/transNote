"""事实核查入口：抽取 claim → 检索证据 → 验证 → 可选定向修复。"""

from __future__ import annotations

from ..domain.models import Segment
from .claims import extract_claims
from .index import SourceIndex
from .models import Claim, ClaimCheck, FactReport
from .repair import apply_replacements, propose_repairs
from .verify import verify_claims


def _incremental_recheck(
    client,
    claims: list[Claim],
    previous_report: FactReport,
    index,
    *,
    note: str,
    max_claims: int,
    previous_quotes: set[str] | None = None,
) -> FactReport:
    """修复后只重新核查“句子变了/新增”的 claim，未变的沿用上次结论。"""
    # 只拿上一轮真正进过核查的 claim；被 max_claims 截断的低优先级句
    # 不应在修复后被当成 pending 重新送模型。
    old_claim = {c.quote: c for c in previous_report.claims}
    old_check = {c.claim_id: c for c in previous_report.checks}
    known_quotes = previous_quotes or set(old_claim)
    reusable: dict[str, ClaimCheck] = {}
    pending: list[Claim] = []
    for claim in claims:
        old = old_claim.get(claim.quote)
        check = old_check.get(old.id) if old is not None else None
        if check is not None:
            reusable[claim.id] = ClaimCheck(
                claim.id,
                check.status,
                check.source_quote,
                check.source_span_ids,
                check.confidence,
                check.detail,
                check.replacement,
            )
        elif claim.quote in known_quotes:
            # 首轮被 max_claims 截断的低优先级句：修复后也不要重新送模型。
            reusable[claim.id] = ClaimCheck(
                claim.id, "uncertain", confidence="low",
                detail="首轮超出核查上限，未重新检查",
            )
        else:
            pending.append(claim)
    fresh = (
        verify_claims(client, pending, index, note=note, max_claims=max_claims)
        if pending
        else FactReport()
    )
    fresh_check = {c.claim_id: c for c in fresh.checks}
    checks = [
        reusable.get(c.id)
        or fresh_check.get(c.id)
        or ClaimCheck(
            c.id, "uncertain", confidence="low", detail="修复后未重新核查"
        )
        for c in claims
    ]
    return FactReport(
        claims=claims, checks=checks, extra_warnings=fresh.extra_warnings
    )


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
    previous_quotes = {c.quote for c in claims}
    report = verify_claims(client, claims, index, note=note, max_claims=max_claims)
    if not report.blocking:
        return report, note

    fixed, applied = apply_replacements(note, report, claims)
    remaining = [c for c in report.blocking if c.claim_id not in applied]
    if remaining:
        # 有些 claim 自带 replacement，有些没有；只把还没修的那几条交给
        # 定向修复，不能因为修好了 1 条就跳过其余 4 条。
        fixed, more = propose_repairs(
            client, fixed, report, claims, checks=remaining, index=index
        )
        applied |= more
    if not applied:
        return report, note

    # 只对修复后新增/变更的句子重跑核查；未变 claim 复用上次结论。
    claims2 = extract_claims(client, fixed, course=course, episode=episode)
    report2 = _incremental_recheck(
        client, claims2, report, index,
        note=fixed, max_claims=max_claims,
        previous_quotes=previous_quotes,
    )
    return report2, fixed


__all__ = ["FactReport", "audit_note"]
