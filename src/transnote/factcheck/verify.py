"""把事实声明和原文证据交给模型判定，再用代码校验模型引用的证据。

模型只能说“哪条声明有什么问题”；如果它引用的原文不存在，问题会被降级为
advisory。这样审校模型不能再自己编造“原文没有”的理由来触发阻塞。
"""

from __future__ import annotations

import difflib
import json
import re

from ..errors import AUTH_ERRORS, ErrorCode, TransNoteError
from .index import SourceIndex, normalize_text
from .models import Claim, ClaimCheck, FactReport

VERIFY_SYSTEM = (
    "你是课程笔记的事实核查员。只判断给定声明是否被给定证据支持，不要因为文风、结构、篇幅或作者补充而判错。"
)

VERIFY_PROMPT = """核对以下课程笔记事实声明。

规则：
1. 只根据下面给出的证据判断，不要使用你自己的记忆去补造原文。
2. source_attribution（“老师说/原文/视频里……”）：
   - 证据里有对应表达 → supported
   - 完全找不到 → misattributed
3. video_specific（具体文件/行号/数字/界面/演示结果）：
   - 证据支持 → supported
   - 证据没有且不是作者补充/纠正 → unsupported_video_specific
4. author_correction / author_supplement：
   - 作者补充或纠正允许超出原文，不要因为原文没有就判错
   - 只有与证据中的具体数据明确矛盾时，才标 contradicted（并给出原文）
5. general_fact：
   - 原文支持 → supported
   - 原文没有但不与原文矛盾 → uncertain（不要因此阻塞）
6. contradicted 必须给出 source_quote，且引文必须来自下面的证据。
7. source_quote 必须逐字来自证据里的 text；不要改写，不要虚构。
8. replacement 只在问题可以明确修正时给出，是替换 claim.quote 的完整修正句；否则留空。

只输出 JSON：
{{"checks": [
  {{
    "claim_id": "c1",
    "status": "supported|misattributed|unsupported_video_specific|contradicted|author_correction_allowed|uncertain",
    "source_quote": "证据里的原句，没有就留空",
    "source_span_ids": ["t0001"],
    "confidence": "high|medium|low",
    "detail": "简短原因",
    "replacement": "可直接替换原句的修正文本，或空字符串"
  }}
]}}

待核查声明与候选证据：
{payload}
"""


def _parse_ids(value) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(x).strip() for x in value if str(x).strip())


_QUOTE_SPECIFIC = re.compile(r"(\d|[A-Za-z_]\w*\.\w+|[A-Za-z_]\w*\(\))")
_LOCAL_SPECIFIC = re.compile(
    r"(第\s*\d+\s*[行页个章节]"
    r"|\d+(?:\.\d+)*(?:%|℃|°|W|V|A|GB|MB|KB|ms|s|分钟|小时|元|块)?"
    r"|[A-Za-z_][A-Za-z0-9_+#.\-]{2,}\.(?:py|js|ts|java|cpp|go|rs|md|json|yaml|yml|txt)"
    r"|[A-Za-z_][A-Za-z0-9_]*\(\))"
)


def _valid_quote(quote: str, index: SourceIndex, hits, *, claim_text: str = "") -> bool:
    q = (quote or "").strip()
    if not q:
        return False
    nq = normalize_text(q)
    if len(nq) < 6:
        return False
    nc = normalize_text(claim_text)
    # 模型把笔记原句当成“反证”直接回传，不算证据。
    if nc and nq == nc:
        return False
    specific = bool(_QUOTE_SPECIFIC.search(q))
    candidate_hits = list(hits)
    # 模型可能引用与 claim 字面距离较远、但在同一段上下文中的原文；
    # 先按 claim 检索，找不到再用引文本身检索一次。
    if not any(nq in h.span.normalized for h in candidate_hits):
        candidate_hits.extend(index.search(q, limit=3))
    for hit in candidate_hits:
        source = hit.span.normalized
        if nq in source:
            return True
        if specific:
            continue
        # ASR 可能有少量错字/同音字；只对非具体文本做较严格的模糊匹配。
        ratio = difflib.SequenceMatcher(None, nq, source).ratio()
        if ratio >= 0.90 and len(nq) >= 10:
            return True
    return False


def _has_strong_hit(hits) -> bool:
    if not hits:
        return False
    for hit in hits:
        # 只有逐字命中，或“高重合 + 至少两个具体 token”才算强证据。
        # 不能因为任意一个文件名命中，就把模型的 unsupported 判定吞掉。
        if hit.exact:
            return True
        if hit.score >= 80.0 and len(hit.matched_tokens) >= 2:
            return True
    return False


