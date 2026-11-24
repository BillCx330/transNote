"""原文/画面证据索引。

只用轻量的字符 n-gram 检索，不引入向量库。目标是给事实核查模型提供
Top-K 候选，而不是用它单独判定“没有依据”。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .models import SourceHit, SourceSpan

# 保留字母、数字、汉字和常见代码符号；标点/空白归一化掉。
_NORM_KEEP = re.compile(r"[^\w\u4e00-\u9fff+#._%\-]+", re.UNICODE)
_SPECIFIC = re.compile(
    r"""(?x)
    \d+(?:\.\d+)*(?:%|℃|°|W|V|A|GB|MB|KB|ms|s|分钟|小时|元|块)?
    |[A-Za-z_][A-Za-z0-9_+#.\-]{2,}
    """,
)


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    return _NORM_KEEP.sub("", text)


def _grams(text: str, n: int = 2) -> set[str]:
    text = normalize_text(text)
    if len(text) < n:
        return {text} if text else set()
    return {text[i : i + n] for i in range(len(text) - n + 1)}


def _overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    # 分母用查询长度：短证据段命中几个常见二元组，不能因此变成“强证据”。
    return len(a & b) / max(1, len(a))


@dataclass(slots=True)
class SourceIndex:
    spans: list[SourceSpan]
    _grams: dict[str, set[str]]

    @classmethod
    def build(cls, spans: list[SourceSpan]) -> "SourceIndex":
        clean: list[SourceSpan] = []
        grams: dict[str, set[str]] = {}
        for span in spans:
            text = (span.text or "").strip()
            if not text:
                continue
            key = span.id
            # 同一 id 理论上不会重复；保留第一条，避免重复证据灌水。
            if key in grams:
                continue
            clean.append(span)
            grams[key] = _grams(text)
        return cls(spans=clean, _grams=grams)

    @classmethod
    def from_texts(
        cls,
        segments: list[dict] | None = None,
        visual_text: str = "",
    ) -> "SourceIndex":
        """从已经序列化的 segments 或纯画面文字构建索引。"""
        spans: list[SourceSpan] = []
        transcript = [
            (str(seg.get("text") or "").strip(), int(seg.get("start_ms") or 0))
            for seg in (segments or [])
        ]
        # 单句 span 会让“默认超时 / 是 120 秒”这种跨句事实既检不出也验不过。
        # 用 3 句滑动窗口建索引，允许模型引用跨句原文；检索仍只取 Top-K。
        for i in range(len(transcript)):
            window = [t for t, _ in transcript[i : i + 3] if t]
            text = " ".join(window).strip()
            if not text:
                continue
            spans.append(
                SourceSpan(
                    id=f"t{i + 1:04d}",
                    kind="transcript",
                    text=text,
                    normalized=normalize_text(text),
                    start_ms=transcript[i][1],
                )
            )
        visual = (visual_text or "").strip()
        if visual:
            # 画面摘要按帧/行切开，并去掉时间戳：否则整段 6000 字会变成
            # 一个“强证据”，共享几个常见二元组就能压过真实判定。
            for i, chunk in enumerate(
                [p.strip() for p in visual.splitlines() if p.strip()],
                start=1,
            ):
                chunk = re.sub(r"^\s*\[\d{1,2}:\d{2}(?::\d{2})?\]\s*", "", chunk)
                if not chunk:
                    continue
                spans.append(
                    SourceSpan(
                        id=f"v{i:04d}",
                        kind="visual",
                        text=chunk,
                        normalized=normalize_text(chunk),
                    )
                )
        return cls.build(spans)

    def _specific_tokens(self, query: str) -> list[str]:
        out: list[str] = []
        for m in _SPECIFIC.finditer(query or ""):
            token = m.group(0).strip()
            if len(normalize_text(token)) >= 2 and token not in out:
                out.append(token)
        return out

    def search(self, query: str, *, limit: int = 5) -> list[SourceHit]:
        q = normalize_text(query)
        if not q or not self.spans:
            return []
        qgrams = _grams(query)
        tokens = self._specific_tokens(query)
        hits: list[SourceHit] = []
        for span in self.spans:
            hay = span.normalized
            exact = q in hay
            score = 0.0
            if exact:
                score = 100.0 + min(20.0, len(q) / max(1, len(hay)) * 20)
            else:
                score = _overlap(qgrams, self._grams.get(span.id, set())) * 100
            matched = tuple(t for t in tokens if normalize_text(t) in hay)
            if matched:
                # 具体数字/API/文件名命中时提高权重，但不要用它直接判“没有”。
                score += min(30.0, 8.0 * len(matched))
            if score > 0:
                hits.append(
                    SourceHit(
                        span=span,
                        score=round(score, 3),
                        exact=exact,
                        matched_tokens=matched,
                    )
                )
        hits.sort(key=lambda h: (-h.score, h.span.id))
        return hits[:limit]

    def best_score(self, query: str) -> float:
        hits = self.search(query, limit=1)
        return hits[0].score if hits else 0.0

    def has_text(self, quote: str) -> bool:
        q = normalize_text(quote)
        if not q:
            return False
        return any(q in span.normalized for span in self.spans)

    def contains_token(self, token: str) -> bool:
        t = normalize_text(token)
        if not t:
            return False
        return any(t in span.normalized for span in self.spans)

    def to_dict(self) -> dict:
        return {
            "spans": [s.to_dict() for s in self.spans],
            "count": len(self.spans),
        }
