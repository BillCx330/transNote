"""规划 → 撰写 → 审校循环。

为什么不再"填模板"：
- 模板槽位决定笔记上限，塞不进去的内容（老师的延伸讲解、踩坑经历）直接丢失
- 按字数切块会切在知识点中间
- 去重和过滤靠字符串相似度，既漏又误伤

现在的分工：
- **模型**：判断课程类型、设计知识点结构、写正文、自评并修改
- **代码**：只做外壳、标题编号、空行规整、以及"审校稿是否被截断"这类确定性判断

审校不是一次性的：模型给 0-100 分并列出问题，低于阈值就带着修改稿再来一轮，
直到达标或轮数用完。这样"要不要继续改"由内容决定，不由固定流程决定。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..domain.models import Segment
from ..enrich.frames import _transcript_lines
from ..errors import AUTH_ERRORS, ErrorCode, TransNoteError
from ..factcheck import audit_note
from ..llm.agent import Tool, ToolsUnsupported, run_agent
from ..llm.client import _unwrap_outer_fence
from ..util.timefmt import ms_to_ts, ts_prefix_ms, ts_to_ms
from .long_writer import (
    _group_plan_sections,
    _plan_section_segments,
    _section_time_ranges,
    _split_by_chars,
)
from .prompts import (
    CORE_WRITING_RULES,
    EMOJI_OFF,
    EMOJI_OFF_CHECK,
    EMOJI_ON,
    EMOJI_ON_CHECK,
    MERGE_PROMPT,
    PART_PROMPT,
    PLAN_PROMPT,
    REVIEW_PROMPT,
    SECTION_PROMPT,
    SYSTEM,
    WRITE_PROMPT,
)
from .quality import analyze
from .reviewer import STRICT_REVIEW_TYPES, _usable_revision, refine, review_once
from .sampling import plan_budget
from .schema import NotePlan, NoteSummary, PlanSection
from .text import fmt_segments as _fmt
from .text import plan_lines as _plan_lines
from .text import strip_h1 as _strip_h1

__all__ = [
    "REVIEW_PROMPT",
    "STRICT_REVIEW_TYPES",
    "author_note",
    "plan_note",
    "refine",
    "review_once",
    "write_note",
]

WRITE_TOOLS_NOTE = """

补充信息工具（只在上面这段文字确实不够时用；够就直接写，不要为了用工具而用）：
- read_transcript(from_ms, to_ms)：回看整讲转写，毫秒时间戳；处理跨段引用、
  前面给过的定义时有用
- grab_frame(at_ms 或 ts, reason)：看某一时刻的画面（公式、代码、关系图、界面），
  时间可写毫秒，也可写 `12:34` / `1:02:03`。
  返回画面文字；如果图示/关系图/代码界面比文字更清楚，返回值里还会带一行
  Markdown 图片 `![画面 mm:ss](frames/...)`，把这一行原样放在相关正文里，不要只堆到文末
- grab_frames(items)：一次看多个时间点（并发处理），每项写 at_ms 或 ts 和 reason。
  已经知道要回看多处时优先用它，比连续调用 grab_frame 快
工具用完，最终回复只给 Markdown 正文，不要再解释过程。
"""


@dataclass
class WriteTools:
    """写作阶段可用的工具。

    短讲稿本来就把全文给了模型，再给 read_transcript 只会诱发多余调用，
    所以 `segments` 只在高分段撰写时传；`grab` 只在开了按需截图时传。
    """

    grab: Callable[..., Any] | None = None
    grab_many: Callable[..., Any] | None = None
    segments: list[Segment] | None = None
    inline_frames: bool = True
    max_steps: int = 6
    max_tool_calls: int = 5
    used: list[str] = field(default_factory=list)

    def _grab_handler(self, at_ms: int | None = None, ts: str = "", reason: str = "") -> str:
        """兼容两种写法：毫秒 at_ms 或 `142:35` 形式的时间串 ts。"""
        if at_ms is None and ts:
            try:
                at_ms = ts_to_ms(str(ts))
            except (TypeError, ValueError):
                return "ERROR: ts 格式应为 mm:ss / hh:mm:ss"
        if at_ms is None:
            return "ERROR: 需要 at_ms 或 ts"
        try:
            return self.grab(int(at_ms), str(reason), include_image=self.inline_frames)
        except TypeError:
            return self.grab(int(at_ms), str(reason))

    def _grab_many_handler(self, items) -> str:
        """批量取帧：返回按时间排序的多帧结果。"""
        if not isinstance(items, list) or not items:
            return "ERROR: items 必须是非空数组"
        cleaned: list[tuple[int, str]] = []
        for item in items[:8]:
            try:
                at = item.get("at_ms")
                if at is None and item.get("ts"):
                    at = ts_to_ms(str(item["ts"]))
                cleaned.append((int(at), str(item.get("reason") or "")))
            except (TypeError, ValueError, AttributeError):
                continue
        if not cleaned:
            return "ERROR: 没有合法的 at_ms"
        try:
            results = self.grab_many(cleaned, include_image=self.inline_frames)
        except TypeError:
            results = self.grab_many(cleaned)
        parts = []
        for (at_ms, _reason), result in zip(cleaned, results or [], strict=False):
            parts.append(f"[{at_ms}ms]\n{result}")
        return "\n\n".join(parts) if parts else "（没有取到画面）"

    def enabled(self) -> bool:
        return bool(self.grab or self.grab_many or self.segments)

    def build(self) -> list[Tool]:
        tools: list[Tool] = []
        if self.segments:
            tools.append(
                Tool(
                    name="read_transcript",
                    description="读取整讲转写的指定时间段（毫秒）。from_ms=0,to_ms=0 表示全部。",
                    parameters={
                        "type": "object",
                        "properties": {
                            "from_ms": {"type": "integer", "description": "起始毫秒，含"},
                            "to_ms": {"type": "integer", "description": "结束毫秒，不含；0 到结尾"},
                        },
                    },
                    handler=lambda from_ms=0, to_ms=0: _transcript_lines(
                        self.segments or [], int(from_ms), int(to_ms)
                    ),
                )
            )
        if self.grab:
            tools.append(
                Tool(
                    name="grab_frame",
                    description=(
                        "截取某一时刻的画面，返回画面文字；图示/关系图/代码界面/表格"
                        "会附带一行可放进正文的 Markdown 图片。at_ms 与 ts 二选一。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "at_ms": {"type": "integer", "description": "毫秒时间戳"},
                            "ts": {"type": "string", "description": "时间戳，如 12:34 或 1:02:03"},
                            "reason": {"type": "string", "description": "为什么需要看这一帧"},
                        },
                    },
                    handler=self._grab_handler,
                )
            )
        if self.grab_many:
            tools.append(
                Tool(
                    name="grab_frames",
                    description=(
                        "一次查看多个时间点的画面（并发处理），每项写 at_ms 或 ts、"
                        "以及 reason；图示/表格/界面会附带可放进正文的 Markdown 图片。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "items": {
                                "type": "array",
                                "minItems": 2,
                                "maxItems": 8,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "at_ms": {"type": "integer", "description": "毫秒时间戳"},
                                        "ts": {"type": "string", "description": "时间戳，如 12:34"},
                                        "reason": {"type": "string", "description": "为什么需要看这一帧"},
                                    },
                                },
                            }
                        },
                        "required": ["items"],
                    },
                    handler=self._grab_many_handler,
                )
            )
        return tools


# 单次能塞进模型的字符上限。中文约 1 字 1 token，留一半余量给提示词和输出。
PLAN_MAX_CHARS = 40_000
# 规划预算由 summarize/sampling.py 统一维护。


def _emoji_rules(enabled: bool) -> tuple[str, str]:
    return (EMOJI_ON, EMOJI_ON_CHECK) if enabled else (EMOJI_OFF, EMOJI_OFF_CHECK)


MATH_CHECK = (
    "\n数学格式额外检查：所有数学记号必须用 `$...$` 包裹（块级公式用 `$$...$$`）。"
    "看到裸写的 `A^T`、`a_ij`、`|A|`、`A^{-1}`、`\\sum`、`(a_ij)` 一律算结构问题，"
    "在 revised 里改成 `$A^{T}$`、`$a_{ij}$`、`$|A|$`、`$A^{-1}$`、`$\\sum$`。"
    "这是硬性格式要求，不要因为“公式很简单”就省略定界符。\n"
)


TYPE_LABEL = {
    "programming": "编程（写代码）",
    "math": "数学与算法推导",
    "language": "语言学习",
    "tool": "软件操作",
    "general": "通识讲解",
}

TYPE_GUIDE = {
    "programming": ("代码要能运行，代码块标注语言；常见报错可以写成易错点，按理解需要解释设计原因。"),
    "math": (
        "符号第一次出现时说明含义；定理先条件后结论；推导按理解需要展开。"
        "数学记号用 `$...$` 或 `$$...$$`，只要读者能正常渲染即可。"
    ),
    "language": "语言点按需要给例句和使用场景，区分书面语、口语和易混点。",
    "tool": "按步骤写清操作和预期结果；关键步骤可以配截图、命令或替代做法。",
    "general": "先给结论和框架，再给论据；需要例子、类比或背景时就用，老师原例优先。",
}

TEACHING_DEPTH_RULES = """关于「延伸」内容：
老师脱离课本自己补充的解释、经验、踩坑，是本讲的精华，要按他讲的细致程度展开，
不要压缩成一句结论。

