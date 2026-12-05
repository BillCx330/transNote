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
# B 站 AI 字幕对象名是 <aid><cid><摘要>，摘要长度已知，可从末尾精确切开。
_AI_PROD_MARKER = "/bfs/ai_subtitle/prod/"
_DIGEST_LENGTHS = (16, 32, 40, 64, 128)
_HEX_RE = re.compile(r"^[0-9a-f]+$", re.I)
# WebVTT 允许省略小时位：`00:12.500 --> 00:15.000`。
_SRT_TIME_SHORT = re.compile(r"(\d{1,3}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2})[,.](\d{1,3})")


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
        if m:
            start = _to_ms(*m.group(1, 2, 3, 4))
            end = _to_ms(*m.group(5, 6, 7, 8))
        else:
            m = _SRT_TIME_SHORT.search(lines[idx])
            if not m:
                continue
            start = _to_ms("0", m.group(1), m.group(2), m.group(3))
            end = _to_ms("0", m.group(4), m.group(5), m.group(6))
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


def _strip_url_query(url: str) -> str:
    raw = str(url or "")
    end = len(raw)
    for sep in ("?", "#"):
        pos = raw.find(sep)
        if pos >= 0:
            end = min(end, pos)
    return raw[:end]


def _is_digest(text: str) -> bool:
    return len(text) in _DIGEST_LENGTHS and bool(_HEX_RE.match(text))


def subtitle_ownership(url: str, aid: int | None, cid: int | None) -> str:
    """判断 AI 字幕 URL 是否属于 aid+cid：verified / foreign / query。

    B 站未签名的 `player/v2` 在风控降级时会把**其他视频**的 ai-zh 当成
    本集的字幕返回。实测 P34 连续请求会随机混入健身、影视、苹果评测等
    字幕，其中一条 604 句电影解说覆盖率仍是 100%，只靠覆盖率/句数无法
    识别。AI 字幕对象名是 `<aid><cid><摘要>`，摘要是定长十六进制，
    因此可以从末尾切出 aid+cid 做确定性校验。

    自动翻译（`prod/<摘要>`）和人工 CC（`bfs/subtitle/<sha1>`）没有
    aid+cid 前缀，返回 query，仍交给覆盖率/密度闸门判断。
    """
    if not aid or not cid:
        return "query"
    path = _strip_url_query(url)
    # 去掉 scheme + authority，兼容 `//aisubtitle.hdslb.com/...`
    endpoint = re.match(r"^(?:[a-z][a-z0-9+.-]*:)?//[^/]*", path, re.I)
    if endpoint:
        path = path[endpoint.end() :]
    pos = path.find(_AI_PROD_MARKER)
    if pos < 0:
        return "query"
    body = path[pos + len(_AI_PROD_MARKER) :].split("/", 1)[0]
    # 个别旧对象名带 .json；摘要本身不含点，去掉扩展名再校验。
    if "." in body:
        body = body.rsplit(".", 1)[0]
    expected = f"{aid}{cid}"
    if body.startswith(expected):
        return "verified" if _is_digest(body[len(expected) :]) else "foreign"
    # <其他 aid+cid><摘要>：数字前缀至少 16 位，避免把纯摘要文件误判。
    for length in _DIGEST_LENGTHS:
        if len(body) <= length:
            continue
        ids = body[:-length]
        if len(ids) >= 16 and ids.isdigit() and _is_digest(body[-length:]):
            return "foreign"
    return "query"


def pick_subtitle_candidates(
    subs: list[dict],
    prefer_lang: list[str],
    *,
    aid: int | None = None,
    cid: int | None = None,
) -> list[dict]:
    """按语言优先级返回**所有**可用候选，人工字幕排在 AI 前面。

    同一个语言可能同时出现多条 AI 字幕，而且 B 站 `player/v2` 偶尔会返回
    另一条视频的 ai-zh（实测 P46：v2 102 句无关内容，wbi 434 句才是本集）。
    所以不能只留一条；调用方需要下载后按覆盖率/句数挑真正对应本集的。

    已知 aid/cid 时，先按字幕 URL 的归属前缀丢弃 foreign 轨——串集字幕
    可能句数和覆盖率都正常，下载后再判断就晚了。
    """
    if not subs:
        return []

    ordered: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    def add(s: dict) -> None:
        lan = str(s.get("lan") or "")
        url = str(s.get("subtitle_url") or "")
        if not lan or not url:
            return  # 空 URL = 还在生成，不是可用字幕
        ownership = subtitle_ownership(url, aid, cid)
        if ownership == "foreign":
            return
        key = (lan, str(s.get("id_str") or s.get("id") or ""), url)
        if key in seen:
            return
        seen.add(key)
        item = dict(s)
        item["_ownership"] = ownership
        ordered.append(item)

    # 先按配置语言顺序；同语言先人工，再已验证归属的 AI，最后 query 型 AI
    for lan in prefer_lang:
        for s in subs:
            s_lan = str(s.get("lan") or "")
            if s_lan == lan and not s_lan.startswith("ai"):
                add(s)
        for s in subs:
            s_lan = str(s.get("lan") or "")
            if (
                s_lan == lan
                and s_lan.startswith("ai")
                and subtitle_ownership(str(s.get("subtitle_url") or ""), aid, cid) == "verified"
            ):
                add(s)
        for s in subs:
            s_lan = str(s.get("lan") or "")
            if s_lan == lan and s_lan.startswith("ai"):
                add(s)

    # 兜底：优先人工中文，再其余语言；保持接口返回顺序
    for s in subs:
        lan = str(s.get("lan") or "")
        if not lan.startswith("ai") and lan.startswith("zh"):
            add(s)
    for s in subs:
        add(s)
    return ordered


def pick_subtitle(subs: list[dict], prefer_lang: list[str]) -> dict | None:
    """兼容旧调用：返回候选里的第一条。新代码应下载候选后做质量比较。"""
    candidates = pick_subtitle_candidates(subs, prefer_lang)
    return candidates[0] if candidates else None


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
    doc = SubtitleDoc(source=source, lan=lan, is_machine=is_machine, cues=cues, duration_ms=duration_ms)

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

    # AI 字幕串集/切片错误时，最明显的特征是"句数密度"离谱：
    # 实测 P17 的 ai-zh 把另一条视频的 731 句塞进 107 秒（6.8 句/秒）。
    # 人工字幕可能是逐词/逐字轴，不做这个限制。
    if is_machine and duration_ms > 0:
        density = len(cues) / (duration_ms / 1000.0)
        if density > 2.5:
            issues.append(f"dense:{density:.1f}/s")

    # 大量重复（AI 字幕在静音段会重复上一句）
    dup = sum(1 for a, b in zip(cues, cues[1:], strict=False) if a.text == b.text)
    if len(cues) > 20 and dup / len(cues) > 0.3:
        issues.append(f"repetitive:{dup / len(cues):.2f}")

    doc.issues = issues
    return doc


def is_usable(doc: SubtitleDoc) -> bool:
    """能用 = 有内容且不是占位/串集字幕。覆盖率不足仍然可用（后续补缺口）。"""
    return bool(doc.cues) and not any(
        i.startswith("placeholder") or i.startswith("dense") or i == "empty" for i in doc.issues
    )
