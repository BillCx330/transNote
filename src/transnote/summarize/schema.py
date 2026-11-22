"""笔记结构（schema v3）。

v2 是"填字段"：模型往固定槽位里塞内容，槽位设计决定了笔记上限。
v3 改成"模型写正文"：规划由模型定，正文由模型写，我方只保留外壳（frontmatter、
标题、空行规整）与降级能力。

这不是放弃结构，而是把结构决策交给更懂内容的一方。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 3


@dataclass(slots=True)
class PlanSection:
    """规划里的一个部分。模型自己决定分几块、每块讲什么。

    `from_line` / `to_line` 是**规划输入转写**的 1-based 句子编号（长课时
    输入是开头/中段/结尾的采样，不是全量转写）。它们用于知识点级覆盖检查：
    某个知识点对应的转写词，在笔记里找不找得到。
    """

    title: str
    role: str = ""   # 定义 / 规则 / 示例 / 对比 / 步骤 / 易错 / 练习 / 背景
    hint: str = ""   # 这一部分要说清什么
    from_line: int = 0
    to_line: int = 0

    def to_dict(self) -> dict[str, Any]:
        out = {"title": self.title, "role": self.role, "hint": self.hint}
        if self.from_line or self.to_line:
            out["from"] = self.from_line
            out["to"] = self.to_line
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PlanSection":
        def _int(value: Any) -> int:
            try:
                return max(0, int(float(str(value).strip())))
            except (TypeError, ValueError, OverflowError):
                return 0

        return cls(
            title=str(d.get("title") or "").strip(),
            role=str(d.get("role") or "").strip(),
            hint=str(d.get("hint") or "").strip(),
            from_line=_int(d.get("from")),
            to_line=_int(d.get("to")),
        )


@dataclass(slots=True)
class NotePlan:
    content_type: str = "general"
    note_title: str = ""
    learner_goal: str = ""
    sections: list[PlanSection] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "content_type": self.content_type,
            "note_title": self.note_title,
            "learner_goal": self.learner_goal,
            "sections": [s.to_dict() for s in self.sections],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "NotePlan":
        return cls(
            content_type=str(d.get("content_type") or "general"),
            note_title=str(d.get("note_title") or "").strip(),
            learner_goal=str(d.get("learner_goal") or "").strip(),
            sections=[PlanSection.from_dict(s) for s in d.get("sections") or []],
        )


@dataclass(slots=True)
class NoteSummary:
    mode: str  # llm | extractive | none
    model: str = ""
    note_title: str = ""
    content_type: str = ""
    learner_goal: str = ""
    markdown: str = ""
    plan: NotePlan | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    """调用统计 + 质量指标。`quality` 是嵌套 dict，所以不能用 dict[str, int]。"""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": self.mode,
            "model": self.model,
            "note_title": self.note_title,
            "content_type": self.content_type,
            "learner_goal": self.learner_goal,
            "markdown": self.markdown,
            "plan": self.plan.to_dict() if self.plan else None,
            "usage": self.usage,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "NoteSummary":
        return cls(
            mode=d.get("mode", "none"),
            model=d.get("model", ""),
            note_title=d.get("note_title", ""),
            content_type=d.get("content_type", ""),
            learner_goal=d.get("learner_goal", ""),
            markdown=d.get("markdown", ""),
            plan=NotePlan.from_dict(d["plan"]) if d.get("plan") else None,
            usage=dict(d.get("usage") or {}),
        )

    @property
    def heading_count(self) -> int:
        return sum(1 for line in self.markdown.splitlines() if line.startswith("## "))