**补全边界**（区分“本讲缺口”和“课程外背景”）：
- **本讲内部跳步/前提缺失**：可以补全，讲清来龙去脉，必要时写详细推导；不要用
  "众所周知""显然"带过。这是为了让读者学会，不是注水。
- **本讲之外的新背景/另一门课**：只在理解必需时补，标成「补充」，控制在一两段；
  不要展开成独立教程，也不要伪装成老师讲过的内容。
"""


def _units_by_sections(segs: list[Segment], sections: list, limit: int) -> list[list[Segment]]:
    """优先沿章节边界分段，避免把知识点劈开。

    只有在整段都塞不下时才退化到按字数切——和 M0 的"切点吸附到句末"是同一个思路。
    """
    if not sections:
        return _split_by_chars(segs, limit)
    by_id = {s.id: s for s in segs}
    units: list[list[Segment]] = []
    cur: list[Segment] = []
    size = 0
    for sec in sections:
        part = [by_id[i] for i in sec.seg_ids if i in by_id]
        if not part:
            continue
        plen = sum(len(x.text) for x in part)
        if plen > limit:
            # 单个章节本身超过上限：先把它按字数切开，否则会产出
            # 远超 write_part 预算的超长 unit（提示词被截断、正文写不完）。
            if cur:
                units.append(cur)
                cur, size = [], 0
            units.extend(_split_by_chars(part, limit))
            continue
        if cur and size + plen > limit:
            units.append(cur)
            cur, size = [], 0
        cur.extend(part)
        size += plen
    if cur:
        units.append(cur)
    # 章节信息不可用（或全被过滤）时退回按字数切
    covered = sum(len(u) for u in units)
    if not units or covered < len(segs) * 0.9:
        return _split_by_chars(segs, limit)
    return units


def _sample_for_plan(segs: list[Segment], max_chars: int) -> list[Segment]:
    """规划用的转写取样：全课按时间均分为多个窗口，每窗取一段。

    旧实现只取开头/中点/最后一句，长课后 1/3 在规划里几乎不可见。
    现在按时间轴分 8 个窗口，每个窗口取等量字符，保证结尾也进入规划。
    """
    if not segs:
        return []
    total = sum(len(s.text) for s in segs)
    if total <= max_chars:
        return segs

    slots = 8 if len(segs) >= 24 else 3
    per = max(1, max_chars // slots)
    # 按“字符位置”均匀取窗口，并强制最后一个窗口贴住全文末尾。
    # 这样既不会全挤在前半段，也不会只取到最后一句。
    starts = [int(total * i / slots) for i in range(slots)]
    starts[-1] = max(0, total - per)
    picked: list[Segment] = []
    for start_chars in starts:
        cursor = 0
        chunk = 0
        started = False
        for seg in segs:
            size = len(seg.text)
            if not started and cursor + size <= start_chars:
                cursor += size
                continue
            started = True
            if chunk and chunk + size > per:
                break
            picked.append(seg)
            chunk += size
            if chunk >= per:
                break
    # 旧时间轴分支删除：字符位置已覆盖全文，且比“每段取开头”更可靠。

    seen: set[str] = set()
    out: list[Segment] = []
    for seg in sorted(picked, key=lambda s: s.start_ms):
        if seg.id in seen:
            continue
        seen.add(seg.id)
        out.append(seg)
    return out


def _visual_slice(visual: str, start_ms: int, end_ms: int) -> str:
    """按 `[MM:SS]` 分块截取画面摘要；没有时间戳时退回全文。"""
    text = (visual or "").strip()
    if not text:
        return ""
    blocks: list[tuple[int, list[str]]] = []
    cur: list[str] = []
    cur_ms: int | None = None
    for line in text.splitlines():
        at_ms = ts_prefix_ms(line)
        if at_ms is not None:
            if cur and cur_ms is not None:
                blocks.append((cur_ms, cur))
            cur_ms = at_ms
            cur = [line]
        elif cur:
            cur.append(line)
    if cur and cur_ms is not None:
        blocks.append((cur_ms, cur))
    if not blocks:
        return text
    return "\n".join("\n".join(lines) for ms, lines in blocks if start_ms - 5_000 <= ms <= end_ms + 5_000)


def _visual_block(visual: str) -> str:
    """把截图里读到的文字交给写作者。

    转写常把产品名/符号听错（实跑里 Copilot 被听成 CELINE、GPT-4 Turbo 成了
    GB14top），画面是唯一能校准的地方，而且必须明确"以画面为准"。
    """
    text = (visual or "").strip()
    if not text:
        return ""
    return (
        "\n画面信息（从视频截图提取，用来纠正转写里听错的产品名/公式/代码；"
        "与转写冲突时以画面为准，但只在相关小节引用，不要整段照抄）：\n" + text[:24000] + "\n"
    )


def _glossary_block(glossary: str) -> str:
    """课程术语表：统一拼写，避免同一个概念写出几种译名。"""
    text = (glossary or "").strip()
    if not text:
        return ""
    return (
        "\n术语表（这些是课程里的规范拼写；同一个概念只用这里的写法，"
        "不要另造译名或缩写）：\n" + text[:800] + "\n"
    )


def _course_map_block(course_map: str) -> str:
    """前面各讲已经覆盖的知识点，只用于衔接，防止重复讲。"""
    text = (course_map or "").strip()
    if not text:
        return ""
    return "\n前面已经讲过的内容（用于衔接，不要重复讲）：\n" + text[:3000] + "\n"


def _headings(md: str) -> list[str]:
    out: list[str] = []
    in_fence = False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and line.startswith("## "):
            out.append(_heading_name(line))
    return out


# 只剥真正的编号：`3. 标题` / `3、标题` / `3 标题`。
# `## 3.14 与圆周率` 里的 3.14 是数学内容，不能当成“3.”编号。
_H2_PREFIX = re.compile(r"^##\s+\d{1,3}(?:[.、](?=\s|$|[\u4e00-\u9fff])|\s+)")


def _heading_name(line: str) -> str:
    text = line.strip()
    if text.startswith("##"):
        text = text[2:].strip()
    # 再补回 `## ` 交给编号正则：`## 3.14 与圆周率` 不能被当成“3.”编号。
    cleaned = _H2_PREFIX.sub("", "## " + text).strip()
    return cleaned[2:].strip() if cleaned.startswith("##") else cleaned


def _title_key(text: str) -> str:
    """标题比较用的归一化键：去掉编号、标点和空白，忽略大小写。"""
    raw = str(text or "").strip()
    if raw.startswith("##"):
        raw = raw[2:].strip()
    raw = _heading_name("## " + raw)
    return re.sub(r"[\s:：,，.。;；、·\-—_()（）【】\[\]]+", "", raw).lower()


_SHORT_TITLE_SUFFIXES = {
    "运算",
    "定义",
    "性质",
    "应用",
    "例题",
    "详解",
    "入门",
    "基础",
    "总结",
    "实战",
    "进阶",
    "介绍",
    "概念",
    "方法",
    "技巧",
    "原理",
    "模型",
    "实现",
    "使用",
    "推导",
    "证明",
    "练习",
}


def _title_is_covered(planned: str, produced: list[str]) -> bool:
    key = _title_key(planned)
    if not key:
        return True
    for title in produced:
        other = _title_key(title)
        if not other:
            continue
        if key == other:
            return True
        # “内存模型”与“内存模型详解”视为同一节；太短的标题只做精确匹配，
        # 避免“函数”被“函数极限”误判为已覆盖。
        if len(key) >= 4 and len(other) >= 4 and (key in other or other in key):
            return True
        # 2–3 字的核心概念（矩阵/指针/递归）允许带常见教学后缀的写法，
        # 但不把“函数极限”这类不同知识点算成“函数”。
        short, long = (key, other) if len(key) <= len(other) else (other, key)
        if 2 <= len(short) < 4 and long.startswith(short) and long[len(short) :] in _SHORT_TITLE_SUFFIXES:
            return True
    return False


def plan_note(
    client,
    course: str,
    episode: str,
    segs: list[Segment],
    *,
    profile_hint: str = "",
    glossary: str = "",
    course_map: str = "",
) -> NotePlan:
    profile_block = ""
    if profile_hint:
        profile_block = (
            f"课程级类型预设（自动识别或用户手选，仅作参考；"
            f"若与本讲实际内容不符，以实际内容为准）：{profile_hint}\n"
        )
    data = client.chat_json(
        SYSTEM,
        PLAN_PROMPT.format(
            course=course,
            episode=episode,
            lines=_fmt(segs),
            profile_block=profile_block,
            glossary_block=_glossary_block(glossary),
            course_map_block=_course_map_block(course_map),
        ),
        max_tokens=6000,
    )
    plan = NotePlan.from_dict(data)
    if not plan.sections:
        plan.sections = [PlanSection(title="主要内容", role="内容")]
    if not plan.note_title:
        plan.note_title = episode
    if plan.content_type not in TYPE_LABEL:
        plan.content_type = "general"
    return plan


def _write(client, prompt: str, tools: WriteTools | None, *, max_tokens: int = 16000) -> str:
    """有工具就走循环，工具不可用/没产出就退回单次调用。

    写作循环的预算不大（4 轮、3 次工具）：绝大多数段落一次工具都不用，
    真用到时通常也只是"回看上文"或"确认一眼画面"；代码/公式密集的段落允许
    多确认一两帧。
    """
    if tools is not None and tools.enabled():
        if not hasattr(client, "chat_tools"):  # 假客户端/旧实现：直接单发
            return client.chat_markdown(SYSTEM, prompt, max_tokens=max_tokens)
        try:
            res = run_agent(
                client,
                system=SYSTEM,
                user=prompt + WRITE_TOOLS_NOTE,
                tools=tools.build(),
                max_steps=tools.max_steps,
                max_tool_calls=tools.max_tool_calls,
                max_tokens=max_tokens,
            )
            tools.used.extend(s.tool for s in res.steps)
            text = _unwrap_outer_fence(res.text)
            if text.strip():
                return text
        except ToolsUnsupported:
            pass
    return client.chat_markdown(SYSTEM, prompt, max_tokens=max_tokens)


def write_note(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    segs: list[Segment],
    *,
    visual: str = "",
    glossary: str = "",
    tools: WriteTools | None = None,
    emoji_rule: str = EMOJI_ON,
) -> str:
    prompt = WRITE_PROMPT.format(
        course=course,
        episode=episode,
        type_label=TYPE_LABEL.get(plan.content_type, "通识讲解"),
        goal=plan.learner_goal or "掌握这一讲的知识点",
        depth_rules=TEACHING_DEPTH_RULES,
        plan_lines=_plan_lines(plan),
        type_guide=TYPE_GUIDE.get(plan.content_type, TYPE_GUIDE["general"]),
        glossary_block=_glossary_block(glossary),
        visual_block=_visual_block(visual),
        emoji_rule=emoji_rule,
        lines=_fmt(segs, with_ts=True),
    )
    return _strip_h1(_write(client, prompt, tools))


def write_part(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    segs: list[Segment],
    idx: int,
    total: int,
    *,
    already: list[str] | None = None,
    visual: str = "",
    glossary: str = "",
    tools: WriteTools | None = None,
    emoji_rule: str = EMOJI_ON,
) -> str:
    written_block = ""
    if already:
        written_block = (
            "已经写过的小节（不要再用同样的 ## 标题重复展开；需要衔接时在正文里一句话带过）：\n"
            + "\n".join(f"- {t}" for t in already)
            + "\n"
        )
    prompt = PART_PROMPT.format(
        idx=idx,
        total=total,
        course=course,
        episode=episode,
        plan_lines=_plan_lines(plan),
        type_guide=TYPE_GUIDE.get(plan.content_type, TYPE_GUIDE["general"]),
        written_block=written_block,
        glossary_block=_glossary_block(glossary),
        visual_block=_visual_block(visual),
        emoji_rule=emoji_rule,
        lines=_fmt(segs, with_ts=True),
    )
    return _strip_h1(_write(client, prompt, tools, max_tokens=12000))


def write_section_group(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    group: list[tuple[int, PlanSection, list[Segment]]],
    idx: int,
    total: int,
    *,
    already: list[str] | None = None,
    visual: str = "",
    glossary: str = "",
    tools: WriteTools | None = None,
    emoji_rule: str = EMOJI_ON,
    existing: str = "",
) -> str:
    written_block = ""
    current_titles = [sec.title for _pi, sec, _segs in group]
    if already:
        keep: list[str] = []
        continued: list[str] = []
        for title in already:
            if any(
                _title_is_covered(title, [cur]) or _title_is_covered(cur, [title]) for cur in current_titles
            ):
                continued.append(title)
            else:
                keep.append(title)
        if keep:
            written_block = (
                "\n已经写过的小节（不要重复；需要衔接时一句话带过）：\n"
                + "\n".join(f"- {t}" for t in keep)
                + "\n"
            )
        if continued:
            written_block += "\n本组是同一知识点的续写块：接着上一块写，不要重新定义已经讲过的内容。\n"
    existing_block = ""
    if existing.strip():
        existing_block = (
            "\n这一节已有草稿，但内容偏薄。请保留其中正确的内容，并依据本组原文"
            "把老师展开的解释、例子、推导补足；输出完整的 ## 小节，不要只给增量。\n"
            "现有草稿：\n" + existing.strip()[:6000] + "\n"
        )
    section_lines = "\n".join(
        (
            f"{i}. {sec.title}［{sec.role or '内容'}］"
            f"{('：' + sec.hint) if sec.hint else ''}"
            + (
                f"（约 {ms_to_ts(min(s.start_ms for s in part))}–{ms_to_ts(max(s.end_ms for s in part))}）"
                if part
                else ""
            )
        )
        for i, (_pi, sec, part) in enumerate(group, start=1)
    )
    segs: list[Segment] = []
    seen: set[str] = set()
    for _pi, _sec, part in group:
        for seg in part:
            if seg.id in seen:
                continue
            seen.add(seg.id)
            segs.append(seg)
    segs.sort(key=lambda s: s.start_ms)
    prompt = SECTION_PROMPT.format(
        idx=idx,
        total=total,
        course=course,
        episode=episode,
        type_label=TYPE_LABEL.get(plan.content_type, "通识讲解"),
        goal=plan.learner_goal or "学完这一讲的知识点",
        type_guide=TYPE_GUIDE.get(plan.content_type, TYPE_GUIDE["general"]),
        depth_rules=TEACHING_DEPTH_RULES,
        core_rules=CORE_WRITING_RULES,
        glossary_block=_glossary_block(glossary),
        written_block=written_block,
        visual_block=_visual_block(visual),
        section_lines=section_lines,
        existing_block=existing_block,
        emoji_rule=emoji_rule,
        lines=_fmt(segs, with_ts=True),
    )
    return _strip_h1(_write(client, prompt, tools, max_tokens=12000))


def _group_cache_signature(group: list[tuple[int, PlanSection, list[Segment]]]) -> str:
    items = [
        [
            idx,
            sec.title,
            sec.role or "",
            sec.hint or "",
            sec.from_line,
            sec.to_line,
            segs[0].id if segs else "",
            segs[-1].id if segs else "",
            len(segs),
            hashlib.sha1("".join(s.text for s in segs).encode("utf-8")).hexdigest(),
        ]
        for idx, sec, segs in group
    ]
    return hashlib.sha1(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()


def _plan_cache_signature(plan: NotePlan, salt: str, group_limit: int) -> str:
    items = [[s.title, s.from_line, s.to_line] for s in plan.sections]
    payload = json.dumps(
        [salt, group_limit, plan.content_type, plan.learner_goal, items],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _load_group_cache(path: Path | None, plan_sig: str) -> tuple[Path | None, dict]:
    empty = {"plan": plan_sig, "groups": {}}
    if path is None:
        return None, empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return path, empty
    if not isinstance(data, dict) or data.get("plan") != plan_sig:
        return path, empty
    if not isinstance(data.get("groups"), dict):
        data["groups"] = {}
    return path, data


def _save_group_cache(path: Path | None, cache: dict) -> None:
    if path is None:
        return
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _write_by_plan_groups(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    groups: list[list[tuple[int, PlanSection, list[Segment]]]],
    usable: list[Segment],
    *,
    visual: str,
    glossary: str,
    grab,
    grab_many,
    inline_frames: bool,
    write_tools: bool,
    emoji_rule: str,
    group_limit: int = 10000,
    partial_dir: Path | None = None,
    partial_salt: str = "",
    frame_snapshot=None,
    frame_restore=None,
    on_progress,
    log,
) -> tuple[str, int, set[str]]:
    parts: list[str] = []
    written: list[str] = []
    used: set[str] = set()
    failures = 0
    failed: list[tuple[int, PlanSection, list[Segment]]] = []
    cache_path = partial_dir / "summary.groups.json" if partial_dir is not None else None
    plan_sig = _plan_cache_signature(plan, partial_salt, group_limit)
    cache_path, group_cache = _load_group_cache(cache_path, plan_sig)

    def _write_one(
        group: list[tuple[int, PlanSection, list[Segment]]],
        num: int,
        total: int,
    ) -> bool:
        group_segs: list[Segment] = []
        seen: set[str] = set()
        for _pi, _sec, segs in group:
            for seg in segs:
                if seg.id not in seen:
                    seen.add(seg.id)
                    group_segs.append(seg)
        group_segs.sort(key=lambda s: s.start_ms)
        start_ms = group_segs[0].start_ms if group_segs else 0
        end_ms = max((s.end_ms for s in group_segs), default=0)
        tools = (
            WriteTools(
                grab=grab,
                grab_many=grab_many,
                segments=usable,
                inline_frames=inline_frames,
            )
            if write_tools
            else None
        )
        try:
            part = write_section_group(
                client,
                course,
                episode,
                plan,
                group,
                num,
                total,
                already=written[-8:],
                visual=_visual_slice(visual, start_ms, end_ms),
                glossary=glossary,
                tools=tools,
                emoji_rule=emoji_rule,
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            if log:
                log(f"  第 {num}/{total} 组撰写失败（{type(e).__name__}: {e}），稍后定向补写")
            return False
        if not part.strip():
            if log:
                log(f"  第 {num}/{total} 组没有产出，稍后定向补写")
            return False
        parts.append(part)
        written.extend(_headings(part))
        if tools is not None:
            used.update(tools.used)
        return True

    for i, group in enumerate(groups, start=1):
        if on_progress:
            frac = 0.15 + 0.55 * (i - 1) / len(groups)
            on_progress(frac, f"撰写第 {i}/{len(groups)} 组知识点")
        group_key = _group_cache_signature(group)
        cached = group_cache["groups"].get(str(i))
        if (
            isinstance(cached, dict)
            and cached.get("key") == group_key
            and isinstance(cached.get("part"), str)
            and cached["part"].strip()
        ):
            part = cached["part"]
            parts.append(part)
            written.extend(_headings(part))
            used.update(str(x) for x in (cached.get("used") or []))
            if frame_restore and cached.get("extra_frames"):
                frame_restore(cached["extra_frames"])
            if log:
                log(f"  第 {i}/{len(groups)} 组复用上次完成稿")
            continue
        source_chars = sum(len(seg.text) for _idx, _sec, segs in group for seg in segs)
        started = time.monotonic()
        before_used = set(used)
        before_frames: list[dict] = []
        if frame_snapshot:
            try:
                before_frames = list(frame_snapshot() or [])
            except Exception:
                before_frames = []
        if log:
            log(f"  第 {i}/{len(groups)} 组开始：源文 {source_chars} 字")
        ok = _write_one(group, i, len(groups))
        if ok and parts:
            extra_frames = []
            if frame_snapshot:
                try:
                    before_images = {str(f.get("image") or "") for f in before_frames}
                    extra_frames = [
                        dict(f)
                        for f in (frame_snapshot() or [])
                        if str(f.get("image") or "") not in before_images
                    ]
                except Exception:
                    extra_frames = []
            group_cache["groups"][str(i)] = {
                "key": group_key,
                "part": parts[-1],
                "used": sorted(used - before_used),
                "extra_frames": extra_frames,
            }
            _save_group_cache(cache_path, group_cache)
            if log:
                log(
                    f"  第 {i}/{len(groups)} 组完成：源文 {source_chars} 字，"
                    f"{time.monotonic() - started:.0f}s"
                )
        elif not ok:
            failed.extend(group)

    # 组间兜底：失败组 + 规划里没有被任何标题覆盖的小节，最多定向补写一轮。
    # 标题漂移（如模型写成“内存模型详解”）按包含关系视为已覆盖，避免重复写。
    if parts:
        planned: dict[tuple[int, str], tuple[int, PlanSection, list[Segment]]] = {}
        for group in groups:
            for idx, sec, segs in group:
                key = (idx, _title_key(sec.title))
                if key in planned:
                    planned[key][2].extend(segs)
                else:
                    planned[key] = (idx, sec, list(segs))
        failed_map: dict[tuple[int, str], tuple[int, PlanSection, list[Segment]]] = {}
        for idx, sec, segs in failed:
            key = (idx, _title_key(sec.title))
            if key in failed_map:
                failed_map[key][2].extend(segs)
            else:
                failed_map[key] = (idx, sec, list(segs))
        missing: list[tuple[int, PlanSection, list[Segment]]] = list(failed_map.values())
        seen_titles = set(failed_map)
        for key, item in planned.items():
            if key in seen_titles or _title_is_covered(item[1].title, written):
                continue
            seen_titles.add(key)
            missing.append(item)
        if missing:
            retry_groups: list[list[tuple[int, PlanSection, list[Segment]]]] = []
            cur: list[tuple[int, PlanSection, list[Segment]]] = []
            size = 0
            for item in missing:
                plen = sum(len(s.text) for s in item[2])
                if cur and size + plen > group_limit:
                    retry_groups.append(cur)
                    cur, size = [], 0
                cur.append(item)
                size += plen
            if cur:
                retry_groups.append(cur)
            total = len(groups) + len(retry_groups)
            if log:
                log(f"  定向补写 {len(missing)} 个遗漏知识点")
            for j, group in enumerate(retry_groups, start=len(groups) + 1):
                retry_key = "retry:" + _group_cache_signature(group)
                cached = group_cache["groups"].get(retry_key)
                if (
                    isinstance(cached, dict)
                    and isinstance(cached.get("part"), str)
                    and cached["part"].strip()
                ):
                    parts.append(cached["part"])
                    written.extend(_headings(cached["part"]))
                    used.update(str(x) for x in (cached.get("used") or []))
                    if frame_restore and cached.get("extra_frames"):
                        frame_restore(cached["extra_frames"])
                    continue
                before_frames = list(frame_snapshot() or []) if frame_snapshot else []
                before_used = set(used)
                ok = _write_one(group, j, total)
                if ok and parts:
                    extra_frames = []
                    if frame_snapshot:
                        before_images = {str(f.get("image") or "") for f in before_frames}
                        extra_frames = [
                            dict(f)
                            for f in (frame_snapshot() or [])
                            if str(f.get("image") or "") not in before_images
                        ]
                    group_cache["groups"][retry_key] = {
                        "key": retry_key,
                        "part": parts[-1],
                        "used": sorted(used - before_used),
                        "extra_frames": extra_frames,
                    }
                    _save_group_cache(cache_path, group_cache)

    # 补写阶段会把多个失败组合并/拆开，不能再按“成功一组减一次”计数。
    # 直接看失败组里的小节是否已被最终标题覆盖，断点文件才能准确清理。
    if failed:
        failures = len(
            {
                (idx, _title_key(sec.title))
                for idx, sec, _segs in failed
                if not _title_is_covered(sec.title, written)
            }
        )
    else:
        failures = 0

    if not parts:
        return "", failures, used
    return merge_by_headings(parts), failures, used


def _split_h2_blocks(md: str) -> tuple[list[str], list[tuple[str, str]]]:
    """把笔记拆成前导区和 `##` 块，保留原始标题行。"""
    prelude: list[str] = []
    blocks: list[tuple[str, str]] = []
    cur_key: str | None = None
    buf: list[str] = []
    in_fence = False
    for line in (md or "").splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence and line.startswith("## "):
            if cur_key is None:
                prelude = buf
            else:
                blocks.append((cur_key, "\n".join(buf).strip("\n")))
            cur_key = _title_key(line)
            buf = [line]
        else:
            buf.append(line)
    if cur_key is None:
        prelude = buf
    else:
        blocks.append((cur_key, "\n".join(buf).strip("\n")))
    return prelude, blocks


def _insert_h2_sections(draft: str, extra: str, plan: NotePlan) -> str:
    """把补写的小节按 `outline` 顺序插回去，而不是一律堆到文末。"""
    prelude, blocks = _split_h2_blocks(draft)
    _extra_prelude, extra_blocks = _split_h2_blocks(extra)
    if not extra_blocks:
        return draft
    order = {_title_key(sec.title): i for i, sec in enumerate(plan.sections)}

    def _order_of(title_key: str) -> int:
        if title_key in order:
            return order[title_key]
        for plan_key, i in order.items():
            if _title_is_covered(title_key, [plan_key]) or _title_is_covered(plan_key, [title_key]):
                return i
        return len(plan.sections)

    for key, block in extra_blocks:
        if any(_title_is_covered(key, [other_key]) for other_key, _body in blocks):
            continue
        target = _order_of(key)
        at = len(blocks)
        for i, (other_key, _body) in enumerate(blocks):
            if _order_of(other_key) > target:
                at = i
                break
        blocks.insert(at, (key, block))
    pieces = [*prelude, *(body for _key, body in blocks)]
    return "\n\n".join(p.strip("\n") for p in pieces if p.strip()).strip() + "\n"


def _repair_plan_coverage(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    plan_segments: list[Segment],
    usable: list[Segment],
    draft: str,
    *,
    visual: str,
    glossary: str,
    emoji_rule: str,
    log=None,
    limit: int = 2,
) -> str:
    """确定性覆盖兜底：只补规划里明确漏掉的 1–2 个小节。

    不做全篇审校：先用 `analyze` 判断规划知识点是否真的没写，再对缺失小节
    做一次定向写作，并按 outline 顺序插回。成本最多两次调用。
    """
    if not draft.strip() or not plan.sections:
        return draft
    report = analyze(
        draft,
        sections=[],
        segments=usable,
        plan=plan,
        plan_segments=plan_segments,
        plan_sections=len(plan.sections),
        require_emoji=False,
        content_type=plan.content_type,
        visual=visual,
    )
    missing = [t for t in report.missing_plan_sections if t][:limit]
    if not missing:
        return draft
    by_title = {_title_key(sec.title): (i, sec) for i, sec in enumerate(plan.sections)}
    ranges = _section_time_ranges(plan, plan_segments)
    repaired: list[str] = []
    for title in missing:
        item = by_title.get(_title_key(title))
        if item is None:
            continue
        idx, sec = item
        time_range = ranges[idx] if idx < len(ranges) else None
        segs = _plan_section_segments(sec, plan_segments, usable, time_range)
        segs.sort(key=lambda s: s.start_ms)
        if not segs:
            continue
        start_ms = segs[0].start_ms
        end_ms = max(s.end_ms for s in segs)
        try:
            part = write_section_group(
                client,
                course,
                episode,
                plan,
                [(idx, sec, segs)],
                1,
                1,
                already=_headings(draft)[-8:],
                visual=_visual_slice(visual, start_ms, end_ms),
                glossary=glossary,
                tools=None,
                emoji_rule=emoji_rule,
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            if log:
                log(f"  覆盖补写失败（{type(e).__name__}: {e}），跳过")
            continue
        if part.strip() and _headings(part):
            draft = _insert_h2_sections(draft, part, plan)
            repaired.append(sec.title)
    if repaired and log:
        log("  覆盖补写：" + "、".join(repaired))
    return draft


def _block_body(draft: str, title: str) -> str:
    _prelude, blocks = _split_h2_blocks(draft)
    for key, body in blocks:
        if key == _title_key(title) or _title_is_covered(title, [key]):
            return body
    return ""


def _replace_h2_section(draft: str, extra: str, title: str) -> str:
    """用补写稿替换同名小节；标题漂移时用包含匹配，找不到就保持原稿。"""
    prelude, blocks = _split_h2_blocks(draft)
    _extra_prelude, extra_blocks = _split_h2_blocks(extra)
    if not extra_blocks:
        return draft
    key = _title_key(title)
    target_idx = next(
        (
            i
            for i, (other_key, _body) in enumerate(blocks)
            if other_key == key or _title_is_covered(title, [other_key])
        ),
        None,
    )
    # 目标小节不存在时保持原稿，绝不能把补写稿硬插进来或写空。
    if target_idx is None:
        return draft
    target_key = blocks[target_idx][0]
    other_existing = {other_key for i, (other_key, _body) in enumerate(blocks) if i != target_idx}
    keep: list[str] = []
    for extra_key, body in extra_blocks:
        # 模型常沿用草稿里的漂移标题（“内存模型详解”），这份主块必须保留；
        # 只过滤和“其他”已有小节重名的顺手多写块。
        is_target = extra_key in {key, target_key} or _title_is_covered(title, [extra_key])
        if not is_target and any(_title_is_covered(extra_key, [other_key]) for other_key in other_existing):
            continue
        keep.append(body)
    if not keep:
        return draft
    blocks[target_idx] = (target_key, "\n\n".join(keep))
    pieces = [*prelude, *(body for _key, body in blocks)]
    return "\n\n".join(p.strip("\n") for p in pieces if p.strip()).strip() + "\n"


def _repair_thin_sections(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    plan_segments: list[Segment],
    usable: list[Segment],
    draft: str,
    *,
    visual: str,
    glossary: str,
    emoji_rule: str,
    log=None,
    limit: int = 2,
    min_source: int = 1500,
    thin_ratio: float = 0.30,
) -> str:
    """A3 深度兜底：原文很长、笔记却只压成一两段的小节，定向扩写。

    只处理“源转写 >= 1500 字且笔记/原文 < 30%”的小节，最多两节；扩写请求
    会带上现有草稿，要求保留正确内容、补足老师展开的细节，输出完整小节。
    """
    if not draft.strip() or not plan.sections:
        return draft
    ranges = _section_time_ranges(plan, plan_segments)
    image_ref = re.compile(r"!\[[^\]]*\]\([^)]+\)")
    candidates: list[tuple[float, int, PlanSection, list[Segment], str]] = []
    for idx, sec in enumerate(plan.sections):
        title = (sec.title or "").strip()
        if not title or any(x in title for x in ("小结", "总结", "记忆口诀")):
            continue
        time_range = ranges[idx] if idx < len(ranges) else None
        segs = _plan_section_segments(sec, plan_segments, usable, time_range)
        segs.sort(key=lambda s: s.start_ms)
        source_chars = sum(len(s.text) for s in segs)
        if source_chars < min_source:
            continue
        body = _block_body(draft, title)
        pure_body = image_ref.sub("", body)
        if not body or len(pure_body) >= 1600:
            continue
        ratio = len(pure_body) / max(1, source_chars)
        # 开场/导学/课程定位多为口语铺垫，允许更短；核心知识点要求更高。
        background = (sec.role or "") == "背景" or any(
            x in title for x in ("课程定位", "开场", "导学", "学习建议")
        )
        threshold = min(thin_ratio, 0.18) if background else thin_ratio
        if ratio >= threshold:
            continue
        candidates.append((ratio, idx, sec, segs, body))
    candidates.sort(key=lambda x: x[0])
    repaired: list[str] = []
    for _ratio, idx, sec, segs, body in candidates[:limit]:
        start_ms = segs[0].start_ms
        end_ms = max(s.end_ms for s in segs)
        prompt_segs = segs
        if sum(len(s.text) for s in segs) > 15000:
            prompt_segs = _sample_for_plan(segs, 15000)
        try:
            already = [h for h in _headings(draft) if not _title_is_covered(sec.title, [h])]
            part = write_section_group(
                client,
                course,
                episode,
                plan,
                [(idx, sec, prompt_segs)],
                1,
                1,
                already=already[-8:],
                visual=_visual_slice(visual, start_ms, end_ms),
                glossary=glossary,
                tools=None,
                emoji_rule=emoji_rule,
                existing=body,
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            if log:
                log(f"  深度补写失败（{type(e).__name__}: {e}），跳过")
            continue
        if not part.strip() or "## " not in part:
            continue
        # 不退化护栏：先比较纯正文增幅（不计图片行），再补回丢失的截图引用。
        pure_part = image_ref.sub("", part)
        pure_body = image_ref.sub("", body)
        if len(pure_part) < len(pure_body) * 1.15:
            if log:
                log(f"  深度补写正文没有变长（{len(pure_body)}→{len(pure_part)} 字），保留原稿")
            continue
        if any(token in body and token not in part for token in ("```", "$$")):
            if log:
                log("  深度补写丢了原稿的代码块/块级公式，保留原稿")
            continue
        missing_images = [ref for ref in image_ref.findall(body) if ref not in part]
        if missing_images:
            part = part.rstrip() + "\n\n" + "\n".join(missing_images)
        updated = _replace_h2_section(draft, part, sec.title)
        if updated != draft:
            draft = updated
            repaired.append(sec.title)
    if repaired and log:
        log("  深度扩写：" + "、".join(repaired))
    return draft


def _markdown_blocks(text: str) -> list[str]:
    """按空行切块，但不切进代码围栏；保留块内空行和重复行。"""
    blocks: list[str] = []
    cur: list[str] = []
    in_fence = False
    in_math = False
    for line in (text or "").splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.strip() == "$$":
            in_math = not in_math
        if not in_fence and not in_math and not line.strip():
            if cur:
                blocks.append("\n".join(cur).strip("\n"))
                cur = []
            continue
        cur.append(line)
    if cur:
        blocks.append("\n".join(cur).strip("\n"))
    return [b for b in blocks if b.strip()]


def _merge_blocks(bodies: list[str]) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for body in bodies:
        for block in _markdown_blocks(body):
            if block in seen:
                continue
            seen.add(block)
            out.append(block)
    return "\n\n".join(out)


def merge_by_headings(parts: list[str]) -> str:
    """把多段笔记按 `##` 小节归一化合并：同名小节取并集、按段落去重。

    不能对原始行做 `dict.fromkeys`：代码块里的重复行、第二个闭合围栏、
    表格分隔线都会被误删。这里只按“空行分隔的块”去重，并保证不切进 fence。
    """
    order: list[str] = []
    bodies: dict[str, list[str]] = {}
    prelude: list[str] = []
    for part in parts:
        cur: str | None = None
        collected: list[str] = []
        in_fence = False
        for ln in part.splitlines():
            if ln.lstrip().startswith("```"):
                in_fence = not in_fence
                collected.append(ln)
                continue
            if not in_fence and ln.startswith("## "):
                if cur is None:
                    prelude.extend(collected)
                else:
                    bodies[cur].append("\n".join(collected))
                cur = _heading_name(ln)
                collected = []
                if cur not in bodies:
                    bodies[cur] = []
                    order.append(cur)
            else:
                collected.append(ln)
        if cur is None:
            prelude.extend(collected)
        else:
            bodies[cur].append("\n".join(collected))

    pieces: list[str] = []
    pre = _merge_blocks(["\n".join(prelude)]) if prelude else ""
    if pre:
        pieces.append(pre)
    for title in order:
        body = _merge_blocks(bodies[title])
        pieces.append(f"## {title}" + (f"\n\n{body}" if body else ""))
    return "\n\n".join(pieces).strip() + "\n"


def merge_parts(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    parts: list[str],
    *,
    glossary: str = "",
) -> str:
    joined = "\n\n".join(f"<片段{i}>\n{p}\n</片段{i}>" for i, p in enumerate(parts, start=1))
    # 合并稿要和"各段拼接"同量级，输出预算跟着输入长度走；上限封顶避免浪费。
    max_tokens = min(32000, max(16000, len(joined) * 2))
    md = client.chat_markdown(
        SYSTEM,
        MERGE_PROMPT.format(
            course=course,
            episode=episode,
            type_label=TYPE_LABEL.get(plan.content_type, "通识讲解"),
            glossary_block=_glossary_block(glossary),
            plan_lines=_plan_lines(plan),
            parts=joined,
        ),
        max_tokens=max_tokens,
    )
    return _strip_h1(md)


def _write_legacy_long(
    client,
    course: str,
    episode: str,
    plan: NotePlan,
    usable: list[Segment],
    sections: list,
    max_chars: int,
    visual: str,
    glossary: str,
    grab,
    grab_many,
    inline_frames: bool,
    write_tools: bool,
    emoji_rule: str,
    on_progress,
    log,
) -> tuple[str, int, bool, set[str]]:
    """旧的长课路径：按章节/字数切段 → 模型合并。仅作为分组撰写失败兜底。"""
    part_failures = 0
    merge_fallback = False
    used: set[str] = set()
    units = _units_by_sections(usable, sections or [], max(2000, max_chars // 2))
    if log:
        log(f"  转写较长（{sum(len(s.text) for s in usable)} 字），分 {len(units)} 段撰写")
    if on_progress:
        on_progress(0.1, "规划结构")
    parts = []
    written: list[str] = []
    tools = (
        WriteTools(grab=grab, grab_many=grab_many, segments=usable, inline_frames=inline_frames)
        if write_tools
        else None
    )
    for i, unit in enumerate(units, start=1):
        if on_progress:
            frac = 0.15 + 0.55 * (i - 1) / len(units)
            on_progress(frac, f"撰写第 {i}/{len(units)} 段")
        try:
            part = write_part(
                client,
                course,
                episode,
                plan,
                unit,
                i,
                len(units),
                already=written[-8:],
                visual=visual,
                glossary=glossary,
                tools=tools,
                emoji_rule=emoji_rule,
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            part_failures += 1
            if log:
                log(f"  第 {i}/{len(units)} 段撰写失败（{type(e).__name__}: {e}），跳过该段")
            continue
        if not part.strip():
            part_failures += 1
            if log:
                log(f"  第 {i}/{len(units)} 段没有产出正文，跳过该段")
            continue
        parts.append(part)
        written.extend(_headings(part))
        if tools is not None:
            used.update(tools.used)
    if not parts:
        raise RuntimeError("所有分段撰写均失败")
    if on_progress:
        on_progress(0.72, "合并各段")
    joined = merge_by_headings(parts)
    try:
        merged = merge_parts(
            client,
            course,
            episode,
            plan,
            parts,
            glossary=glossary,
        )
    except Exception as e:
        if isinstance(e, TransNoteError) and (e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID):
            raise
        merge_fallback = True
        if log:
            log(f"  合并调用失败（{type(e).__name__}: {e}），改用各段标题合并")
        merged = ""
    if not merged or not _usable_revision(joined, merged) or len(merged) < len(joined) * 0.8:
        if merged and log:
            log(f"  合并稿疑似丢内容（{len(merged)}/{len(joined)} 字），改用各段拼接")
        merge_fallback = True
        draft = joined
    else:
        draft = merged
    return draft, part_failures, merge_fallback, used


def author_note(
    client,
    course: str,
    episode: str,
    segments: list[Segment],
    *,
    max_review_rounds: int = 2,
    quality_threshold: int = 80,
    max_chars: int = PLAN_MAX_CHARS,
    sections: list | None = None,
    visual: str = "",
    grab=None,
    grab_many=None,
    write_tools: bool = True,
    emoji: bool = True,
    course_profile: str = "",
    glossary: str = "",
    course_map: str = "",
    inline_frames: bool = True,
    factcheck: bool = False,
    factcheck_max_claims: int = 60,
    visual_getter: Callable[[], str] | None = None,
    plan: NotePlan | None = None,
    partial_dir: Path | None = None,
    partial_salt: str = "",
    frame_snapshot=None,
    frame_restore=None,
    log=None,
    on_progress=None,
) -> NoteSummary:
    usable = [s for s in segments if "noise" not in s.flags] or segments
    total_chars = sum(len(s.text) for s in usable)
    # 规划看全局结构，取样预算给得比写作宽松；写作仍按 max_chars 分段。
    plan_budget_chars = plan_budget(max_chars)

    def _say(msg: str) -> None:
        if log:
            log(msg)

    emoji_rule, emoji_check = _emoji_rules(emoji)
    tools: WriteTools | None = None
    write_used: set[str] = set()
    part_failures = 0
    merge_fallback = False
    if total_chars <= max_chars:
        if on_progress:
            on_progress(0.15, "规划结构")
        plan_segments = usable
        reused_plan = plan is not None
        plan_started = time.monotonic()
        if plan is None:
            plan = plan_note(
                client,
                course,
                episode,
                usable,
                profile_hint=course_profile,
                glossary=glossary,
                course_map=course_map,
            )
        plan_cost = "沿用 outline" if reused_plan else f"{time.monotonic() - plan_started:.0f}s"
        _say(
            f"  规划：{TYPE_LABEL.get(plan.content_type, plan.content_type)}，"
            f"{len(plan.sections)} 个知识点（{plan_cost}）"
        )

        if on_progress:
            on_progress(0.45, "撰写正文")
        # 短讲稿已经把全文给了模型，只可能缺"画面"这一路信息
        tools = (
            WriteTools(grab=grab, grab_many=grab_many, inline_frames=inline_frames)
            if ((grab or grab_many) and write_tools)
            else None
        )
        draft_started = time.monotonic()
        draft = write_note(
            client,
            course,
            episode,
            plan,
            usable,
            visual=visual,
            glossary=glossary,
            tools=tools,
            emoji_rule=emoji_rule,
        )
        _say(f"  初稿：{len(draft)} 字（{time.monotonic() - draft_started:.0f}s）")
        if tools is not None:
            write_used.update(tools.used)
            if tools.used:
                _say(f"  写作时用了工具：{'、'.join(tools.used)}")
    else:
        plan_segments = _sample_for_plan(usable, plan_budget_chars)
        if plan is None:
            plan = plan_note(
                client,
                course,
                episode,
                plan_segments,
                profile_hint=course_profile,
                glossary=glossary,
                course_map=course_map,
            )
        group_limit = min(10000, max(6000, max_chars // 2))
        plan_groups = _group_plan_sections(plan, plan_segments, usable, group_limit)
        draft = ""
        if plan_groups and len(plan.sections) >= 2:
            _say(f"  按知识点组撰写：{len(plan_groups)} 组（跳过全量合并）")
            draft, group_failures, group_used = _write_by_plan_groups(
                client,
                course,
                episode,
                plan,
                plan_groups,
                usable,
                visual=visual,
                glossary=glossary,
                grab=grab,
                grab_many=grab_many,
                inline_frames=inline_frames,
                write_tools=write_tools,
                emoji_rule=emoji_rule,
                group_limit=group_limit,
                partial_dir=partial_dir,
                partial_salt=partial_salt,
                frame_snapshot=frame_snapshot,
                frame_restore=frame_restore,
                on_progress=on_progress,
                log=log,
            )
            part_failures += group_failures
            write_used.update(group_used)
            if draft.strip():
                if on_progress:
                    on_progress(0.72, "拼接知识点组")
            else:
                _say("  知识点组撰写没有产出，回退旧的分段路径")
        if not draft.strip():
            # 旧路径：分段写作 + 模型合并。只在分组不可用/失败时使用。
            draft, legacy_failures, legacy_merge_fallback, legacy_used = _write_legacy_long(
                client,
                course,
                episode,
                plan,
                usable,
                sections or [],
                max_chars,
                visual,
                glossary,
                grab,
                grab_many,
                inline_frames,
                write_tools,
                emoji_rule,
                on_progress,
                _say,
            )
            part_failures += legacy_failures
            merge_fallback = legacy_merge_fallback
            write_used.update(legacy_used)

    # 覆盖兜底：事实核查/格式自愈之前，先补规划里真正漏掉的小节。
    # 只做确定性判断 + 最多两次定向写作，不做整篇重审。
    if draft.strip():
        draft = _repair_plan_coverage(
            client,
            course,
            episode,
            plan,
            plan_segments,
            usable,
            draft,
            visual=visual,
            glossary=glossary,
            emoji_rule=emoji_rule,
            log=_say,
        )
        draft = _repair_thin_sections(
            client,
            course,
            episode,
            plan,
            plan_segments,
            usable,
            draft,
            visual=visual,
            glossary=glossary,
            emoji_rule=emoji_rule,
            log=_say,
        )

    math_check = MATH_CHECK if plan.content_type == "math" else ""
    score, rounds = 0, 0
    review_issues: list[dict] = []
    final_review_issues: list[dict] = []
    fact_usage: dict | None = None

    if factcheck and draft.strip():
        if on_progress:
            on_progress(0.86, "事实核查")
        fact_started = time.monotonic()
        try:
            report, fixed = audit_note(
                client,
                draft,
                usable,
                visual=(visual_getter() if visual_getter else visual),
                course=course,
                episode=episode,
                max_claims=max(1, int(factcheck_max_claims)),
            )
            if fixed.strip():
                draft = fixed
            fact_usage = report.to_dict()
            elapsed = time.monotonic() - fact_started
            visible_advisory = len(report.audit_issues()) - len(report.blocking)
            if report.blocking:
                _say(
                    f"  事实核查：{len(report.blocking)} 条阻塞问题"
                    f"（{visible_advisory} 条提示）· {elapsed:.0f}s"
                )
            else:
                _say(f"  事实核查：通过（{visible_advisory} 条提示）· {elapsed:.0f}s")
        except Exception as e:
            # 认证/配置错误要继续上抛，让队列熔断；其他核查失败保留正文。
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            _say(f"  事实核查失败（{type(e).__name__}: {e}），保留当前稿")
            fact_usage = {
                "status": "error",
                "error": f"{type(e).__name__}: {e}",
                "blocking": [],
                "advisory": [],
                "blocking_count": 0,
                "advisory_count": 0,
                "audit_issues": [],
            }
    else:
        # 旧审校路径：仅在明确关闭 factcheck 时使用，保留给兼容测试/实验。
        quality = analyze(
            draft,
            sections=sections or [],
            segments=usable,
            plan=plan,
            plan_segments=plan_segments,
            plan_sections=len(plan.sections),
            require_emoji=emoji,
            content_type=plan.content_type,
            visual=visual,
        )
        if quality.missing_sections:
            _say(f"  初稿疑似漏写：{'、'.join(quality.missing_sections[:3])}")
        if quality.hard_warnings:
            _say(f"  初稿机械硬告警：{'；'.join(quality.hard_warnings[:3])}")
        if max_review_rounds > 0 and draft.strip():
            if on_progress:
                on_progress(0.86, "审校")
            draft, score, rounds = refine(
                client,
                draft,
                usable,
                max_rounds=max_review_rounds,
                threshold=quality_threshold,
                hints=quality.warnings,
                log=log,
                issues_out=review_issues,
                final_issues_out=final_review_issues,
                sections=sections or [],
                plan=plan,
                plan_segments=plan_segments,
                plan_sections=len(plan.sections),
                require_emoji=emoji,
                content_type=plan.content_type,
                visual=visual,
                emoji_check=emoji_check,
                math_check=math_check,
            )

    # 事实核查/旧审校之后做确定性格式自愈：未闭合围栏、表格、公式定界符等
    # 不交给模型；render 前再跑一次也无害（sanitize 是幂等的）。
    if draft.strip():
        try:
            from ..render.sanitize import sanitize

            fmt = sanitize(draft)
            if fmt.text.strip():
                draft = fmt.text
            if fmt.fixes:
                _say("  排版修复：" + "；".join(fmt.fixes[:3]))
        except Exception as e:
            _say(f"  排版自愈失败（{type(e).__name__}: {e}），保留原稿")

    # 最终稿再算一次：这才是要落盘、要跨版本比较的那份
    quality = analyze(
        draft,
        sections=sections or [],
        segments=usable,
        plan=plan,
        plan_segments=plan_segments,
        plan_sections=len(plan.sections),
        require_emoji=emoji,
        content_type=plan.content_type,
        visual=visual,
    )
    _say(f"  质检：{quality.summary_line()}")

    if on_progress:
        on_progress(1.0, "完成")

    usage = {
        **client.usage.to_dict(),
        "quality_score": score,
        "review_rounds": rounds,
        "part_failures": part_failures,
        "merge_fallback": merge_fallback,
        "quality": quality.to_dict(),
        "review": {"issues": review_issues[:40], "final_issues": final_review_issues[:20]},
        "write_tools": sorted(write_used),
    }
    if fact_usage is not None:
        usage["factcheck"] = fact_usage
    return NoteSummary(
        mode="llm" if draft.strip() else "none",
        model=client.model,
        note_title=plan.note_title or episode,
        content_type=plan.content_type,
        learner_goal=plan.learner_goal,
        markdown=draft.strip(),
        plan=plan,
        usage=usage,
    )
