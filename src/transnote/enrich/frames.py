"""按需取帧：从转写里挑“值得看一眼画面”的时间点。

不做定时抽帧——那会把 200P 变成上万张图。只挑主讲人明确把注意力引向
画面（如图 / 公式 / 这段代码）的句子，且做时间去重与数量上限。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..domain.models import Section, Segment
from ..llm.agent import Tool, ToolNotice, ToolsUnsupported, run_agent
from ..util.timefmt import ts_to_ms

# 强线索：基本一定伴随画面
_STRONG = re.compile(
    r"如图|下图|上图|这张图|这个图|这幅图|看这里|注意看|看这张|"
    r"这个公式|这段代码|看代码|幻灯片|白板|PPT|板书"
)
# 弱线索：可能只是口头提到，需要与其他条件竞争
_WEAK = re.compile(r"公式|代码|表格|曲线|坐标|示意|演示|界面|流程图|架构图|目录结构")


@dataclass(frozen=True)
class FrameRequest:
    at_ms: int
    section_idx: int
    section_title: str
    cue: str
    reason: str = ""   # agent 模式：模型说明"这帧补了什么"，keyword 模式为空


def section_at(sections: list[Section], at_ms: int) -> Section | None:
    for sec in sections:
        if sec.start_ms <= at_ms < sec.end_ms:
            return sec
    return sections[-1] if sections else None


_section_of = section_at


def pick_frame_requests(
    segments: list[Segment],
    sections: list[Section],
    *,
    max_frames: int = 6,
    min_gap_ms: int = 8000,
) -> list[FrameRequest]:
    """按时间挑取帧点，返回按时间排序的请求。"""
    if max_frames <= 0 or not segments:
        return []
    gap = max(2000, int(min_gap_ms))

    candidates: list[FrameRequest] = []
    seen_bucket: set[int] = set()
    for seg in segments:
        if "noise" in seg.flags:
            continue
        text = seg.text or ""
        m = _STRONG.search(text) or _WEAK.search(text)
        if not m:
            continue
        at = seg.start_ms + min(1500, max(300, (seg.end_ms - seg.start_ms) // 2))
        bucket = at // gap
        if bucket in seen_bucket:
            continue
        sec = _section_of(sections, at)
        candidates.append(
            FrameRequest(
                at_ms=at,
                section_idx=sec.idx if sec else 0,
                section_title=sec.title if sec else "",
                cue=m.group(0),
            )
        )
        seen_bucket.add(bucket)

    if len(candidates) <= max_frames:
        return candidates

    # 上限为 1 时只有"取第一个"这一种含义：直接返回，别走下面的均分公式
    # （那个公式要除以 max_frames-1，为 1 时会除零）
    if max_frames <= 1:
        return [candidates[0]]

    # 均匀抽样，避免前面的“如图”把 6 个名额全占了
    n = len(candidates)
    picked = [candidates[round(i * (n - 1) / (max_frames - 1))] for i in range(max_frames)]
    return sorted({c.at_ms: c for c in picked}.values(), key=lambda x: x.at_ms)


# ---------------------------------------------------------------- agent 模式
# 固定词表的问题很实在：讲者说"大家注意这个地方"就漏，"代码解释器"里的"代码"
# 又会误触发。改成让模型自己读转写、自己决定看哪一帧，看完画面文字再收尾。

FRAME_AGENT_SYSTEM = """你是课程视频的编辑助手，负责判断"哪些地方必须看画面才能理解"。

你手里只有转写文字（用 read_transcript 读）和章节大纲，没有视频。
- 文字里说不清、需要确认画面到底是什么的（公式推导、代码、表格、图表、界面、
  演示步骤、讲者指着某个东西讲），调用 grab_frame。
- 只靠文字就能理解的（观点、故事、结论、闲聊），不要取帧。

每取一帧都要花钱和时间，上限 {max_frames} 帧。判断标准是"这帧能补上文字里缺的信息"，
不是"这帧可能有内容"。范围没读全就先读，别猜时间点。
读完转写后，先列出所有需要确认的时间点，能用 grab_frames 一次取完就用它（会并发处理）；
批量结果仍不够时，再用 grab_frame 单独补。不要一帧一帧连续等。
长课（超过 45 分钟）要按章节分配帧预算：每个章节至少检查一次，不要在前 1/3 用完；
优先覆盖公式、例题、表格、代码演示密集的章节，结尾和各例题也要覆盖。

转写里带？的句子置信度低，文字很可能听错了，优先确认这些地方的画面。
结束（不再取帧）时，只输出一个 JSON，不要写别的：
{{"frames": [{{"at_ms": 12345, "reason": "画面里是什么、补上了哪条文字里没有的信息"}}],
 "skipped": "一句话说明为什么没取或为什么只取这些"}}
