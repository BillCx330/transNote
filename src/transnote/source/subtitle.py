"""字幕：解析、选择、质量闸门。

三种来源共用同一条下游：B 站 JSON、SRT 文件、ASR 输出。
质量闸门不负责"修好字幕"，只负责**判断它能不能用**——修是 normalize 的事。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..domain.models import Cue, SubtitleDoc
from ..errors import ErrorCode, FatalError

_SRT_TIME = re.compile(
    r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def _to_ms(h: str, m: str, s: str, frac: str) -> int:
    ms = int(frac.ljust(3, "0")[:3])
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + ms


def parse_srt(text: str) -> list[Cue]:
    """解析 SRT。容忍 BOM、CRLF、缺序号、多行文本。"""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[Cue] = []
    blocks = re.split(r"\n\s*\n", text)
    for block in blocks:
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        idx = 0
        if lines[0].strip().isdigit():
            idx = 1
        if idx >= len(lines):
            continue
        m = _SRT_TIME.search(lines[idx])
        if not m:
            continue
        start = _to_ms(*m.group(1, 2, 3, 4))
        end = _to_ms(*m.group(5, 6, 7, 8))
        content = " ".join(ln.strip() for ln in lines[idx + 1 :]).strip()
        if content:
            cues.append(Cue(start_ms=start, end_ms=max(end, start), text=content))
    return cues


def parse_bili_json(payload: dict) -> list[Cue]:
    """解析 B 站字幕 JSON：{"body":[{"from":0.12,"to":3.08,"content":"..."}]}"""
    body = payload.get("body") or []
    cues: list[Cue] = []
    for item in body:
        content = (item.get("content") or "").strip()
        if not content:
            continue
        start = int(round(float(item.get("from", 0)) * 1000))
        end = int(round(float(item.get("to", 0)) * 1000))
        cues.append(Cue(start_ms=start, end_ms=max(end, start), text=content))
    return cues


def load_subtitle_file(path: Path) -> list[Cue]:
    """手动导入：支持 .srt / .json（B 站格式）/ .vtt 简单降级。"""
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            return parse_bili_json(json.loads(raw))
        except json.JSONDecodeError as e:
            raise FatalError(ErrorCode.SUBTITLE_INVALID, f"{path.name} 不是合法 JSON：{e}") from e
    if suffix == ".vtt":
        # VTT 与 SRT 的时间轴格式接近，去掉头部即可复用解析器
        return parse_srt(re.sub(r"^WEBVTT.*?\n\n", "", raw, flags=re.S))
    return parse_srt(raw)


def pick_subtitle(subs: list[dict], prefer_lang: list[str]) -> dict | None:
    """按语言优先级挑一条。人工字幕优先于同语言的机器字幕。"""
    if not subs:
        return None
    by_lan: dict[str, dict] = {}
    for s in subs:
        lan = s.get("lan") or ""
        url = s.get("subtitle_url") or ""
        if not lan or not url:
            continue  # 空 URL = 还在生成，不是可用字幕
        # 同语言出现多条时，保留非 AI 的那条
        if lan not in by_lan or (by_lan[lan].get("ai_status") and not s.get("ai_status")):
            by_lan[lan] = s

    for lan in prefer_lang:
        if lan in by_lan:
            return by_lan[lan]
    # 兜底：优先人工中文，再任意
    for lan, s in by_lan.items():
        if not lan.startswith("ai") and lan.startswith("zh"):
            return s
    return next(iter(by_lan.values()), None)


def evaluate(
    cues: list[Cue],
    duration_ms: int,
    *,
    source: str,
    lan: str,
    is_machine: bool,
) -> SubtitleDoc:
    """质量闸门：只判断，不修复。"""
    issues: list[str] = []
    doc = SubtitleDoc(
        source=source, lan=lan, is_machine=is_machine, cues=cues, duration_ms=duration_ms
    )

    if not cues:
        issues.append("empty")
        doc.issues = issues
        return doc

    if duration_ms <= 0:
        issues.append("unknown_duration")
    elif doc.coverage < 0.90:
        issues.append(f"coverage:{doc.coverage:.2f}")

    avg_chars = sum(len(c.text) for c in cues) / len(cues)
    if avg_chars < 3:
        issues.append(f"placeholder:{avg_chars:.1f}")

    # 大量重复（AI 字幕在静音段会重复上一句）
    dup = sum(1 for a, b in zip(cues, cues[1:]) if a.text == b.text)
    if len(cues) > 20 and dup / len(cues) > 0.3:
        issues.append(f"repetitive:{dup / len(cues):.2f}")

    doc.issues = issues
    return doc


def is_usable(doc: SubtitleDoc) -> bool:
    """能用 = 有内容且不是占位字幕。覆盖率不足仍然可用（后续补缺口）。"""
    return bool(doc.cues) and not any(i.startswith("placeholder") or i == "empty" for i in doc.issues)
