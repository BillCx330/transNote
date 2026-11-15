"""按需截图交给模型决策：它自己读转写、自己决定看哪一帧、自己收尾。"""

from __future__ import annotations

import json

from transnote.domain.models import Section, Segment
from transnote.enrich.frames import agent_frame_plan
from transnote.llm.client import ToolReply


class ScriptedClient:
    model = "fake"

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict]] = []

    def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
        self.seen.append([dict(m) for m in messages])
        if not self.replies:
            return ToolReply(message={"content": ""})
        return ToolReply(message=self.replies.pop(0))


def _call(name: str, args: dict, cid: str = "c1") -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _segments() -> list[Segment]:
    return [
        Segment(id=f"s{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000,
                text=f"第{i}段讲了一个知识点", source="asr")
        for i in range(6)
    ]


def _sections() -> list[Section]:
    return [Section(id="sec_01", idx=1, title="公式推导", start_ms=0, end_ms=60_000, seg_ids=["s0"])]


def _plan(client, grabbed, *, max_frames: int = 6):
    return agent_frame_plan(
        client,
        course="线性代数",
        episode="第一讲",
        segments=_segments(),
        sections=_sections(),
        duration_ms=60_000,
        grab=lambda at_ms, reason="": grabbed.append((at_ms, reason)) or f"画面文字@{at_ms}",
        max_frames=max_frames,
        min_gap_ms=8000,
        max_steps=6,
    )


def test_agent_grab_then_final_json():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient([
        {"content": "", "tool_calls": [_call("read_transcript", {})]},
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 25_000, "reason": "公式推导"})]},
        {"content": json.dumps({"frames": [{"at_ms": 25_000, "reason": "公式推导"}], "skipped": "其余口述"})},
    ])

    out = _plan(client, captured)

    assert captured == [(25_000, "公式推导")]
    assert len(out) == 1
    assert out[0].at_ms == 25_000
    assert out[0].reason == "公式推导"
    assert out[0].section_title == "公式推导"
    # 转写通过工具喂进去了，而不是整段塞在提示词里
    assert "第0段讲了一个知识点" in client.seen[1][-1]["content"]
    # 画面文字回到了模型手里
    assert "画面文字@25000" in client.seen[2][-1]["content"]


def test_agent_drops_frames_it_did_not_choose():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient([
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000}, "c1")]},
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 30_000}, "c2")]},
        {"content": json.dumps({"frames": [{"at_ms": 30_000, "reason": "代码"}]})},
    ])
    out = _plan(client, captured)
    assert [r.at_ms for r in out] == [30_000]


def test_agent_says_no_frames():
    client = ScriptedClient([
        {"content": json.dumps({"frames": [], "skipped": "纯口述，不需要画面"})},
    ])
    assert _plan(client, []) == []


def test_agent_duplicate_grab_reuses_caption():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient([
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000}, "c1")]},
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 12_000}, "c2")]},
        {"content": json.dumps({"frames": [{"at_ms": 10_000, "reason": "x"}]})},
    ])
    out = _plan(client, captured)
    assert len(captured) == 1                 # 8 秒内只真取一次
    assert len(out) == 1
    assert "已经取过" in client.seen[2][-1]["content"]


def test_agent_respects_frame_budget():
    captured: list[tuple[int, str]] = []

    def many():
        return [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": i * 10_000}, f"c{i}")]}
            for i in range(2)
        ]

    replies = many() + [{"content": json.dumps({"frames": [{"at_ms": 0}, {"at_ms": 10_000}]})}]
    client = ScriptedClient(replies)
    out = _plan(client, captured, max_frames=1)

    assert len(captured) == 1
    assert len(out) == 1
    assert "上限" in client.seen[2][-1]["content"]


def test_agent_grab_failure_is_reported_to_model():
    client = ScriptedClient([
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000})]},
        {"content": json.dumps({"frames": []})},
    ])

    def boom(at_ms, reason=""):
        raise RuntimeError("ffmpeg 挂了")

    out = agent_frame_plan(
        client, course="c", episode="e", segments=_segments(), sections=_sections(),
        duration_ms=60_000, grab=boom, max_frames=3, min_gap_ms=8000, max_steps=4,
    )
    assert out == []
    assert "ffmpeg 挂了" in client.seen[1][-1]["content"]


def test_agent_keeps_grabbed_frames_when_json_is_broken():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient([
        {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 20_000, "reason": "图"})]},
        {"content": "我取了一帧，但忘了给 JSON"},
    ])
    out = _plan(client, captured)
    assert [r.at_ms for r in out] == [20_000]


def test_agent_falls_back_when_tools_unsupported():
    from transnote.llm.agent import ToolsUnsupported

    class NoTools(ScriptedClient):
        def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
            raise ToolsUnsupported("HTTP 400: tools not supported")

    assert _plan(NoTools([]), []) is None