_NUM = re.compile(r"-?\d+(?:\.\d+)?")
_NUMERIC_CLAIM = re.compile(r"(差|多|少|倍|约|合计|总共|平均|比例|百分比|增长|下降|除以|乘以)")
_INFERENCE = re.compile(
    r"(参数表|看不出来|看不出|隐藏|意味着|说明|实际上|更准确|严格来说|"
    r"我认为|推测|大概|可能|应该)"
)


def _numbers(text: str) -> list[float]:
    out: list[float] = []
    for m in _NUM.findall(text or ""):
        try:
            out.append(float(m))
        except ValueError:
            continue
    return out


def _numeric_derivable(claim: str, hits) -> bool:
    """作者用同一段候选证据里的数字算出的差值/比例，不按虚构处理。"""
    if not _NUMERIC_CLAIM.search(claim):
        return False
    claimed = [n for n in _numbers(claim)[:12] if abs(n) >= 10 or not float(n).is_integer()]
    if not claimed:
        return False
    for hit in hits[:6]:
        source = _numbers(hit.span.text)[:30]
        if len(source) < 2:
            continue
        candidates: set[float] = set()
        for i, a in enumerate(source):
            for b in source[i + 1 :]:
                candidates.add(abs(a - b))
                candidates.add(a + b)
                if b:
                    candidates.add(a / b)
        if all(any(abs(x - target) <= 0.011 for x in candidates) for target in claimed):
            return True
    return False


_NEGATION = re.compile(r"(?:不要|不能|禁止|无需|不必|别|没有|未|不应该|不得)")


def _local_supported(claim: Claim, index: SourceIndex) -> bool:
    """字面已经在来源里出现的高风险声明，不必再花模型调用。"""
    if claim.relation != "video_specific":
        return index.has_text(claim.quote)
    tokens = [m.group(0) for m in _LOCAL_SPECIFIC.finditer(claim.quote)]
    if not tokens:
        return index.has_text(claim.quote)
    claim_negated = bool(_NEGATION.search(claim.quote))

    # 所有具体 token 必须在同一个证据 span 内，不能 A 处的文件名 + B 处的
    # 数字拼出一条“看起来支持”的假证据。
    def _token_in(token: str, hay: str) -> bool:
        t = normalize_text(token)
        if not t:
            return False
        if re.fullmatch(r"\d+(?:\.\d+)?", t):
            # "1" 不能被 "100"/"2021" 子串命中。
            return re.search(rf"(?<![\d.]){re.escape(t)}(?![\d.])", hay) is not None
        return t in hay

    for span in index.spans:
        hay = span.normalized
        # 原句说“不要设成 120”，不能因为证据里出现 120 就判支持。
        if bool(_NEGATION.search(span.text)) != claim_negated:
            continue
        if all(_token_in(token, hay) for token in tokens):
            return True
    return False


