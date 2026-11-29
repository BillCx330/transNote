"""从笔记中抽取可核查的事实主张。

只抽“可能被原文/画面支持或证伪”的句子，不做关键词扫描。
作者明确标成补充/纠正的内容也会被记录，但关系不同，后续不按原文缺失阻塞。
"""

from __future__ import annotations

import re

from .models import Claim

_ATTR = re.compile(
    r"(老师|原话|课上|视频里|画面里|原文|讲者|PPT)[^。！？!?；;\n]{0,24}"
    r"(说|讲|提到|强调|写|显示|给出|演示|打开|点击|输入|建议|提醒|展示|回答|解释)"
)
_ATTR_NEG = re.compile(
    r"(?:老师|原文|视频里|画面里|讲者)(?:并)?(?:没有|没|未|不曾)"
)
_ATTR_DIRECT = re.compile(
    r"(?:老师|讲者)(?:在)?[^。！？!?；;\n]{0,14}"
    r"(?:说(?!明|服|法)|强调|提醒|推荐|建议|演示|给出|要求|认为|总结|"
    r"提到|指出|回答|写道|原话)"
)
_SOURCE_MARK = re.compile(r"(原文|原话|视频里|画面里|画面中|PPT|课上)")
_CORRECTION_MARK = re.compile(r"(实际|应为|而是|正确|不对|说错|讲错|错误)")
_CORRECTION_START = re.compile(
    r"^(补充|纠正|更正|修正|作者注|更准确地说)\s*[：:，,]?"
)
_AUTHOR_START = re.compile(
    r"^(补充|作者注|学习建议|建议|总结|小结|口诀|我的理解)\s*[：:，,]?"
)
_AUTHOR_HEADING = re.compile(
    r"^(?:学习建议|小结|总结|记忆口诀|作者补充|延伸阅读)(?:[：:].*)?$"
)
_SPECIFIC = re.compile(
    r"(第\s*\d+\s*[行页个章节]"
    r"|\d+(?:\.\d+)*\s*(?:%|℃|°|W|V|A|GB|MB|KB|ms|s|分钟|小时|秒|元|块|个|次|倍)"
    r"|[A-Za-z_][A-Za-z0-9_+#.\-]{2,}\.(?:py|js|ts|java|cpp|go|rs|md|json|yaml|yml|txt)"
    r"|[A-Za-z_][A-Za-z0-9_]*\(\))"
)
_FILE_SPEC = re.compile(
    r"[A-Za-z_][A-Za-z0-9_+#.\-]{2,}\.(?:py|js|ts|java|cpp|go|rs|md|json|yaml|yml|txt)\b"
)
_NUMBER_SPEC = re.compile(
    r"(第\s*\d+\s*[行页个章节]"
    r"|\d+(?:\.\d+)*\s*(?:%|℃|°|W|V|A|GB|MB|KB|ms|s|分钟|小时|秒|元|块|个|次|倍))"
)
_API_SPEC = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\(\)")
_VIDEO_CONTEXT = re.compile(
    r"(视频|画面|老师|演示|运行|输出|结果|屏幕|界面|第\s*\d+\s*行|代码|设置|面板)"
)
_LIST_PREFIX = re.compile(r"^\s*(?:\d+[.、)]|[-*+])\s*")
_BOLD_LEAD = re.compile(r"^\s*\*\*(.+?)\*\*\s*[：:]?\s*")
_BLOCKQUOTE = re.compile(r"^(?:\s*>\s*)+")
_HOTKEY = re.compile(
    r"(?:\b(?:Ctrl|Alt|Shift|Cmd|Command|Meta)\s*\+[^\s，。；、）)]+"
    r"|\bF(?:[1-9]|1[0-2])\b)"
)


_STRONG_SPECIFIC = re.compile(
    r"(第\s*\d+\s*[行页个章节]|\.[A-Za-z][A-Za-z0-9]{1,5}\b|[A-Za-z_][A-Za-z0-9_]*\(\))"
)


def _claim_kind(base: str, *, hotkey: bool = False) -> str:
    """按命中的具体 token 分类，供 verify 决定是否进入模型核查。"""
    if hotkey or _API_SPEC.search(base):
        return "api"
    if _FILE_SPEC.search(base):
        return "file"
    if _NUMBER_SPEC.search(base):
        return "number"
    return "fact"


