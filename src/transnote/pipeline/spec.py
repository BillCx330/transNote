"""阶段声明。

把“阶段名 / 产物 / 依赖”集中在一处，避免 runner、stages、测试各复制一份。
执行器仍复用现有的缓存键规则；这是渐进式重构的第一步。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StageSpec:
    name: str
    output: str
    requires: tuple[str, ...] = ()


STAGE_SPECS: tuple[StageSpec, ...] = (
    StageSpec("acquire", "acquire.json"),
    StageSpec("transcribe", "segments.raw.jsonl", ("acquire",)),
    StageSpec("normalize", "segments.jsonl", ("transcribe",)),
    StageSpec("segment", "sections.json", ("normalize",)),
    # frames 先跑，避免只改规划提示词时无谓地重新抓帧。
    StageSpec("frames", "frames.json", ("segment",)),
    # outline 是知识点结构；segment 保留为时间轴/导航结构。
    StageSpec("outline", "outline.json", ("segment", "frames")),
    StageSpec("summarize", "summary.json", ("outline", "frames")),
    StageSpec("render", "note.md", ("summarize",)),
)

STAGES: list[str] = [s.name for s in STAGE_SPECS]
FILE_OF_STAGE: dict[str, str] = {s.name: s.output for s in STAGE_SPECS}
STAGE_BY_NAME: dict[str, StageSpec] = {s.name: s for s in STAGE_SPECS}
