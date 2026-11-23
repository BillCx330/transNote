"""课程笔记的事实核查层。"""

from .audit import audit_note
from .index import SourceIndex, normalize_text
from .models import Claim, ClaimCheck, FactReport, SourceHit, SourceSpan

__all__ = [
    "Claim",
    "ClaimCheck",
    "FactReport",
    "SourceHit",
    "SourceIndex",
    "SourceSpan",
    "audit_note",
    "normalize_text",
]
