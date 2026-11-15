"""文本清洗：把碎片化的 cue 变成长短适中、可直接阅读的段落。

一条重要原则：**噪声只标记、不删除**。
笔记里确实不该出现"嗯嗯啊啊"，但时间轴必须连续——删掉一段会让后面所有
[00:12:30] 的锚点偏移。所以噪声段保留位置、标 `noise`，渲染时跳过、计时时计入。
"""

from __future__ import annotations

import re

from ..domain.models import Segment

FILLERS = {"嗯", "啊", "呃", "额", "哦", "唉", "哎", "那个", "然后", "就是", "这个", "对对对", "是是是"}
PUNCT_CHARS = set("，。！？、；：\"\"''（）《》〈〉【】…—·,.!?;:()[]{}<>-~ *#|/\\\t")


def _is_noise(text: str, duration_ms: int) -> bool:
    stripped = "".join(ch for ch in text if ch not in PUNCT_CHARS).strip()
    if not stripped:
        return True
    # 只剩符号（ASR 偶尔吐出一个 "*"）也算噪声
    if not any(ch.isalnum() for ch in stripped):
        return True
    return stripped in FILLERS and duration_ms < 1200


def _maybe_t2s(texts: list[str], enabled: bool) -> list[str]:
    """繁转简。

    不再做"抽样比例"判断——实测 Whisper 会在长音频中途从简体切成繁体，
    只检查开头 200 条会漏掉后半段。转换本身是幂等的，对已简体的文本
    几乎没有开销（500 段约 1 秒），所以直接全量转。
    """
    if not enabled:
        return texts
    try:
        import opencc  # type: ignore
    except ImportError:
        return texts  # 没装就保持原样，不擅自替换字符
    conv = opencc.OpenCC("t2s")
    return [conv.convert(t) for t in texts]


def _is_cjk(ch: str) -> bool:
    return bool(ch) and "\u4e00" <= ch <= "\u9fff"


_HALF_TO_FULL = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；"}


def _fix_punct(text: str) -> str:
    """把中文旁边误用的半角标点换成全角。

    Whisper 输出的中文经常是"八年,八年,我們…"，读起来很别扭。
    只在前一个字符是汉字时才换，避免破坏 3.14、a,b、URL 里的半角符号。
    """
    if not any(ch in _HALF_TO_FULL for ch in text):
        return text
    out: list[str] = []
    for i, ch in enumerate(text):
        repl = _HALF_TO_FULL.get(ch)
        if repl and i > 0 and _is_cjk(text[i - 1]):
            out.append(repl)
        else:
            out.append(ch)
    return "".join(out)


def _dedupe(segs: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for s in segs:
        if out and s.text == out[-1].text and s.start_ms - out[-1].end_ms < 200:
            continue
        out.append(s)
    return out


def _merge_fragments(segs: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    buf: Segment | None = None
    for s in segs:
        if buf is None:
            buf = s
            continue
        gap = s.start_ms - buf.end_ms
        short = (buf.end_ms - buf.start_ms) < 1200 and len(buf.text) < 6
        # 噪声段不参与合并：把"嗯"并进下一句会得到"嗯今天我们讲…"，
        # 比单独标记成噪声更难处理。
        noise = _is_noise(buf.text, buf.end_ms - buf.start_ms)
        if short and gap < 500 and not noise:
            conf = buf.confidence if s.confidence is None else s.confidence
            buf = Segment(
                id=buf.id,
                start_ms=buf.start_ms,
                end_ms=s.end_ms,
                text=buf.text + s.text,
                source=buf.source,
                confidence=conf,
                flags=[],
            )
        else:
            out.append(buf)
            buf = s
    if buf is not None:
        out.append(buf)
    return out


def _cps_flag(seg: Segment) -> float | None:
    """字幕没有置信度时，用"字/秒"做启发式异常检测。"""
    dur = seg.end_ms - seg.start_ms
    if dur <= 0:
        return None
    cps = len(seg.text) / (dur / 1000)
    if cps < 1.5 or cps > 12:
        return 0.4
    return None


def normalize(
    segments: list[Segment],
    *,
    drop_noise: bool = True,
    t2s: bool = True,
) -> list[Segment]:
    segs = _dedupe(segments)
    segs = _merge_fragments(segs)
    texts = _maybe_t2s([s.text for s in segs], t2s)

    out: list[Segment] = []
    for i, (seg, text) in enumerate(zip(segs, texts), start=1):
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        text = _fix_punct(text)
        flags: list[str] = []
        if _is_noise(text, seg.end_ms - seg.start_ms) and drop_noise:
            flags.append("noise")
        conf = seg.confidence if seg.confidence is not None else _cps_flag(seg)
        if conf is not None and conf < 0.55:
            flags.append("low_conf")
        out.append(
            Segment(
                id=f"seg_{i:06d}",
                start_ms=seg.start_ms,
                end_ms=seg.end_ms,
                text=text,
                source=seg.source,
                confidence=conf,
                flags=flags,
            )
        )
    return out
