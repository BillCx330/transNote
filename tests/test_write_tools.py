"""写作阶段的工具循环：模型可以在写某一节时回看转写/看一眼画面。"""

from __future__ import annotations

import json

from transnote.domain.models import Segment
from transnote.llm.client import ToolReply, ToolsUnsupported, Usage
from transnote.summarize.author import WriteTools, write_note
from transnote.summarize.schema import NotePlan, PlanSection

PLAN = NotePlan(
    content_type="tool",
    note_title="测试",
    learner_goal="能照着做",
    sections=[PlanSection(title="代码解释器")],
)


def _segs() -> list[Segment]:
    return [
        Segment(
            id=f"s{i}",
            start_ms=i * 10_000,
            end_ms=i * 10_000 + 9_000,
            text=f"第{i}段：讲代码解释器的用法",
            source="asr",
        )
        for i in range(5)
    ]


class AgentFake:
    model = "fake"

    def __init__(self, replies: list[dict], md: str = "## 1. 兜底正文") -> None:
        self.replies = list(replies)
        self.md = md
        self.usage = Usage()
        self.seen: list[list[dict]] = []
        self.md_calls = 0

    def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
        self.seen.append([dict(m) for m in messages])
        if not self.replies:
            return ToolReply(message={"content": self.md})
        return ToolReply(message=self.replies.pop(0))

    def chat_markdown(self, system, user, *, max_tokens=4000):
        self.md_calls += 1
        return self.md


def _call(name: str, args: dict, cid: str = "c1") -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_writer_can_grab_a_frame_midway():
    grabbed: list[tuple[int, str]] = []
    client = AgentFake(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 25_000, "reason": "看不到公式"})]},
            {"content": "## 1. 代码解释器\n\n画面里是 pandas 示例。\n"},
        ]
    )
    tools = WriteTools(grab=lambda at, reason="": grabbed.append((at, reason)) or "画面：pandas 示例")

    md = write_note(client, "c", "e", PLAN, _segs(), tools=tools)

    assert "pandas" in md
    assert grabbed == [(25_000, "看不到公式")]
    # 提示词里明确告诉模型"有工具、够就别用"
    assert "补充信息工具" in client.seen[0][1]["content"]
    # 工具结果回到了模型手里
    assert "画面：pandas 示例" in client.seen[1][-1]["content"]


def test_writer_can_batch_grab_frames():
    grabbed: list[tuple[int, str]] = []
    client = AgentFake(
        [
            {
                "content": "",
                "tool_calls": [
                    _call(
                        "grab_frames",
                        {
                            "items": [
                                {"at_ms": 25_000, "reason": "公式一"},
                                {"at_ms": 45_000, "reason": "公式二"},
                            ]
                        },
                    )
                ],
            },
            {"content": "## 1. 代码解释器\n\n两处画面都看过了。\n"},
        ]
    )
    tools = WriteTools(
        grab_many=lambda items, include_image=False: [
            grabbed.append((at, reason)) or f"画面@{at}" for at, reason in items
        ],
        inline_frames=False,
    )

    md = write_note(client, "c", "e", PLAN, _segs(), tools=tools)

    assert "两处画面都看过了" in md
    assert grabbed == [(25_000, "公式一"), (45_000, "公式二")]
    assert "画面@25000" in client.seen[1][-1]["content"]
    assert "画面@45000" in client.seen[1][-1]["content"]


def test_writer_tools_accept_timestamp_strings():
    seen: list[int] = []

    def grab(at, reason="", include_image=False):
        seen.append(at)
        return "画面文字"

    tools = WriteTools(
        grab=grab,
        grab_many=lambda items, include_image=False: [
            "一",
            "二",
        ],
    )
    assert tools._grab_handler(ts="1:15", reason="公式") == "画面文字"
    assert tools._grab_many_handler(
        [
            {"ts": "0:10", "reason": "a"},
            {"ts": "2:00", "reason": "b"},
        ]
    )
    assert seen == [75_000]


def test_writer_can_embed_a_grabbed_frame_inline():
    grabbed: list[tuple[int, str, bool]] = []

    def grab(at, reason="", include_image=False):
        grabbed.append((at, reason, include_image))
        return "画面里是一个关系图。\n\n![画面 00:25](frames/frame_000025000.jpg)"

    client = AgentFake(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 25_000, "reason": "关系图"})]},
            {"content": "## 1. 关系图\n\n下图展示依赖关系。\n\n![画面 00:25](frames/frame_000025000.jpg)\n"},
        ]
    )
    md = write_note(client, "c", "e", PLAN, _segs(), tools=WriteTools(grab=grab))

    assert "frames/frame_000025000.jpg" in md
    assert grabbed == [(25_000, "关系图", True)]
    assert "Markdown 图片" in client.seen[0][1]["content"]


def test_writer_can_disable_inline_frame_images():
    seen: list[bool] = []

    def grab(at, reason="", include_image=False):
        seen.append(include_image)
        return "画面文字"

    client = AgentFake(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 25_000})]},
            {"content": "## 1. 内容\n\n正文。\n"},
        ]
    )
    write_note(client, "c", "e", PLAN, _segs(), tools=WriteTools(grab=grab, inline_frames=False))
    assert seen == [False]


def test_writer_can_read_full_transcript():
    client = AgentFake(
        [
            {"content": "", "tool_calls": [_call("read_transcript", {"from_ms": 0, "to_ms": 20_000})]},
            {"content": "## 1. 回顾\n\n写好了。\n"},
        ]
    )
    tools = WriteTools(segments=_segs())

    write_note(client, "c", "e", PLAN, _segs()[:1], tools=tools)

    tool_msg = client.seen[1][-1]["content"]
    assert "第0段" in tool_msg and "第1段" in tool_msg


def test_writer_falls_back_when_tools_unsupported():
    class NoTools(AgentFake):
        def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
            raise ToolsUnsupported("HTTP 400: tools not supported")

    client = NoTools([], md="## 1. 单发正文")
    md = write_note(client, "c", "e", PLAN, _segs(), tools=WriteTools(segments=_segs()))
    assert md == "## 1. 单发正文"
    assert client.md_calls == 1


def test_writer_without_tools_is_one_call():
    client = AgentFake([], md="## 1. 普通正文")
    md = write_note(client, "c", "e", PLAN, _segs())
    assert md == "## 1. 普通正文"
    assert client.md_calls == 1
    assert not client.seen  # 没走工具通道


def test_writer_forces_final_answer_when_tools_hit_limit():
    """工具用满预算但没给正文：最后一轮撤掉工具，只要求正文。"""
    replies = [
        {"content": "", "tool_calls": [_call("read_transcript", {}, "c1")]},
        {"content": "", "tool_calls": [_call("read_transcript", {"to_ms": 1}, "c2")]},
        {"content": "", "tool_calls": [_call("read_transcript", {"to_ms": 2}, "c3")]},
        {"content": "", "tool_calls": [_call("read_transcript", {"to_ms": 3}, "c4")]},
    ]
    client = AgentFake(replies, md="## 1. 兜底正文")
    md = write_note(client, "c", "e", PLAN, _segs(), tools=WriteTools(segments=_segs(), max_steps=4))
    assert md == "## 1. 兜底正文"
    assert client.md_calls == 0
    assert len(client.seen) == 5