def _check_claim(claim: Claim, raw: dict, index: SourceIndex, hits) -> ClaimCheck:
    status = str(raw.get("status") or "uncertain").strip().lower()
    source_quote = str(raw.get("source_quote") or "").strip()
    span_ids = _parse_ids(raw.get("source_span_ids"))
    confidence = str(raw.get("confidence") or "low").strip().lower()
    detail = str(raw.get("detail") or "").strip()[:500]
    replacement = str(raw.get("replacement") or "").strip()[:2000]

    # 作者补充/纠正：不要求原文出现；原文与它的“矛盾”也不自动等于错误。
    if claim.relation in {"author_correction", "author_supplement"}:
        if status == "contradicted" and not _valid_quote(source_quote, index, hits, claim_text=claim.quote):
            return ClaimCheck(
                claim.id,
                "uncertain",
                confidence="low",
                detail="作者补充与证据的具体冲突无法核实",
            )
        return ClaimCheck(
            claim.id,
            "author_correction_allowed" if claim.relation == "author_correction" else "supported",
            source_quote=source_quote,
            source_span_ids=span_ids,
            confidence=confidence or "medium",
            detail=detail or "作者补充/纠正，不要求在原文出现",
            replacement="",
        )

    if not index.spans:
        return ClaimCheck(
            claim.id,
            "uncertain",
            confidence="low",
            detail="没有可用的转写/画面证据，无法判定",
        )

    # 非严格的世界知识只提示，不阻塞；后续可用 strict 模式扩展。
    if claim.relation == "general_fact":
        if status == "contradicted" and _valid_quote(source_quote, index, hits, claim_text=claim.quote):
            return ClaimCheck(
                claim.id, "contradicted", source_quote, span_ids, confidence or "medium", detail, replacement
            )
        return ClaimCheck(
            claim.id,
            "supported" if status == "supported" else "uncertain",
            source_quote=source_quote
            if _valid_quote(source_quote, index, hits, claim_text=claim.quote)
            else "",
            source_span_ids=span_ids,
            confidence=confidence,
            detail=detail,
        )

    # 归属：默认只看转写；但“画面/PPT/屏幕/演示”本身就在主张视觉证据，
    # 必须把视觉 span 一起纳入，不能因为它是画面就直接判无证据。
    if claim.relation == "source_attribution":
        visual_claim = any(x in claim.quote for x in ("画面", "PPT", "屏幕", "演示", "界面"))
        attr_hits = hits if visual_claim else [h for h in hits if h.span.kind == "transcript"]
        if status == "misattributed":
            if _has_strong_hit(attr_hits):
                return ClaimCheck(
                    claim.id,
                    "uncertain",
                    confidence="low",
                    detail="模型认为归属不符，但检索到相近转写，需人工核对",
                )
            return ClaimCheck(
                claim.id,
                "misattributed",
                confidence=confidence or "medium",
                detail=detail or "原文没有对应归属依据",
                replacement=replacement,
            )
        if not _valid_quote(source_quote, index, attr_hits, claim_text=claim.quote):
            return ClaimCheck(
                claim.id,
                "uncertain",
                confidence="low",
                detail="模型说支持，但没有给出可验证的原文引文",
            )
        if status == "contradicted":
            return ClaimCheck(
                claim.id, "contradicted", source_quote, span_ids, confidence, detail, replacement
            )
        if status == "supported":
            return ClaimCheck(claim.id, "supported", source_quote, span_ids, confidence, detail)
        return ClaimCheck(
            claim.id,
            "uncertain",
            confidence=confidence or "low",
            detail=detail or "归属判定不确定",
        )

    # 具体视频信息：没有证据才阻塞；有相近证据时交给人工。
    if claim.relation == "video_specific":
        if status == "unsupported_video_specific":
            if _has_strong_hit(hits):
                return ClaimCheck(
                    claim.id,
                    "uncertain",
                    confidence="low",
                    detail="模型认为无依据，但检索到相近原文，需人工核对",
                )
            if _INFERENCE.search(claim.quote):
                return ClaimCheck(
                    claim.id,
                    "uncertain",
                    confidence="low",
                    detail="这是作者推论/解释，不按视频具体事实阻塞；建议人工核对措辞",
                )
            if _numeric_derivable(claim.quote, hits):
                return ClaimCheck(
                    claim.id,
                    "author_correction_allowed",
                    confidence="medium",
                    detail="数字可由原文数据计算得到，按作者换算处理，不阻塞",
                )
            return ClaimCheck(
                claim.id,
                "unsupported_video_specific",
                confidence=confidence or "medium",
                detail=detail or "原文/画面没有这条具体信息",
                replacement=replacement,
            )
        if status == "contradicted":
            if not _valid_quote(source_quote, index, hits, claim_text=claim.quote):
                return ClaimCheck(claim.id, "uncertain", confidence="low", detail="反证引文无法验证")
            return ClaimCheck(
                claim.id, "contradicted", source_quote, span_ids, confidence, detail, replacement
            )
        if status != "supported":
            return ClaimCheck(
                claim.id,
                "uncertain",
                confidence=confidence or "low",
                detail=detail or "具体事实判定不确定",
            )
        if not _valid_quote(source_quote, index, hits, claim_text=claim.quote):
            return ClaimCheck(
                claim.id,
                "uncertain",
                confidence="low",
                detail="模型说支持，但没有给出可验证的原文引文",
            )
        return ClaimCheck(claim.id, "supported", source_quote, span_ids, confidence, detail)

    # 普通事实：只有带可验证反证时才升级为 contradicted。
    if status == "contradicted" and _valid_quote(source_quote, index, hits, claim_text=claim.quote):
        return ClaimCheck(claim.id, "contradicted", source_quote, span_ids, confidence, detail, replacement)
    return ClaimCheck(
        claim.id, "supported" if status == "supported" else "uncertain", confidence=confidence, detail=detail
    )


