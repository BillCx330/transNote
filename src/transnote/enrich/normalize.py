"""文本清洗：把碎片化的 cue 变成长短适中、可直接阅读的段落。

一条重要原则：**噪声只标记、不删除**。
笔记里确实不该出现"嗯嗯啊啊"，但时间轴必须连续——删掉一段会让后面所有
[00:12:30] 的锚点偏移。所以噪声段保留位置、标 `noise`，渲染时跳过、计时时计入。
"""

from __future__ import annotations

import re

from ..domain.models import Segment

FILLERS = {"嗯", "啊", "呃", "额", "哦", "唉", "哎", "那个", "然后", "就是", "这个", "对对对", "是是是"}
# 英文只收纯语气词。像 "so" / "well" / "you know" 在短 cue 里也可能是正常
# 句子成分，收进来会误删内容；这些交给模型和人工判断。
_EN_FILLERS = {"um", "uh", "uhm", "umm", "erm", "er", "ah", "oh", "hmm", "mm", "mhm", "huh", "eh"}
PUNCT_CHARS = set("，。！？、；：\"\"''（）《》〈〉【】…—·,.!?;:()[]{}<>-~ *#|/\\\t")


def _is_noise(text: str, duration_ms: int) -> bool:
    stripped = "".join(ch for ch in text if ch not in PUNCT_CHARS).strip()
    if not stripped:
        return True
    # 只剩符号（ASR 偶尔吐出一个 "*"）也算噪声
    if not any(ch.isalnum() for ch in stripped):
        return True
    key = stripped.lower()
    return (key in FILLERS or key in _EN_FILLERS) and duration_ms < 1200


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


def _join_fragments(left: str, right: str) -> str:
    """合并碎片时按语言补空格。

    ASR 的英文 cue 常被切成 "The" / "result"，直接相加会得到 "Theresult"。
    中文之间不加空格；中文和英文相邻、英文单词/句子之间则补一个。
    """
    if not left:
        return right
    if not right:
        return left
    a, b = left[-1], right[0]
    if a.isspace() or b.isspace():
        return left + right
    a_is_cjk, b_is_cjk = _is_cjk(a), _is_cjk(b)
    if a_is_cjk and b_is_cjk:
        return left + right
    if a_is_cjk:
        return left + (" " if b.isascii() and b.isalnum() else "") + right
    if b_is_cjk:
        return left + (" " if a.isascii() and a.isalnum() else "") + right
    # 英文：单词之间、句末标点之后补空格。保留 "3.14"、"a,b" 这类原样。
    if a.isascii() and b.isascii() and (a.isalnum() or a in ".,!?;:") and b.isalnum():
        return left + " " + right
    return left + right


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
            confs = [c for c in (buf.confidence, s.confidence) if c is not None]
            conf = min(confs) if confs else None
            buf = Segment(
                id=buf.id,
                start_ms=buf.start_ms,
                end_ms=s.end_ms,
                text=_join_fragments(buf.text, s.text),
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
    """字幕没有置信度时，用"字/秒"做启发式异常检测。

    中文按"字"计，正常语速约 3–8 字/秒；英文按可见字符计（含字母数字，
    不含空格），正常约 8–25 字符/秒。用同一套 1.5–12 会把正常英文
    大量误标成 low_conf。
    """
    # 极短语气句不做 CPS 推断；人工字幕仍可标出明显异常的语速。
    if len(seg.text.strip()) < 4:
        return None
    dur = seg.end_ms - seg.start_ms
    if dur <= 0:
        return None
    cjk = sum(1 for ch in seg.text if _is_cjk(ch))
    visible = sum(1 for ch in seg.text if not ch.isspace())
    if not visible:
        return None
    cps = visible / (dur / 1000)
    if cjk * 2 >= visible:  # 以中文为主
        low, high = 1.5, 12.0
    else:
        low, high = 1.5, 30.0
    if cps < low or cps > high:
        return 0.4
    return None


def normalize(
    segments: list[Segment],
    *,
    drop_noise: bool = True,
    t2s: bool = True,
) -> list[Segment]:
    # 繁转简必须在去重/合并之前：否则“這個”和“这个”会被当成两句，
    # 也无法把同义的繁体/简体碎片合并。
    texts = _maybe_t2s([s.text for s in segments], t2s)
    prepared = [
        Segment(
            id=s.id,
            start_ms=s.start_ms,
            end_ms=s.end_ms,
            text=text,
            source=s.source,
            confidence=s.confidence,
            flags=list(s.flags),
        )
        for s, text in zip(segments, texts, strict=False)
    ]
    segs = _dedupe(prepared)
    segs = _merge_fragments(segs)

    out: list[Segment] = []
    for i, seg in enumerate(segs, start=1):
        text = re.sub(r"\s+", " ", seg.text).strip()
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
