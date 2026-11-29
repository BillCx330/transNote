"""事实核查后的定向修复。

优先只替换被标记的原句；不重写整篇。替换失败就保留原文和风险标记，
由阅读页提示，而不是为了清零无限循环。
"""

from __future__ import annotations

import json

from .models import Claim, ClaimCheck, FactReport

REPAIR_SYSTEM = (
    "你是课程笔记的定向修复器。只修复被标记的事实/归属问题，不改变文风、"
    "不删作者补充，不重写整篇。"
)

REPAIR_PROMPT = """下面是一段课程笔记和待修复的事实问题。

要求：
- 只输出 patches，不要输出完整正文
- find 必须是笔记里逐字存在的原句/连续片段
- replace 是修正后的同一句；保留原意和上下文
- 作者补充/纠正可以保留，不要因为原文没有就删掉
- 如果无法确定怎么改，不要给 patch
- 最多 8 条

只输出 JSON：
{{"patches": [{{"claim_id": "c1", "find": "原句", "replace": "修正句", "reason": "简短原因"}}]}}

笔记相关上下文：
{contexts}

问题：
{issues}
"""


def _find_outside_fence(note: str, needle: str) -> int:
    """返回第一个不在代码围栏里的出现位置；找不到返回 -1。"""
    start = 0
    while True:
        idx = note.find(needle, start)
        if idx < 0:
            return -1
        if note[:idx].count("```") % 2 == 0:
            return idx
        start = idx + 1


def _safe_to_replace(note: str, find: str, replace: str) -> bool:
    """修复句不能破坏代码块/表格列数/公式边界。"""
    if "```" in find:
        return False
    if find.count("|") != replace.count("|"):
        return False
    if find.count("$$") != replace.count("$$"):
        return False
    # 行内公式的 $ 数量至少要保持奇偶一致，避免把公式劈成两半。
    if find.replace("$$", "").count("$") % 2 != replace.replace("$$", "").count("$") % 2:
        return False
    return True


def _apply_patch_list(
    note: str,
    patches: list[dict],
    allowed_quotes: dict[str, str] | None = None,
) -> tuple[str, set[str]]:
    out = note
    applied: set[str] = set()
    for item in patches[:8]:
        if not isinstance(item, dict):
            continue
        claim_id = str(item.get("claim_id") or "").strip()
        find = str(item.get("find") or "").strip()
        replace = str(item.get("replace") or "").strip()
        if not find or not replace or find == replace:
            continue
        idx = _find_outside_fence(out, find)
        if idx < 0 or not _safe_to_replace(out, find, replace):
            continue
        # patch 必须绑定到被标记的 claim，且只替换该 claim 附近的原句。
        allowed = (allowed_quotes or {}).get(claim_id)
        if allowed and allowed not in find and find not in allowed:
            continue
        if allowed_quotes is not None and not allowed:
            continue
        out = out[:idx] + replace + out[idx + len(find):]
        applied.add(claim_id)
    return out, applied


def apply_replacements(note: str, report: FactReport, claims: list[Claim]) -> tuple[str, set[str]]:
    by_id = {c.id: c for c in claims}
    out = note
    applied: set[str] = set()
    for check in report.blocking:
        if not check.replacement:
            continue
        claim = by_id.get(check.claim_id)
        if claim is None or not claim.quote:
            continue
        replacement = check.replacement.strip()
        if not replacement or replacement == claim.quote:
            continue
        idx = _find_outside_fence(out, claim.quote)
        if idx < 0 or not _safe_to_replace(out, claim.quote, replacement):
            continue
        out = out[:idx] + replacement + out[idx + len(claim.quote):]
        applied.add(check.claim_id)
    return out, applied


def _local_context(note: str, quote: str, radius: int = 400) -> str:
    idx = note.find(quote)
    if idx < 0:
        return quote
    start = max(0, idx - radius)
    end = min(len(note), idx + len(quote) + radius)
    return note[start:end]


def propose_repairs(
    client,
    note: str,
    report: FactReport,
    claims: list[Claim],
    *,
    checks: list[ClaimCheck] | None = None,
    index=None,
) -> tuple[str, set[str]]:
    """没有现成 replacement 时，再请模型给出最小 patch。

    只对尚未修复的 blocking 问题调用；只把每条问题附近的局部上下文交给模型，
    不再整篇截断到 24000 字。
    """
    blocking = checks if checks is not None else report.blocking
    if not blocking:
        return note, set()
    claim_by_id = {c.id: c for c in claims}
    issues = []
    contexts = []
    for check in blocking[:8]:
        claim = claim_by_id.get(check.claim_id)
        if claim is None:
            continue
        issues.append(
            {
                "claim_id": check.claim_id,
                "quote": claim.quote,
                "status": check.status,
                "detail": check.detail,
                "source_quote": check.source_quote,
                "evidence": (
                    [
                        {"kind": h.span.kind, "text": h.span.text[:500]}
                        for h in index.search(claim.quote, limit=3)
                    ]
                    if index is not None else []
                ),
            }
        )
        contexts.append(
            f"[{check.claim_id}]\n{_local_context(note, claim.quote)}"
        )
    if not issues:
        return note, set()
    data = client.chat_json(
        REPAIR_SYSTEM,
        REPAIR_PROMPT.format(
            contexts="\n\n".join(contexts),
            issues=json.dumps(issues, ensure_ascii=False),
        ),
        max_tokens=8000,
        **(
            {"reasoning_effort": "low"}
            if getattr(client, "reasoning_effort", None)
            else {}
        ),
    )
    patches = data.get("patches") if isinstance(data, dict) else data
    if not isinstance(patches, list):
        return note, set()
    allowed = {
        item["claim_id"]: claim_by_id[item["claim_id"]].quote
        for item in issues
        if item.get("claim_id") in claim_by_id
    }
    return _apply_patch_list(note, patches, allowed)

