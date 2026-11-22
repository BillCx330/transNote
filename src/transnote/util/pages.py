"""解析「指定分集」输入：支持 1,3,5-9，以及中英文逗号、顿号、空格混用。"""

from __future__ import annotations

import re

MAX_PAGES = 2000

_SEP = re.compile(r"[,，、;；]+")
_DASH = re.compile(r"\s*[-~～–—]\s*")
_TOKEN = re.compile(r"^(\d+)(?:-(\d+))?$")


class EpisodeSpecError(ValueError):
    """分集表达式不合法。"""


def parse_episode_spec(spec: str | None) -> list[int] | None:
    """展开成从 1 开始的集数列表；空输入返回 []，None 原样返回。

    区间包含两端，倒序区间（9-1）按正序处理；重复数字自动去重并排序。
    单次最多展开 2000 集，避免误输入一个巨大区间把内存吃满。
    """
    if spec is None:
        return None
    text = _SEP.sub(",", str(spec))
    text = _DASH.sub("-", text)
    seen: set[int] = set()
    for chunk in text.split(","):
        for token in chunk.split():
            match = _TOKEN.match(token)
            if not match:
                raise EpisodeSpecError(f"无法识别「{token}」")
            start = int(match.group(1))
            end = int(match.group(2) or start)
            if start < 1 or end < 1:
                raise EpisodeSpecError("集数必须从 1 开始")
            if start > end:
                start, end = end, start
            if end - start + 1 > MAX_PAGES:
                raise EpisodeSpecError(f"单次最多指定 {MAX_PAGES} 集")
            seen.update(range(start, end + 1))
    return sorted(seen)