def verify_claims(
    client,
    claims: list[Claim],
    index: SourceIndex,
    *,
    note: str = "",
    max_claims: int = 60,
    batch_size: int = 12,
) -> FactReport:
    """分批调用模型核对 claims，并过滤掉无法验证的阻塞项。

    分批而不是一次塞 40 条：中文引文很长，40 条 claim + Top-5 证据很容易
    把上下文撑爆，反而让模型漏答。每批 16 条，模型更容易逐条落实。
    """
    if not claims:
        return FactReport()
    # 先保留最可能造成事实风险的 claim，避免前面的表头/补充把预算吃光。
    priority = {"source_attribution": 0, "video_specific": 1}
    ordered = sorted(
        claims,
        key=lambda c: (priority.get(c.relation, 2), 0 if c.kind in {"number", "api", "file", "quote"} else 1),
    )
    chosen = ordered[:max_claims]
    truncated = max(0, len(claims) - len(chosen))
    checks: list[ClaimCheck] = []
    to_verify: list[Claim] = []
    for claim in chosen:
        if claim.relation in {"author_correction", "author_supplement"}:
            checks.append(
                ClaimCheck(
                    claim.id,
                    "author_correction_allowed",
                    confidence="medium",
                    detail="作者补充/纠正，不要求原文出现",
                )
            )
        elif claim.relation == "general_fact" and claim.kind not in {"number", "api", "file", "quote"}:
            # 普通叙述性事实默认只做提示；不把“世界知识”当硬阻塞。
            checks.append(
                ClaimCheck(
                    claim.id,
                    "uncertain",
                    confidence="low",
                    detail="普通事实/作者观点，未做原文级阻塞",
                )
            )
        elif _local_supported(claim, index):
            checks.append(
                ClaimCheck(
                    claim.id,
                    "supported",
                    confidence="high",
                    detail="原文/画面中直接出现，无需模型复核",
                )
            )
        else:
            to_verify.append(claim)

    hits_by_claim = {c.id: index.search(c.quote, limit=4) for c in to_verify}
    by_id = {c.id: c for c in to_verify}
    if not to_verify:
        report = FactReport(claims=chosen, checks=checks)
        if truncated:
            report.extra_warnings.append(f"另有 {truncated} 条 claim 超出核查上限，未检查")
        return report

    for start in range(0, len(to_verify), batch_size):
        batch = to_verify[start : start + batch_size]
        evidence: dict[str, list[dict]] = {}
        for claim in batch:
            evidence[claim.id] = [
                {
                    "span_id": h.span.id,
                    "kind": h.span.kind,
                    "text": h.span.text[:1200],
                }
                for h in hits_by_claim.get(claim.id, [])
            ]
        payload = {
            "claims": [c.to_dict() for c in batch],
            "evidence": evidence,
        }
        try:
            data = client.chat_json(
                VERIFY_SYSTEM,
                VERIFY_PROMPT.format(payload=json.dumps(payload, ensure_ascii=False)),
                max_tokens=8000,
                **({"reasoning_effort": "low"} if getattr(client, "reasoning_effort", None) else {}),
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            # 单批超时/脏响应不能丢掉前面已经核完的批次；本批降级为待人工核对。
            for claim in batch:
                checks.append(
                    ClaimCheck(
                        claim.id,
                        "uncertain",
                        confidence="low",
                        detail=f"本批核查失败（{type(e).__name__}），保留正文待核对",
                    )
                )
            continue
        raw_checks = data.get("checks") if isinstance(data, dict) else data
        if not isinstance(raw_checks, list):
            raw_checks = []
        for item in raw_checks:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("claim_id") or "").strip()
            claim = by_id.get(cid)
            if claim is None:
                continue
            checks.append(_check_claim(claim, item, index, hits_by_claim.get(cid, [])))

    # 模型漏掉的 claim 一律 advisory，不因为“没返回”而阻塞。
    returned = {c.claim_id for c in checks}
    for claim in to_verify:
        if claim.id not in returned:
            checks.append(
                ClaimCheck(
                    claim.id,
                    "uncertain",
                    confidence="low",
                    detail="核查模型没有给出结论",
                )
            )
    report = FactReport(claims=chosen, checks=checks)
    if truncated:
        report.extra_warnings.append(f"另有 {truncated} 条 claim 超出核查上限，未检查")
    return report