def _heading_title(line: str) -> str:
    title = re.sub(r"^#+\s*", "", line).strip()
    title = re.sub(r"^\d+[.、]\s*", "", title)
    title = re.sub(
        r"^[\U0001F300-\U0001FAFF\U00002600-\U000027BF\uFE0F\u200D]+\s*", "", title
    )
    return title.strip()


def _claims_from_note(note: str) -> list[Claim]:
    """抽取高风险事实声明。

    只从“句子本身像事实主张”的片段里抽，不扫关键词；作者标题/补充段落
    会被继承为 author_supplement，普通数字不会单独变成 video_specific。
    """
    out: list[Claim] = []
    seen: set[str] = set()
    in_fence = False
    author_section = False
    author_level = 0
    for raw in (note or "").splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            title = _heading_title(line)
            # ### 子标题不能把上面的「学习建议」作者区重置掉。
            if author_section and level > author_level:
                continue
            author_section = bool(_AUTHOR_HEADING.match(title))
            author_level = level
            continue
        if not line or line.startswith("!["):
            continue
        if line.startswith("[") and "](" in line:
            continue
        for clause in re.split(r"(?<=[。！？!?；;])\s*", line):
            quote = clause.strip()
            if not quote or quote.startswith("```"):
                continue
            base = _LIST_PREFIX.sub("", quote).strip()
            base = _BLOCKQUOTE.sub("", base).strip()
            base = _BOLD_LEAD.sub(r"\1：", base).strip()
            base = _LIST_PREFIX.sub("", base).strip()
            if not base or _ATTR_NEG.search(base):
                continue
            attr = bool(_ATTR.search(base))
            correction = bool(_CORRECTION_START.match(base))
            author = bool(_AUTHOR_START.match(base)) or author_section
            specific = bool(_SPECIFIC.search(base))
            hotkey = bool(_HOTKEY.search(base))
            if not (attr or correction or author or specific or hotkey):
                continue
            # 只有“老师/讲者直接说/提到”或“原文/画面/PPT/课上”这类
            # 明确来源，才做归属阻塞；老师先讲背景、老师用例子说明这类
            # 过渡性叙述算作者整理，不能因为原文没有逐字对应就报错。
            strong_attr = bool(
                attr
                and (
                    _ATTR_DIRECT.search(base)
                    or _SOURCE_MARK.search(base)
                    or specific
                    or hotkey
                )
            )
            if correction and _CORRECTION_MARK.search(base):
                # “老师原话是 X，实际应为 Y”是在纠正老师，不是单纯归属。
                relation, kind, scope = "author_correction", "fact", "general"
            elif strong_attr:
                relation, kind, scope = "source_attribution", "attribution", "video"
            elif correction:
                relation, kind, scope = "author_correction", "fact", "general"
            elif hotkey:
                # 快捷键是“工具行为”，按普通事实核查：原文明确矛盾才阻塞。
                relation, kind, scope = "general_fact", "api", "general"
            elif author:
                relation, kind, scope = "author_supplement", "fact", "general"
            elif specific and (_STRONG_SPECIFIC.search(base) or _VIDEO_CONTEXT.search(base)):
                relation, kind, scope = "video_specific", _claim_kind(base), "video"
            elif specific:
                relation, kind, scope = "general_fact", _claim_kind(base), "general"
            else:
                continue
            if quote in seen:
                continue
            seen.add(quote)
            out.append(
                Claim(
                    id=f"c{len(out) + 1}",
                    quote=quote,
                    kind=kind,
                    scope=scope,
                    modality="asserted",
                    relation=relation,
                )
            )
    return out


def extract_claims(client, note: str, *, course: str = "", episode: str = "") -> list[Claim]:
    """抽取高风险事实声明。

    默认不调用模型：只抽“归属句 / 具体数字 / 文件/API/行号 / 作者纠正”这些
    真正可能被原文证伪的句子。这样既能覆盖上一轮的事实风险，又避免为了
    长笔记再支付一次昂贵的全篇抽取调用。

    普通叙述性事实和作者补充交给审校/事实判断，不作为硬阻塞候选。
    `client/course/episode` 保留在签名里，便于将来接入更强的 claim 抽取策略。
    """
    note = (note or "").strip()
    if not note:
        return []
    return _claims_from_note(note)
