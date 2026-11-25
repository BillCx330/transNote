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

import re
import time

from dataclasses import dataclass, field
from typing import Any, Callable

from ..domain.models import Segment
from ..enrich.frames import _transcript_lines
from ..errors import AUTH_ERRORS, ErrorCode, TransNoteError
from ..factcheck import audit_note
from ..llm.agent import Tool, ToolsUnsupported, run_agent
from ..llm.client import _unwrap_outer_fence
from .long_writer import (
    _group_plan_sections,
    _plan_section_segments,
    _section_time_ranges,
    _split_by_chars,
)
from .prompts import (
    MERGE_PROMPT,
    PART_PROMPT,
    PLAN_PROMPT,
    REVIEW_PROMPT,
    SECTION_PROMPT,
    WRITE_PROMPT,
)
from .quality import analyze
from .sampling import plan_budget
from .schema import NotePlan, NoteSummary, PlanSection

WRITE_TOOLS_NOTE = """

补充信息工具（只在上面这段文字确实不够时用；够就直接写，不要为了用工具而用）：
- read_transcript(from_ms, to_ms)：回看整讲转写，毫秒时间戳；处理跨段引用、
  前面给过的定义时有用
- grab_frame(at_ms, reason)：看某一时刻的画面（公式、代码、关系图、界面）。
  返回画面文字；如果图示/关系图/代码界面比文字更清楚，返回值里还会带一行
  Markdown 图片 `![画面 mm:ss](frames/...)`，把这一行原样放在相关正文里，不要只堆到文末
- grab_frames(items)：一次看多个时间点（并发处理），每项写 at_ms 和 reason。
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

    def _grab_handler(self, at_ms: int, reason: str = "") -> str:
        """兼容旧的 grab 回调：优先请求内联图片，旧签名则退回纯文字。"""
        try:
            return self.grab(
                int(at_ms), str(reason), include_image=self.inline_frames
            )
        except TypeError:
            return self.grab(int(at_ms), str(reason))

    def _grab_many_handler(self, items) -> str:
        """批量取帧：返回按时间排序的多帧结果。"""
        if not isinstance(items, list) or not items:
            return "ERROR: items 必须是非空数组"
        cleaned: list[tuple[int, str]] = []
        for item in items[:8]:
            try:
                cleaned.append((int(item.get("at_ms")), str(item.get("reason") or "")))
            except (TypeError, ValueError, AttributeError):
                continue
        if not cleaned:
            return "ERROR: 没有合法的 at_ms"
        try:
            results = self.grab_many(cleaned, include_image=self.inline_frames)
        except TypeError:
            results = self.grab_many(cleaned)
        parts = []
        for (at_ms, _reason), result in zip(cleaned, results or []):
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
                        "会附带一行可放进正文的 Markdown 图片。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "at_ms": {"type": "integer", "description": "毫秒时间戳"},
                            "reason": {"type": "string", "description": "为什么需要看这一帧"},
                        },
                        "required": ["at_ms"],
                    },
                    handler=self._grab_handler,
                )
            )
        if self.grab_many:
            tools.append(
                Tool(
                    name="grab_frames",
                    description=(
                        "一次查看多个时间点的画面（并发处理），每项写 at_ms 和 reason；"
                        "图示/表格/界面会附带可放进正文的 Markdown 图片。"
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
                                        "reason": {"type": "string", "description": "为什么需要看这一帧"},
                                    },
                                    "required": ["at_ms"],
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

EMOJI_ON = (
    "- 标题可以带一个与内容相关的 emoji，也可以不带；不强制每个标题都有，"
    "正文句子里不要插 emoji。"
)
EMOJI_ON_CHECK = "不要检查 emoji 数量；缺 emoji 不是质量问题。"
EMOJI_OFF = "- 不要使用 emoji（标题和正文都不要）。"
EMOJI_OFF_CHECK = "不要因为缺少 emoji 扣分，也不要在修改稿里加 emoji。"


def _emoji_rules(enabled: bool) -> tuple[str, str]:
    return (EMOJI_ON, EMOJI_ON_CHECK) if enabled else (EMOJI_OFF, EMOJI_OFF_CHECK)


MATH_CHECK = (
    "\n数学格式额外检查：所有数学记号必须用 `$...$` 包裹（块级公式用 `$$...$$`）。"
    "看到裸写的 `A^T`、`a_ij`、`|A|`、`A^{-1}`、`\\sum`、`(a_ij)` 一律算结构问题，"
    "在 revised 里改成 `$A^{T}$`、`$a_{ij}$`、`$|A|$`、`$A^{-1}$`、`$\\sum$`。"
    "这是硬性格式要求，不要因为“公式很简单”就省略定界符。\n"
)


STRICT_REVIEW_TYPES = frozenset({"事实错误", "编造", "归属"})

SYSTEM = (
    "你是一位课程编辑，负责把课堂录像整理成可以独立阅读的笔记。\n"
    "判断标准只有一条：读者不看视频，能否靠这份笔记学会、并动手做出来。\n"
    "只输出要求的内容，不要解释你的过程。"
)

TYPE_LABEL = {
    "programming": "编程（写代码）",
    "math": "数学与算法推导",
    "language": "语言学习",
    "tool": "软件操作",
    "general": "通识讲解",
}

TYPE_GUIDE = {
    "programming": (
        "代码要能运行，代码块标注语言；常见报错可以写成易错点，"
        "按理解需要解释设计原因。"
    ),
    "math": (
        "符号第一次出现时说明含义；定理先条件后结论；推导按理解需要展开。"
        "数学记号用 `$...$` 或 `$$...$$`，只要读者能正常渲染即可。"
    ),
    "language": "语言点按需要给例句和使用场景，区分书面语、口语和易混点。",
    "tool": "按步骤写清操作和预期结果；关键步骤可以配截图、命令或替代做法。",
    "general": "先给结论和框架，再给论据；需要例子、类比或背景时就用，"
               "老师原例优先。",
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


def _fmt(segs: list[Segment]) -> str:
    return "\n".join(f"[{i}] {s.text}" for i, s in enumerate(segs, start=1))


def _plan_lines(plan: NotePlan) -> str:
    if not plan.sections:
        return "（无）"
    return "\n".join(
        f"{i}. {s.title}［{s.role or '内容'}］{('：' + s.hint) if s.hint else ''}"
        for i, s in enumerate(plan.sections, start=1)
    )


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


def _strip_h1(md: str) -> str:
    lines = list(md.strip().splitlines())
    while lines and (not lines[0].strip() or lines[0].startswith("# ")):
        lines.pop(0)
    return "\n".join(lines).strip()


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
        m = re.match(r"^\[(\d{1,2}):(\d{2})\]", line)
        if m:
            if cur and cur_ms is not None:
                blocks.append((cur_ms, cur))
            cur_ms = int(m.group(1)) * 60_000 + int(m.group(2)) * 1000
            cur = [line]
        elif cur:
            cur.append(line)
    if cur and cur_ms is not None:
        blocks.append((cur_ms, cur))
    if not blocks:
        return text
    return "\n".join(
        "\n".join(lines)
        for ms, lines in blocks
        if start_ms - 5_000 <= ms <= end_ms + 5_000
    )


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
        "与转写冲突时以画面为准，但只在相关小节引用，不要整段照抄）：\n"
        + text[:24000]
        + "\n"
    )


def _glossary_block(glossary: str) -> str:
    """课程术语表：统一拼写，避免同一个概念写出几种译名。"""
    text = (glossary or "").strip()
    if not text:
        return ""
    return (
        "\n术语表（这些是课程里的规范拼写；同一个概念只用这里的写法，"
        "不要另造译名或缩写）：\n"
        + text[:800]
        + "\n"
    )


def _course_map_block(course_map: str) -> str:
    """前面各讲已经覆盖的知识点，只用于衔接，防止重复讲。"""
    text = (course_map or "").strip()
    if not text:
        return ""
    return (
        "\n前面已经讲过的内容（用于衔接，不要重复讲）：\n"
        + text[:3000]
        + "\n"
    )


def _review_plan_block(plan_lines: str) -> str:
    text = str(plan_lines or "").strip()
    if not text:
        return ""
    return (
        "\n笔记规划（按此结构核对覆盖度；实际内容与规划不符时以原文为准，"
        "不要为了凑节硬拆）：\n"
        + text
        + "\n"
    )


def _review_visual_block(visual: str) -> str:
    """审校看到的画面信息：只用来校准专名/公式/代码，不作为"编造"证据。"""
    text = (visual or "").strip()
    if not text:
        return ""
    return (
        "\n画面信息（从视频截图提取，用于核对专名/公式/代码）：\n"
        + text[:3200]
        + "\n转写与画面冲突时以画面为准；写作者依据画面做出的纠正，不要判为编造。\n"
    )


def _mechanical_block(hints: list[str] | None) -> str:
    """机械告警可能来自覆盖度、重复度、结构、篇幅、证据检查等多项。"""
    items = [str(h).strip() for h in (hints or []) if str(h).strip()]
    if not items:
        return ""
    return (
        "\n机械检查告警（以下是代码做的确定性检查，可能是真问题，也可能是误报）：\n"
        + "\n".join(f"- {t}" for t in items)
        + "\n请逐条核对：真有问题就修（漏写补上、重复删掉、结构/公式/代码修好、"
        "与原文不符的句子改回原文说法）；但不要为了消掉告警而删改正文，"
        "误报可以保留，内容本身正确、完整最重要。\n"
    )


def _headings(md: str) -> list[str]:
    return [
        _heading_name(ln)
        for ln in md.splitlines()
        if ln.startswith("## ")
    ]


# 只剥真正的编号：`3. 标题` / `3、标题` / `3 标题`。
# `## 3.14 与圆周率` 里的 3.14 是数学内容，不能当成“3.”编号。
_H2_PREFIX = re.compile(
    r"^##\s+\d{1,3}(?:[.、](?=\s|$|[\u4e00-\u9fff])|\s+)"
)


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
    return False


def plan_note(
    client, course: str, episode: str, segs: list[Segment], *,
    profile_hint: str = "", glossary: str = "", course_map: str = "",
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
            course=course, episode=episode, lines=_fmt(segs),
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
        if not hasattr(client, "chat_tools"):   # 假客户端/旧实现：直接单发
            return client.chat_markdown(SYSTEM, prompt, max_tokens=max_tokens)
        try:
            res = run_agent(
                client, system=SYSTEM, user=prompt + WRITE_TOOLS_NOTE,
                tools=tools.build(), max_steps=tools.max_steps,
                max_tool_calls=tools.max_tool_calls, max_tokens=max_tokens,
            )
            tools.used.extend(s.tool for s in res.steps)
            text = _unwrap_outer_fence(res.text)
            if text.strip():
                return text
        except ToolsUnsupported:
            pass
    return client.chat_markdown(SYSTEM, prompt, max_tokens=max_tokens)


def write_note(
    client, course: str, episode: str, plan: NotePlan, segs: list[Segment], *,
    visual: str = "", glossary: str = "", tools: WriteTools | None = None,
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
        lines=_fmt(segs),
    )
    return _strip_h1(_write(client, prompt, tools))


def write_part(
    client, course: str, episode: str, plan: NotePlan, segs: list[Segment],
    idx: int, total: int, *, already: list[str] | None = None, visual: str = "",
    glossary: str = "", tools: WriteTools | None = None, emoji_rule: str = EMOJI_ON,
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
        lines=_fmt(segs),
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
    if already:
        written_block = (
            "\n已经写过的小节（不要重复；需要衔接时一句话带过）：\n"
            + "\n".join(f"- {t}" for t in already)
            + "\n"
        )
    existing_block = ""
    if existing.strip():
        existing_block = (
            "\n这一节已有草稿，但内容偏薄。请保留其中正确的内容，并依据本组原文"
            "把老师展开的解释、例子、推导补足；输出完整的 ## 小节，不要只给增量。\n"
            "现有草稿：\n"
            + existing.strip()[:6000]
            + "\n"
        )
    section_lines = "\n".join(
        f"{i}. {sec.title}［{sec.role or '内容'}］{('：' + sec.hint) if sec.hint else ''}"
        for i, (_pi, sec, _segs) in enumerate(group, start=1)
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
        glossary_block=_glossary_block(glossary),
        written_block=written_block,
        visual_block=_visual_block(visual),
        section_lines=section_lines,
        existing_block=existing_block,
        emoji_rule=emoji_rule,
        lines=_fmt(segs),
    )
    return _strip_h1(_write(client, prompt, tools, max_tokens=12000))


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
    group_limit: int = 15000,
    on_progress,
    log,
) -> tuple[str, int, set[str]]:
    parts: list[str] = []
    written: list[str] = []
    used: set[str] = set()
    failures = 0
    failed: list[tuple[int, PlanSection, list[Segment]]] = []

    def _write_one(
        group: list[tuple[int, PlanSection, list[Segment]]],
        num: int,
        total: int,
    ) -> bool:
        nonlocal failures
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
        tools = WriteTools(
            grab=grab,
            grab_many=grab_many,
            segments=usable,
            inline_frames=inline_frames,
        ) if write_tools else None
        try:
            part = write_section_group(
                client, course, episode, plan, group, num, total,
                already=written[-8:], visual=_visual_slice(visual, start_ms, end_ms),
                glossary=glossary, tools=tools, emoji_rule=emoji_rule,
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            failures += 1
            if log:
                log(f"  第 {num}/{total} 组撰写失败（{type(e).__name__}: {e}），稍后定向补写")
            return False
        if not part.strip():
            failures += 1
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
        if not _write_one(group, i, len(groups)):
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
                _write_one(group, j, total)

    if not parts:
        return "", failures, used
    return merge_by_headings(parts), failures, used


def _split_h2_blocks(md: str) -> tuple[list[str], list[tuple[str, str]]]:
    """把笔记拆成前导区和 `##` 块，保留原始标题行。"""
    prelude: list[str] = []
    blocks: list[tuple[str, str]] = []
    cur_key: str | None = None
    buf: list[str] = []
    for line in (md or "").splitlines():
        if line.startswith("## "):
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
    for key, block in extra_blocks:
        target = order.get(key, len(plan.sections))
        at = len(blocks)
        for i, (other_key, _body) in enumerate(blocks):
            if order.get(other_key, len(plan.sections)) > target:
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
        draft, sections=[], segments=usable,
        plan=plan, plan_segments=plan_segments,
        plan_sections=len(plan.sections), require_emoji=False,
        content_type=plan.content_type, visual=visual,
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
                client, course, episode, plan, [(idx, sec, segs)], 1, 1,
                already=_headings(draft)[-8:],
                visual=_visual_slice(visual, start_ms, end_ms),
                glossary=glossary, tools=None, emoji_rule=emoji_rule,
            )
        except Exception as e:
            if isinstance(e, TransNoteError) and (
                e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
            ):
                raise
            if log:
                log(f"  覆盖补写失败（{type(e).__name__}: {e}），跳过")
            continue
        if part.strip() and "## " in part:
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
    replacement = next((body for k, body in extra_blocks if k == key), None)
    if replacement is None:
        replacement = next(
            (body for k, body in extra_blocks if _title_is_covered(title, [k])),
            extra_blocks[0][1],
        )
    for i, (other_key, _body) in enumerate(blocks):
        if other_key == key or _title_is_covered(title, [other_key]):
            blocks[i] = (other_key, replacement)
            break
    else:
        return draft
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
        if not body:
            continue
        ratio = len(body) / max(1, source_chars)
        if ratio >= thin_ratio:
            continue
        candidates.append((ratio, idx, sec, segs, body))
    candidates.sort(key=lambda x: x[0])
    repaired: list[str] = []
    for _ratio, idx, sec, segs, body in candidates[:limit]:
        start_ms = segs[0].start_ms
        end_ms = max(s.end_ms for s in segs)
        try:
            part = write_section_group(
                client, course, episode, plan, [(idx, sec, segs)], 1, 1,
                visual=_visual_slice(visual, start_ms, end_ms),
                glossary=glossary, tools=None, emoji_rule=emoji_rule,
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
        if part.strip() and "## " in part:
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
        for ln in part.splitlines() + ["## __END__"]:
            if ln.startswith("## "):
                if cur is None:
                    prelude.extend(collected)
                else:
                    bodies[cur].append("\n".join(collected))
                if ln == "## __END__":
                    break
                cur = _heading_name(ln)
                collected = []
                if cur not in bodies:
                    bodies[cur] = []
                    order.append(cur)
            else:
                collected.append(ln)

    pieces: list[str] = []
    pre = _merge_blocks(["\n".join(prelude)]) if prelude else ""
    if pre:
        pieces.append(pre)
    for title in order:
        body = _merge_blocks(bodies[title])
        pieces.append(f"## {title}" + (f"\n\n{body}" if body else ""))
    return "\n\n".join(pieces).strip() + "\n"


def merge_parts(
    client, course: str, episode: str, plan: NotePlan, parts: list[str],
    *, glossary: str = "",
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


_SCORE_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _norm_score(value) -> int:
    """把模型给的分数归一成 0-100 的整数。

    模型可能回 `"85分"`、`"85/100"`、`null` 甚至根本不回 score；
    这里只抓第一个数字并 clamp，绝不因为格式问题让整轮审校抛异常。
    """
    try:
        if isinstance(value, bool):
            num = int(value)
        elif isinstance(value, (int, float)):
            num = int(value)
        else:
            m = _SCORE_NUM.search(str(value or ""))
            num = int(float(m.group())) if m else 0
    except (TypeError, ValueError, OverflowError):
        num = 0
    return max(0, min(100, num))


_ISSUE_TYPE_ALIASES = {
    "事实性错误": "事实错误",
    "错误归属": "归属",
    "归属错误": "归属",
    "准确度": "准确性",
}


def _norm_issues(value) -> list[dict[str, str]]:
    """issues 统一成 [{"type": str, "detail": str}]。

    note.md.j2 用 selectattr('type', ...) 统计事实/归属问题；条目缺 type 时
    StrictUndefined 会让整集渲染失败，所以必须在 review 出口补齐。
    """
    if not isinstance(value, (list, tuple)):
        return []
    out: list[dict[str, str]] = []
    for item in value:
        if isinstance(item, dict):
            kind = str(item.get("type") or "").strip()
            detail = str(item.get("detail") or "").strip()
        else:
            kind, detail = "", str(item or "").strip()
        if not kind and not detail:
            continue
        kind = _ISSUE_TYPE_ALIASES.get(kind, kind)
        out.append({"type": kind or "问题", "detail": detail})
    return out


def review_once(
    client, draft: str, segs: list[Segment], *,
    hints: list[str] | None = None, carry: list[dict] | None = None,
    plan_lines: str = "", visual: str = "",
    emoji_check: str = EMOJI_ON_CHECK,
    math_check: str = "", revise: bool = True,
) -> dict:
    """审校一轮：返回 {score, issues, verdict, revised}。

    `hints` 是机械质检的告警（漏写/重复/结构/篇幅/证据等）。把它塞进提示词，
    比另开一次"补写"调用便宜，也比等用户自己发现靠谱。

    `plan_lines` 让评审按规划核对覆盖度；`visual` 是截图文字，用来校准专名，
    写作者依据画面做的纠正不算编造。

    `carry` 是上一轮指出的问题。带上它，评审才知道"这些是复查项"，
    而不是每轮从零开始、把同样的问题再发现一遍。
    """
    mechanical = _mechanical_block(hints)
    carry_block = ""
    if carry:
        lines = []
        for it in carry[:6]:
            kind = str(it.get("type") or "问题")
            detail = str(it.get("detail") or "").strip()[:120]
            lines.append(f"- [{kind}] {detail}")
        if lines:
            carry_block = (
                "\n上一轮已经指出的问题（先逐条确认是否真的改掉了；没改就继续改，"
                "不要换个说法蒙过去；已经改掉的就不要再报）：\n" + "\n".join(lines) + "\n"
            )
    prompt = REVIEW_PROMPT.format(
        draft=draft, lines=_fmt(segs), mechanical=mechanical,
        carry=carry_block,
        plan_block=_review_plan_block(plan_lines),
        visual_block=_review_visual_block(visual),
        emoji_check=emoji_check, math_check=math_check,
    )
    if not revise:
        # 最后一轮只复核上一稿，不再生成一整篇会被丢弃的正文。
        prompt += (
            "\n\n本轮是最后一轮复核：忽略上面关于 revised 的要求，只评估当前稿并列出问题，"
            "不要改写正文。revised 必须为空字符串。\n"
        )
    # 要重写时，输出预算跟着草稿长度走；只复核时只需要一小段 JSON。
    data = client.chat_json(
        SYSTEM,
        prompt,
        max_tokens=6000 if not revise else min(32000, max(16000, len(draft) * 2)),
        # 复核只判断问题是否修掉，不需要完整审校那么深的推理。
        **({"reasoning_effort": "low"} if not revise else {}),
    )
    out = {
        "score": _norm_score(data.get("score")),
        "issues": _norm_issues(data.get("issues")),
        "verdict": str(data.get("verdict") or "").strip().lower(),
        "revised": _strip_h1(str(data.get("revised") or "")) if revise else "",
    }
    return out


def _usable_revision(draft: str, revised: str) -> bool:
    """防止模型"总结式修改"：长度骤降或没有二级标题就认为不可用。"""
    if len(revised) < len(draft) * 0.55:
        return False
    return any(ln.startswith("## ") for ln in revised.splitlines())


def refine(
    client,
    draft: str,
    segs: list[Segment],
    *,
    max_rounds: int = 2,
    threshold: int = 80,
    hints: list[str] | None = None,
    sections: list | None = None,
    plan=None,
    plan_segments: list[Segment] | None = None,
    plan_sections: int = 0,
    require_emoji: bool = False,
    content_type: str = "",
    visual: str = "",
    log=None,
    issues_out: list[dict] | None = None,
    final_issues_out: list[dict] | None = None,
    emoji_check: str = EMOJI_ON_CHECK,
    math_check: str = "",
) -> tuple[str, int, int]:
    """审校循环。返回 (最终稿, 最终得分, 实际轮数)。

    `issues_out`：把每轮的结构化问题收集起来（上限 20 条/轮）。以前只打印第一条，
    其余全丢——想统计"这类课最常犯什么错"就没有数据。

    收敛条件：没有事实错误/编造/错误归属、没有机械硬告警、没有遗漏/压缩/结构问题，
    并且（分数达标 **或** 审校 verdict=pass）；或轮数用完，或修改稿不可用。
    「准确性」只提示措辞过于确定，不作为重写整篇的阻塞项。
    最后一轮只复核、不生成新正文，避免写一篇随后被丢弃的稿；审校轮数就是硬上限。
    不再用“问题数是否下降”这类机械指标决定是否继续，也不因 2 分波动回滚。
    """
    def _say(msg: str) -> None:
        if log:
            log(msg)

    # score 始终表示"当前手上这份稿"的评分，不是"最后一次审校给的评分"。
    # 否则拒掉一轮修改后，报出来的分数会和实际内容对不上。
    score = 0
    best_draft, best_score = draft, -1
    # (是否有事实/归属问题, 硬告警数, 实质问题数, 是否非 pass, -分数)：
    # 先保留“没有硬问题”的稿，再看审校 verdict，最后才看分数。
    best_rank: tuple[int, int, int, int, int] = (2, 99, 99, 1, 0)
    best_issues: list[dict] = []
    best_round = 0
    current_issues: list[dict] = []
    current_round = 0
    carry: list[dict] = []
    rounds = 0
    limit = max(0, max_rounds)
    i = 0
    while i < limit:
        i += 1
        rounds = i

        # 每轮都重新算机械指标：上一轮改完是否真的消掉了告警，只有代码知道。
        pre_quality = None
        hard_warnings: list[str] = []
        mechanical_warnings: list[str] = []
        # 调用方传入的 hints 只喂第一轮，避免一次性的外部提示每轮重复出现。
        round_hints: list[str] = list(hints) if i == 1 and hints else []
        try:
            pre_quality = analyze(
                draft,
                sections=sections,
                segments=segs,
                plan=plan,
                plan_segments=plan_segments,
                plan_sections=plan_sections or (len(plan.sections) if plan else 0),
                require_emoji=require_emoji,
                content_type=content_type,
                visual=visual,
            )
        except Exception as e:
            # 机械指标只是辅助，算不出来不能拖垮审校。
            _say(f"  机械质检失败（{type(e).__name__}: {e}），本轮跳过")
        else:
            hard_warnings = list(getattr(pre_quality, "hard_warnings", None) or [])
            mechanical_warnings = list(getattr(pre_quality, "warnings", None) or [])
            round_hints.extend(mechanical_warnings)
        round_hints = list(dict.fromkeys(h for h in round_hints if h))

        # 最后一轮只复核，不生成新的完整稿：它的修改没有下一轮验证，
        # 按现有策略本来也不会被采用，生成整篇只是浪费几分钟。
        final_review = i >= limit
        started = time.monotonic()
        try:
            res = review_once(
                client, draft, segs,
                hints=round_hints or None,
                # 上一轮的问题从第二轮起带上，避免每轮从零开始
                carry=carry if i > 1 else None,
                plan_lines=_plan_lines(plan) if plan else "",
                visual=visual,
                emoji_check=emoji_check,
                math_check=math_check,
                revise=not final_review,
            )
        except Exception as e:
            label = "复核" if final_review else "审校"
            _say(f"  {label}第 {i} 轮失败（{type(e).__name__}: {e}），保留当前稿")
            break
        elapsed = time.monotonic() - started

        cur = res["score"]
        issues = res["issues"]
        current_issues = [dict(x) for x in issues if isinstance(x, dict)][:20]
        current_round = i
        if issues_out is not None:
            issues_out.extend(
                [{**x, "round": i} for x in issues if isinstance(x, dict)][:20]
            )
        kinds = {str(x.get("type") or "") for x in issues if isinstance(x, dict)}
        # 只有事实错误、编造、错误归属才算"必须修正"的准确性问题；
        # 把推测写得过于确定属于「准确性」，提示即可，不反复重写整篇。
        strict = bool(kinds & STRICT_REVIEW_TYPES)
        # 「重复/废话」是风格问题，机械重复度已单独兜底；遗漏/压缩/结构
        # 说明内容或骨架还不完整，即使自评过线也值得再用一轮。
        substantive = kinds & {"遗漏", "压缩", "结构"}
        first = next((x for x in issues if isinstance(x, dict)), {})
        detail = str(first.get("detail") or "").strip()
        if len(detail) > 500:
            detail = detail[:500] + "…"
        label = "复核" if final_review else "审校"
        _say(
            f"  {label}第 {i} 轮：{cur} 分，{len(issues)} 条问题"
            + (f"（{'/'.join(sorted(kinds))}）" if kinds else "")
            + (f"；首要：{detail}" if detail else "")
            + f" · 用时 {elapsed:.0f}s"
        )
        if mechanical_warnings:
            _say(f"  机械告警仍在：{'；'.join(mechanical_warnings[:3])}")

        # 这一轮评审描述的就是当前稿：先看有没有硬问题，再看 verdict，
        # 最后才用分数打破平局。
        passed = str(res.get("verdict") or "").lower() == "pass"
        rank = (
            0 if not strict else 1,
            len(hard_warnings),
            len(substantive),
            0 if passed else 1,
            -cur,
        )
        score = cur
        if rank < best_rank:
            best_rank, best_score, best_draft = rank, cur, draft
            best_issues, best_round = current_issues, i

        blocking = bool(strict or hard_warnings or substantive)
        if not blocking and (cur >= threshold or passed):
            if passed and cur < threshold:
                _say(
                    f"  审校 verdict=pass（{cur} 分低于阈值 {threshold}），"
                    "没有实质问题，收敛"
                )
            break
        if not blocking and not passed:
            _say("  没有硬问题但审校仍给 revise，继续改一轮")
        elif blocking and cur >= threshold:
            reasons = []
            if strict:
                reasons.append("事实/归属")
            if hard_warnings:
                reasons.append("机械：" + "；".join(hard_warnings[:2]))
            if substantive:
                reasons.append("审校：" + "/".join(sorted(substantive)))
            _say("  分数达标但仍有实质问题（" + "；".join(reasons) + "），继续修改")

        # 复核轮本来就不该有 revised；先于"截断"检查退出。
        if final_review:
            break
        if not res["revised"] or not _usable_revision(draft, res["revised"]):
            _say("  修改稿不可用（疑似截断），保留当前稿")
            break

        # 模型原样返回当前稿：再改也不会有新信息，直接停。
        if res["revised"].strip() == draft.strip():
            _say("  修改稿与当前稿相同，停止迭代")
            break

        # 当前稿有事实/归属问题、而手里已有干净的稿：不要用有问题的稿覆盖它。
        if strict and best_rank[0] == 0:
            _say("  当前稿存在事实/归属问题，回滚到干净的最高分稿")
            break

        if strict:
            _say("仍有事实/归属问题，继续定向修复")
        carry = issues
        draft = res["revised"]

    # 兜底：最高分不是最后一稿时，返回最高分那稿（分数与正文必须对得上）
    chosen_best = best_score >= 0 and (best_draft != draft or best_score != score)
    if final_issues_out is not None:
        chosen_issues = best_issues if chosen_best else current_issues
        chosen_round = best_round if chosen_best else current_round
        final_issues_out.clear()
        final_issues_out.extend({**x, "round": chosen_round} for x in chosen_issues)
    if chosen_best:
        return best_draft, best_score, rounds
    return draft, score, rounds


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
    tools = WriteTools(
        grab=grab, grab_many=grab_many, segments=usable, inline_frames=inline_frames
    ) if write_tools else None
    for i, unit in enumerate(units, start=1):
        if on_progress:
            frac = 0.15 + 0.55 * (i - 1) / len(units)
            on_progress(frac, f"撰写第 {i}/{len(units)} 段")
        try:
            part = write_part(
                client, course, episode, plan, unit, i, len(units),
                already=written[-8:], visual=visual, glossary=glossary,
                tools=tools, emoji_rule=emoji_rule,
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
            client, course, episode, plan, parts, glossary=glossary,
        )
    except Exception as e:
        if isinstance(e, TransNoteError) and (
            e.code in AUTH_ERRORS or e.code == ErrorCode.CONFIG_INVALID
        ):
            raise
        merge_fallback = True
        if log:
            log(f"  合并调用失败（{type(e).__name__}: {e}），改用各段标题合并")
        merged = ""
    if (
        not merged
        or not _usable_revision(joined, merged)
        or len(merged) < len(joined) * 0.8
    ):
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
                client, course, episode, usable, profile_hint=course_profile,
                glossary=glossary, course_map=course_map,
            )
        plan_cost = "沿用 outline" if reused_plan else f"{time.monotonic() - plan_started:.0f}s"
        _say(
            f"  规划：{TYPE_LABEL.get(plan.content_type, plan.content_type)}，"
            f"{len(plan.sections)} 个知识点（{plan_cost}）"
        )

        if on_progress:
            on_progress(0.45, "撰写正文")
        # 短讲稿已经把全文给了模型，只可能缺"画面"这一路信息
        tools = WriteTools(
            grab=grab, grab_many=grab_many, inline_frames=inline_frames
        ) if ((grab or grab_many) and write_tools) else None
        draft_started = time.monotonic()
        draft = write_note(
            client, course, episode, plan, usable,
            visual=visual, glossary=glossary, tools=tools, emoji_rule=emoji_rule,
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
                client, course, episode, plan_segments, profile_hint=course_profile,
                glossary=glossary, course_map=course_map,
            )
        group_limit = min(15000, max(6000, max_chars // 2))
        plan_groups = _group_plan_sections(plan, plan_segments, usable, group_limit)
        draft = ""
        if plan_groups and len(plan.sections) >= 2:
            _say(f"  按知识点组撰写：{len(plan_groups)} 组（跳过全量合并）")
            draft, group_failures, group_used = _write_by_plan_groups(
                client, course, episode, plan, plan_groups, usable,
                visual=visual, glossary=glossary,
                grab=grab, grab_many=grab_many,
                inline_frames=inline_frames, write_tools=write_tools,
                emoji_rule=emoji_rule, group_limit=group_limit,
                on_progress=on_progress, log=log,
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
                client, course, episode, plan, usable, sections or [],
                max_chars, visual, glossary, grab, grab_many,
                inline_frames, write_tools, emoji_rule, on_progress, _say,
            )
            part_failures += legacy_failures
            merge_fallback = legacy_merge_fallback
            write_used.update(legacy_used)

    # 覆盖兜底：事实核查/格式自愈之前，先补规划里真正漏掉的小节。
    # 只做确定性判断 + 最多两次定向写作，不做整篇重审。
    if draft.strip():
        draft = _repair_plan_coverage(
            client, course, episode, plan, plan_segments, usable, draft,
            visual=visual, glossary=glossary, emoji_rule=emoji_rule, log=_say,
        )
        draft = _repair_thin_sections(
            client, course, episode, plan, plan_segments, usable, draft,
            visual=visual, glossary=glossary, emoji_rule=emoji_rule, log=_say,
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
            draft, sections=sections or [], segments=usable,
            plan=plan, plan_segments=plan_segments,
            plan_sections=len(plan.sections), require_emoji=emoji,
            content_type=plan.content_type, visual=visual,
        )
        if quality.missing_sections:
            _say(f"  初稿疑似漏写：{'、'.join(quality.missing_sections[:3])}")
        if quality.hard_warnings:
            _say(f"  初稿机械硬告警：{'；'.join(quality.hard_warnings[:3])}")
        if max_review_rounds > 0 and draft.strip():
            if on_progress:
                on_progress(0.86, "审校")
            draft, score, rounds = refine(
                client, draft, usable,
                max_rounds=max_review_rounds, threshold=quality_threshold,
                hints=quality.warnings, log=log, issues_out=review_issues,
                final_issues_out=final_review_issues,
                sections=sections or [], plan=plan, plan_segments=plan_segments,
                plan_sections=len(plan.sections), require_emoji=emoji,
                content_type=plan.content_type, visual=visual,
                emoji_check=emoji_check, math_check=math_check,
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
        draft, sections=sections or [], segments=usable,
        plan=plan, plan_segments=plan_segments,
        plan_sections=len(plan.sections), require_emoji=emoji,
        content_type=plan.content_type, visual=visual,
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