"""


class FrameSkipped(ToolNotice):
    """这一帧不用取（时间带重复 / 画面内容重复）。"""


def _ts(ms: int) -> str:
    total = max(0, int(ms)) // 1000
    return f"{total // 60:02d}:{total % 60:02d}"


def _section_outline(sections: list[Section]) -> str:
    if not sections:
        return "（没有章节信息）"
    return "\n".join(
        f"- 第{sec.idx}节 {_ts(sec.start_ms)}–{_ts(sec.end_ms)} {sec.title}"
        for sec in sections
    )


def _transcript_lines(segments: list[Segment], from_ms: int, to_ms: int, limit: int = 6000) -> str:
    picked: list[str] = []
    used = 0
    truncated = False
    for seg in segments:
        if "noise" in seg.flags:
            continue
        if seg.end_ms <= from_ms:
            continue
        if to_ms and seg.start_ms >= to_ms:
            break
        mark = "？" if "low_conf" in seg.flags else ""
        line = f"[{_ts(seg.start_ms)}] {(seg.text or '').strip()}{mark}"
        if used + len(line) > limit:
            truncated = True
            break
        picked.append(line)
        used += len(line) + 1
    if not picked:
        return "（这个时间段没有内容）"
    body = "\n".join(picked)
    if truncated:
        body += "\n…（这一段还没显示完，可按时间段补读）"
    return body


def agent_frame_plan(
    client,
    *,
    course: str,
    episode: str,
    segments: list[Segment],
    sections: list[Section],
    duration_ms: int,
    window_start_ms: int = 0,
    window_end_ms: int | None = None,
    inline_transcript: bool = False,
    grab: Callable[..., str],
    grab_many: Callable[[list[tuple[int, str]]], list[str]] | None = None,
    max_frames: int = 6,
    min_gap_ms: int = 2500,
    max_steps: int = 8,
    log: Callable[[str], None] | None = None,
) -> list[FrameRequest] | None:
    """让模型自己决定看哪几帧。返回 None 表示"这次用不了 agent"，调用方回退词表。

    `grab(at_ms, reason) -> 画面文字`：取帧 + 视觉转写由调用方注入（stage 层负责
    ffmpeg / 视觉模型），所以这里可以离线测。
    """
    say = log or (lambda _m: None)
    if not segments or max_frames <= 0:
        return []

    window_start = max(0, int(window_start_ms or 0))
    if window_end_ms is None:
        window_end = max(window_start, int(duration_ms))
    else:
        window_end = max(window_start, min(int(window_end_ms), int(duration_ms)))
    transcript_block = ""
    if inline_transcript:
        transcript_block = _transcript_lines(
            segments, window_start, window_end, limit=9000
        )

    gap = max(2000, int(min_gap_ms))
    grabbed: dict[int, tuple[int, str, str]] = {}   # bucket -> (at_ms, caption, reason)
    order: list[int] = []

    def _read(from_ms: int = 0, to_ms: int = 0) -> str:
        return _transcript_lines(segments, int(from_ms), int(to_ms))

    def _near_bucket(at_ms: int) -> int | None:
        for key, (other_at, _cap, _r) in grabbed.items():
            if abs(int(other_at) - at_ms) < gap:
                return key
        return None

    def _clamp_window(at_ms: int) -> int:
        hi = max(window_start, min(window_end, max(0, duration_ms - 500)))
        return max(window_start, min(int(at_ms), hi))

    def _grab(at_ms: int | None = None, ts: str = "", reason: str = "") -> str:
        if at_ms is None and ts:
            try:
                at_ms = ts_to_ms(str(ts))
            except (TypeError, ValueError):
                return "ERROR: ts 格式应为 mm:ss / hh:mm:ss"
        if at_ms is None:
            return "ERROR: 需要 at_ms 或 ts"
        at = _clamp_window(at_ms)
        bucket = at // gap
        near = _near_bucket(at)
        if near is not None:
            return f"这一带已经取过（{_ts(grabbed[near][0])}）：{grabbed[near][1][:400]}"
        if len(grabbed) >= max_frames:
            return f"ERROR: 已达取帧上限 {max_frames}，请直接用现有画面信息收尾。"
        try:
            caption = str(grab(at, reason))
        except FrameSkipped as e:      # 调用方（stage 层）已经判定过重复
            return str(e)
        except Exception as e:  # 取帧失败当作工具错误反馈给模型
            return f"ERROR: 取帧失败（{type(e).__name__}: {e}）"
        # 画面内容重复就不计入：模型有时会隔几秒再取一次同一页 PPT。
        # 时间桶只能挡住"很近"，内容判断才能挡住"隔了一分钟还是同一页"。
        for _bucket, (other_at, other_cap, _r) in grabbed.items():
            if _caption_same(caption, other_cap):
                return (
                    f"这一帧和 {_ts(other_at)} 那帧画面内容相同，未计入；"
                    "这一带不用再取，继续写或换别处。"
                )
        grabbed[bucket] = (at, caption, reason)
        order.append(bucket)
        return caption or "（画面没有可读信息）"

    def _grab_many(items) -> str:
        """批量取帧：一次工具调用里并发处理多帧。"""
        if not isinstance(items, list) or not items:
            return "ERROR: items 必须是非空数组"
        cleaned: list[tuple[int, str]] = []
        parts: list[str] = []
        for item in items[:8]:
            try:
                at = item.get("at_ms")
                if at is None and item.get("ts"):
                    at = ts_to_ms(str(item["ts"]))
                at = _clamp_window(int(at))
                reason = str(item.get("reason") or "")
            except (TypeError, ValueError, AttributeError):
                parts.append("ERROR: 有一项缺少合法的 at_ms")
                continue
            bucket = at // gap
            near = _near_bucket(at)
            if near is not None:
                parts.append(
                    f"[{_ts(at)}] 这一带已经取过（{_ts(grabbed[near][0])}），跳过。"
                )
                continue
            if len(grabbed) + len(cleaned) >= max_frames:
                parts.append(f"ERROR: 已达取帧上限 {max_frames}，其余帧不再取。")
                break
            cleaned.append((at, reason))
        if not cleaned:
            return "\n".join(parts) or "没有可取的帧"

        if grab_many is not None:
            captions = grab_many(cleaned)
        else:
            # 单帧回调已经很熟：它自己会更新 grabbed 和内容去重，不能再拿
            # 返回的 caption 和 grabbed 比一次，否则每帧都会判成“和自己相同”。
            return "\n\n".join(
                f"[{_ts(at)}] {_grab(at, reason)}" for at, reason in cleaned
            )

        for (at, reason), caption in zip(cleaned, captions):
            caption = str(caption or "")
            if caption.startswith(
                ("这一带已经取过", "这一批里", "这一帧和", "已达截图上限", "ERROR:")
            ):
                parts.append(f"[{_ts(at)}] {caption}")
                continue
            duplicate_at = None
            for _bucket, (other_at, other_cap, _r) in grabbed.items():
                if _caption_same(caption, other_cap):
                    duplicate_at = other_at
                    break
            if duplicate_at is not None:
                parts.append(
                    f"[{_ts(at)}] 这一帧和 {_ts(duplicate_at)} 那帧画面内容相同，未计入。"
                )
                continue
            bucket = at // gap
            grabbed[bucket] = (at, caption, reason)
            order.append(bucket)
            parts.append(f"[{_ts(at)}] {caption}")
        return "\n\n".join(parts)

    tools = [
        Tool(
            name="read_transcript",
            description="读取指定时间段的转写（毫秒）。from_ms=0,to_ms=0 表示整段。",
            parameters={
                "type": "object",
                "properties": {
                    "from_ms": {"type": "integer", "description": "起始毫秒，含"},
                    "to_ms": {"type": "integer", "description": "结束毫秒，不含；0 表示到结尾"},
                },
            },
            handler=_read,
        ),
        Tool(
            name="grab_frame",
            description="截取指定时刻的画面并返回画面上的文字（公式/代码/表格/界面）。",
            parameters={
                "type": "object",
                "properties": {
                    "at_ms": {"type": "integer", "description": "毫秒时间戳"},
                    "ts": {"type": "string", "description": "时间戳，如 12:34 或 1:02:03"},
                    "reason": {"type": "string", "description": "为什么需要看这一帧"},
                },
            },
            handler=_grab,
        ),
    ]
    if grab_many is not None:
        tools.append(
            Tool(
                name="grab_frames",
                description=(
                    "一次取多帧（会并发处理）。已经确定多个需要看的时间点时用这个，"
                    "比连续调用 grab_frame 快。一次最多 8 帧。"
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
                handler=_grab_many,
            )
        )

    user = (
        f"课程：{course}\n本讲：{episode}\n"
        f"本段：{_ts(window_start)}–{_ts(window_end)}"
        f"（时长 {_ts(max(0, window_end - window_start))}）\n\n"
        f"章节大纲：\n{_section_outline(sections)}\n\n"
    )
    if transcript_block:
        user += (
            "本段转写（已直接给出；只有末尾标注还没显示完时，才用 "
            "read_transcript 补读那一段）：\n"
            f"{transcript_block}\n\n"
            "先看上面的本段转写，需要确认画面时调用 grab_frame；"
            "如果一次确定多个位置，用 grab_frames 批量取（会并发），"
            "最后按约定的 JSON 收尾。"
        )
    else:
        user += (
            "先用 read_transcript 读转写（可以按时间段读），需要确认画面时调用 grab_frame；"
            "如果一次确定多个位置，用 grab_frames 批量取（会并发），最后按约定的 JSON 收尾。"
        )
    try:
        result = run_agent(
            client,
            system=FRAME_AGENT_SYSTEM.format(max_frames=max_frames),
            user=user,
            tools=tools,
            max_steps=max_steps,
            max_tool_calls=max_frames + 4,   # 读转写多给几次，取帧上限单独卡
            max_tokens=3000,
            log=say,
        )
    except ToolsUnsupported as e:
        say(f"  模型不支持工具调用，改用关键词规则：{e}")
        return None

    if not grabbed:
        if result.text:
            say(f"  模型判断不需要看画面：{result.text[:80]}")
            return []
        return None

    chosen: list[int] = []
    hit_limit = result.stop != "final"
    if not hit_limit and result.text:
        try:
            data = _json_block(result.text)
            for item in data.get("frames") or []:
                at = int(item.get("at_ms") or -1)
                near = _near_bucket(at)
                if near is not None and near not in chosen:
                    chosen.append(near)
        except (ValueError, TypeError, KeyError, AttributeError):
            # 收尾 JSON 可能被截断/夹了说明文字。只要还能读到 at_ms，
            # 就按模型已经选过的帧继续，不必退回“全部取过”。
            for at in (int(x) for x in re.findall(r'"at_ms"\s*:\s*(\d+)', result.text)):
                near = _near_bucket(at)
                if near is not None and near not in chosen:
                    chosen.append(near)
            if chosen:
                say("  收尾 JSON 不完整，按已识别的帧继续")
            else:
                say(f"  收尾 JSON 不可用，保留实际取过的 {len(order)} 帧继续")
    elif hit_limit:
        why = {"max_steps": "轮数上限", "max_calls": "工具调用上限", "deadline": "时间上限"}.get(
            result.stop, result.stop
        )
        say(f"  取帧达到{why}，保留实际取过的 {len(order)} 帧继续")

    # 模型取了帧但没在收尾里列出来：以"取过"为准（它当时认为需要看）
    if not chosen:
        chosen = list(order)
    chosen.sort(key=lambda b: grabbed[b][0])

    out: list[FrameRequest] = []
    for bucket in chosen:
        at, caption, reason = grabbed[bucket]
        sec = _section_of(sections, at)
        cue = reason or "模型判断需要看画面"
        out.append(
            FrameRequest(
                at_ms=at,
                section_idx=sec.idx if sec else 0,
                section_title=sec.title if sec else "",
                cue=cue,
                reason=reason or caption[:120],
            )
        )
    say(f"  模型取了 {len(out)} 帧（上限 {max_frames}）")
    return out


def _norm_caption(text: str) -> str:
    return re.sub(r"[\s*#`>\-•·|:：，。！？、；;,.!?()（）\[\]【】]+", "", (text or "").lower())


def _caption_same(a: str, b: str, *, threshold: float = 0.9) -> bool:
    """两帧的画面文字是不是同一块内容。

    用 3-gram 而不是 2-gram：画面转写里"**画面信息提取**"这类模板句占了不少比例，
    2-gram 会让两张不相干的 PPT 也显得很像。
    """
    x, y = _norm_caption(a), _norm_caption(b)
    if not x or not y:
        return False
    if min(len(x), len(y)) / max(len(x), len(y)) < 0.6:
        return False
    gx = {x[i : i + 3] for i in range(len(x) - 2)}
    gy = {y[i : i + 3] for i in range(len(y) - 2)}
    if not gx or not gy:
        return False
    return len(gx & gy) / len(gx | gy) >= threshold


def _json_block(text: str) -> dict:
    t = text.strip()
    t = re.sub(r"```(?:json)?\s*|\s*```", "", t)
    for obj_text in _objects(t):
        for candidate in (obj_text, re.sub(r",\s*([}\]])", r"\1", obj_text)):
            try:
                obj = json.loads(candidate, strict=False)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    raise ValueError("没有可解析的 JSON 对象")


def _objects(text: str):
    """按括号配对切出完整 JSON 对象；忽略字符串里的括号。"""
    i = 0
    while True:
        start = text.find("{", i)
        if start < 0:
            return
        depth = 0
        in_str = False
        escaped = False
        for j in range(start, len(text)):
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    yield text[start : j + 1]
                    i = j + 1
                    break
        else:
            return
