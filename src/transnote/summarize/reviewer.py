"""审校：把「评分 + 问题 + 修订稿」和收敛循环从 author.py 里拆出来。

这里负责一次审校调用的 Prompt 组装、结果归一化，以及多轮 refine 的收敛
策略；author.py 只负责写作和最终汇总。
"""

from __future__ import annotations

import re
import time

from ..domain.models import Segment
from .quality import analyze
from .prompts import EMOJI_ON_CHECK, REVIEW_PROMPT, SYSTEM
from .text import fmt_segments, plan_lines, strip_h1

_SCORE_NUM = re.compile(r"-?\d+(?:\.\d+)?")

STRICT_REVIEW_TYPES = frozenset({"事实错误", "编造", "归属"})


def _review_plan_block(plan_lines_text: str) -> str:
    text = str(plan_lines_text or "").strip()
    if not text:
        return ""
    return (
        "\n笔记规划（按此结构核对覆盖度；实际内容与规划不符时以原文为准，"
        "不要为了凑节硬拆）：\n"
        + text
        + "\n"
    )


def _review_visual_block(visual: str) -> str:
    """审校用画面信息：只用来校准专名/公式/代码，不当「编造」证据。"""
    text = (visual or "").strip()
    if not text:
        return ""
    return (
        "\n画面信息（从视频截图提取，用于核对专名/公式/代码）：\n"
        + text[:12000]
        + "\n转写与画面冲突时以画面为准；写作者依据画面做出的纠正，不要判为编造。\n"
    )


def _mechanical_block(hints: list[str] | None) -> str:
    """机械告警不是语义覆盖度、重复度、结构、篇幅、证据校对。"""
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
        draft=draft, lines=fmt_segments(segs), mechanical=mechanical,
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
        # 复核只判断问题是否修掉。只有用户全局显式开了思考才跟随 low；
        # 默认不传字段，避免反而开启推理模式（实测会慢一倍）。
        **(
            {"reasoning_effort": "low"}
            if not revise and getattr(client, "reasoning_effort", None)
            else {}
        ),
    )
    return {
        "score": _norm_score(data.get("score")),
        "issues": _norm_issues(data.get("issues")),
        "verdict": str(data.get("verdict") or "").strip().lower(),
        "revised": strip_h1(str(data.get("revised") or "")) if revise else "",
    }


def _usable_revision(draft: str, revised: str) -> bool:
    """防止模型"总结式修改"：长度骤降或没有二级标题就认为不可用。"""
    if len(revised) < len(draft) * 0.55:
        return False
    in_fence = False
    for line in revised.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and line.startswith("## "):
            return True
    return False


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
                plan_lines=plan_lines(plan) if plan else "",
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


