"""事实核查的数据结构。

这里刻意把“原文说了什么”和“笔记怎么写的”分开：
- Claim 描述笔记中的事实主张
- SourceSpan 描述转写/画面中的原始证据
- ClaimCheck 描述证据是否支持这条主张

作者补充、作者纠正和老师原话错误是三种不同的东西，不能共用一个“编造”标签。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


CLAIM_KINDS = {"fact", "number", "api", "file", "quote", "attribution", "other"}
CLAIM_SCOPES = {"video", "general"}
CLAIM_MODALITIES = {"asserted", "speculated", "author_note"}
CLAIM_RELATIONS = {
    "source_attribution",
    "video_specific",
    "author_correction",
    "author_supplement",
    "general_fact",
}
CHECK_STATUSES = {
    "supported",
    "misattributed",
    "unsupported_video_specific",
    "contradicted",
    "author_correction_allowed",
    "uncertain",
}


@dataclass(frozen=True, slots=True)
class Claim:
    id: str
    quote: str
    kind: str = "fact"
    scope: str = "general"
    modality: str = "asserted"
    relation: str = "general_fact"
    corrects: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "quote": self.quote,
            "kind": self.kind if self.kind in CLAIM_KINDS else "fact",
            "scope": self.scope if self.scope in CLAIM_SCOPES else "general",
            "modality": self.modality if self.modality in CLAIM_MODALITIES else "asserted",
            "relation": self.relation if self.relation in CLAIM_RELATIONS else "general_fact",
        }
        if self.corrects:
            out["corrects"] = self.corrects
        return out


@dataclass(frozen=True, slots=True)
class SourceSpan:
    id: str
    kind: str
    text: str
    normalized: str
    start_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "text": self.text,
            "start_ms": self.start_ms,
        }


@dataclass(frozen=True, slots=True)
class SourceHit:
    span: SourceSpan
    score: float
    exact: bool = False
    matched_tokens: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ClaimCheck:
    claim_id: str
    status: str
    source_quote: str = ""
    source_span_ids: tuple[str, ...] = ()
    confidence: str = "low"
    detail: str = ""
    replacement: str = ""

    @property
    def blocking(self) -> bool:
        return self.status in {
            "misattributed",
            "unsupported_video_specific",
            "contradicted",
        } and self.confidence in {"high", "medium"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "status": self.status if self.status in CHECK_STATUSES else "uncertain",
            "source_quote": self.source_quote,
            "source_span_ids": list(self.source_span_ids),
            "confidence": self.confidence,
            "detail": self.detail,
            "replacement": self.replacement,
            "blocking": self.blocking,
        }


@dataclass(slots=True)
class FactReport:
    claims: list[Claim] = field(default_factory=list)
    checks: list[ClaimCheck] = field(default_factory=list)
    extra_warnings: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> list[ClaimCheck]:
        return [c for c in self.checks if c.blocking]

    @property
    def advisory(self) -> list[ClaimCheck]:
        return [c for c in self.checks if not c.blocking]

    def audit_issues(self) -> list[dict[str, Any]]:
        """转换成阅读页/API 通用的 type/detail 结构。

        - misattributed -> 归属
        - unsupported_video_specific -> 编造（视频具体信息无依据）
        - contradicted -> 事实错误
        - 其他 -> 准确性（仅提示）
        """
        claim_by_id = {c.id: c for c in self.claims}
        out: list[dict[str, Any]] = []
        advisory_shown = 0
        labels = {
            "misattributed": "归属",
            "unsupported_video_specific": "编造",
            "contradicted": "事实错误",
        }
        for check in self.checks:
            claim = claim_by_id.get(check.claim_id)
            if claim is None:
                continue
            # 支持的声明和允许的作者补充不是“问题”，不要塞进审计列表。
            if not check.blocking and check.status in {"supported", "author_correction_allowed"}:
                continue
            # 普通事实的 uncertain 只表示“原文没提到”，不代表笔记写错；
            # 这类提示不该出现在阅读页。真正矛盾会以 contradicted 阻塞。
            if not check.blocking and check.status == "uncertain" and claim.relation == "general_fact":
                continue
            # 低置信度的 uncertain 极易变成表头/段首的噪声；但“模型没给出结论/
            # 引文无法验证”属于核查失败，必须露出来。
            if not check.blocking and check.status == "uncertain" and check.confidence == "low":
                failure = any(
                    key in check.detail
                    for key in ("没有给出结论", "无法验证", "不可验证", "没有可验证")
                )
                if not failure:
                    continue
            if not check.blocking:
                advisory_shown += 1
                if advisory_shown > 8:
                    continue
            kind = labels.get(check.status, "准确性")
            bits = [claim.quote]
            if check.detail:
                bits.append(check.detail)
            if check.source_quote:
                bits.append(f"依据：{check.source_quote}")
            out.append(
                {
                    "type": kind,
                    "detail": "；".join(bits)[:1200],
                    "claim": claim.to_dict(),
                    "status": check.status,
                    "source_quote": check.source_quote,
                    "source_span_ids": list(check.source_span_ids),
                    "confidence": check.confidence,
                    "blocking": check.blocking,
                }
            )
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "claims": [c.to_dict() for c in self.claims],
            "checks": [c.to_dict() for c in self.checks],
            "blocking": [c.to_dict() for c in self.blocking],
            "advisory": [c.to_dict() for c in self.advisory],
            "blocking_count": len(self.blocking),
            "advisory_count": len(self.audit_issues()) - len(self.blocking),
            "audit_issues": self.audit_issues(),
            "warnings": self.extra_warnings[:12],
        }
