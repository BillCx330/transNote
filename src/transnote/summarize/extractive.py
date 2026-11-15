"""抽取式兜底：没有 API Key 或模型全挂时，仍然给出一份有结构的东西。

定位很明确——**保证工具可用，不追求好看**。
所以它不编标题、不编代码、不编导语，只做一件事：按章节挑出信息量最高的几句话。
"""

from __future__ import annotations

import math
import re
from collections import Counter

from ..domain.models import Segment
from .schema import NoteSummary

_SPLIT = re.compile(r"(?<=[。！？!?；;])")


def _sentences(segs: list[Segment]) -> list[tuple[str, Segment]]:
    out: list[tuple[str, Segment]] = []
    for s in segs:
        if "noise" in s.flags:
            continue
        for part in _SPLIT.split(s.text):
            part = part.strip()
            if len(part) >= 8:
                out.append((part, s))
    return out


def _bigrams(text: str) -> list[str]:
    clean = re.sub(r"[\s，。！？、；：\"'（）()\[\]【】…—·,.!?;:-]", "", text)
    return [clean[i : i + 2] for i in range(len(clean) - 1)]


def _score(sents: list[tuple[str, Segment]]) -> list[float]:
    counter = Counter()
    for text, _ in sents:
        counter.update(_bigrams(text))
    scores: list[float] = []
    for i, (text, _) in enumerate(sents):
        grams = _bigrams(text)
        if not grams:
            scores.append(0.0)
            continue
        base = sum(math.log1p(counter[g]) for g in grams) / math.sqrt(len(grams))
        n = len(text)
        penalty = 0.5 if n < 12 else (0.7 if n > 70 else 1.0)
        if text.rstrip().endswith(("？", "?")):
            penalty *= 0.75
        if text.startswith(("但是", "然后", "所以", "就是", "因为")):
            penalty *= 0.85
        bonus = 1.15 if i == 0 else 1.0
        scores.append(base * penalty * bonus)
    return scores


def summarize_extractive(
    episode_title: str,
    sections: list,
    segments: list[Segment],
    *,
    per_section: int = 5,
) -> NoteSummary:
    by_id = {s.id: s for s in segments}
    blocks: list[str] = []
    n = 0

    for sec in sections:
        segs = [by_id[i] for i in sec.seg_ids if i in by_id]
        if not segs:
            continue
        sents = _sentences(segs)
        if not sents:
            continue
        scores = _score(sents)
        top = sorted(range(len(sents)), key=lambda i: scores[i], reverse=True)[:per_section]
        picked = sorted(top)
        bullets = [sents[i][0] for i in picked]
        if not bullets:
            continue
        n += 1
        blocks.append(f"## {n}. {sec.title}")
        blocks.append("")
        blocks.extend(f"- {b}" for b in bullets)
        blocks.append("")

    return NoteSummary(
        mode="extractive",
        model="",
        note_title=episode_title,
        content_type="general",
        markdown="\n".join(blocks).strip(),
    )
