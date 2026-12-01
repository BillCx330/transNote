"""按需截图交给模型决策：它自己读转写、自己决定看哪一帧、自己收尾。"""

from __future__ import annotations

import json

from transnote.domain.models import Section, Segment
from transnote.enrich.frames import _json_block, agent_frame_plan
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
        Segment(
            id=f"s{i}",
            start_ms=i * 10_000,
            end_ms=i * 10_000 + 9_000,
            text=f"第{i}段讲了一个知识点",
            source="asr",
        )
        for i in range(6)
    ]


def _sections() -> list[Section]:
    return [Section(id="sec_01", idx=1, title="公式推导", start_ms=0, end_ms=60_000, seg_ids=["s0"])]


def _plan(client, grabbed, *, max_frames: int = 6, grab_many=None):
    return agent_frame_plan(
        client,
        course="线性代数",
        episode="第一讲",
        segments=_segments(),
        sections=_sections(),
        duration_ms=60_000,
        grab=lambda at_ms, reason="": grabbed.append((at_ms, reason)) or f"画面文字@{at_ms}",
        grab_many=grab_many,
        max_frames=max_frames,
        min_gap_ms=8000,
        max_steps=6,
    )


def test_agent_grab_then_final_json():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("read_transcript", {})]},
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 25_000, "reason": "公式推导"})]},
            {
                "content": json.dumps(
                    {"frames": [{"at_ms": 25_000, "reason": "公式推导"}], "skipped": "其余口述"}
                )
            },
        ]
    )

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


def test_agent_inlines_chunk_transcript_and_window():
    client = ScriptedClient(
        [
            {"content": json.dumps({"frames": [], "skipped": "纯口述"})},
        ]
    )
    out = agent_frame_plan(
        client,
        course="线性代数",
        episode="第一讲",
        segments=_segments(),
        sections=_sections(),
        duration_ms=60_000,
        window_start_ms=20_000,
        window_end_ms=40_000,
        inline_transcript=True,
        grab=lambda at_ms, reason="": f"画面文字@{at_ms}",
        max_frames=4,
        min_gap_ms=8000,
        max_steps=4,
    )
    assert out == []
    prompt = client.seen[0][-1]["content"]
    assert "本段：00:20–00:40" in prompt
    assert "本段转写" in prompt
    assert "第2段讲了一个知识点" in prompt
    assert "第3段讲了一个知识点" in prompt
    assert "第4段讲了一个知识点" not in prompt


def test_agent_can_grab_multiple_frames_in_one_batch():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient(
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
            {"content": json.dumps({"frames": [{"at_ms": 25_000}, {"at_ms": 45_000}], "skipped": ""})},
        ]
    )

    out = _plan(
        client,
        captured,
        grab_many=lambda items: [f"批量文字@{at}" for at, _ in items],
    )

    assert [r.at_ms for r in out] == [25_000, 45_000]
    assert captured == []
    assert "批量文字@25000" in client.seen[-1][-1]["content"]
    assert "批量文字@45000" in client.seen[-1][-1]["content"]


def test_agent_step_limit_keeps_grabbed_frames_without_json_error():
    """达到回合上限是正常收尾，不该报成“JSON 解析失败”。"""
    logs: list[str] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 25_000, "reason": "a"})]},
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 45_000, "reason": "b"})]},
        ]
    )
    out = agent_frame_plan(
        client,
        course="线性代数",
        episode="第一讲",
        segments=_segments(),
        sections=_sections(),
        duration_ms=60_000,
        grab=lambda at_ms, reason="": f"画面文字@{at_ms}",
        max_frames=6,
        min_gap_ms=8000,
        max_steps=2,
        log=logs.append,
    )
    assert [r.at_ms for r in out] == [25_000, 45_000]
    joined = "\n".join(logs)
    assert "轮数上限" in joined
    assert "JSON 解析失败" not in joined


def test_agent_drops_frames_it_did_not_choose():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000}, "c1")]},
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 30_000}, "c2")]},
            {"content": json.dumps({"frames": [{"at_ms": 30_000, "reason": "代码"}]})},
        ]
    )
    out = _plan(client, captured)
    assert [r.at_ms for r in out] == [30_000]


def test_agent_says_no_frames():
    client = ScriptedClient(
        [
            {"content": json.dumps({"frames": [], "skipped": "纯口述，不需要画面"})},
        ]
    )
    assert _plan(client, []) == []


def test_agent_duplicate_grab_reuses_caption():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000}, "c1")]},
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 12_000}, "c2")]},
            {"content": json.dumps({"frames": [{"at_ms": 10_000, "reason": "x"}]})},
        ]
    )
    out = _plan(client, captured)
    assert len(captured) == 1  # 8 秒内只真取一次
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
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000})]},
            {"content": json.dumps({"frames": []})},
        ]
    )

    def boom(at_ms, reason=""):
        raise RuntimeError("ffmpeg 挂了")

    out = agent_frame_plan(
        client,
        course="c",
        episode="e",
        segments=_segments(),
        sections=_sections(),
        duration_ms=60_000,
        grab=boom,
        max_frames=3,
        min_gap_ms=8000,
        max_steps=4,
    )
    assert out == []
    assert "ffmpeg 挂了" in client.seen[1][-1]["content"]


def test_agent_keeps_grabbed_frames_when_json_is_broken():
    captured: list[tuple[int, str]] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 20_000, "reason": "图"})]},
            {"content": "我取了一帧，但忘了给 JSON"},
        ]
    )
    out = _plan(client, captured)
    assert [r.at_ms for r in out] == [20_000]


def test_agent_falls_back_when_tools_unsupported():
    from transnote.llm.agent import ToolsUnsupported

    class NoTools(ScriptedClient):
        def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
            raise ToolsUnsupported("HTTP 400: tools not supported")

    assert _plan(NoTools([]), []) is None


def test_same_screen_content_is_not_counted_twice():
    """隔一分钟又取到同一页 PPT：靠画面文字判重，而不是靠时间桶。"""
    captured: list[int] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000}, "c1")]},
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 70_000}, "c2")]},
            {"content": json.dumps({"frames": [{"at_ms": 10_000, "reason": "同一页"}]})},
        ]
    )

    def grab(at_ms, reason=""):
        captured.append(at_ms)
        return "代码解释器：在沙盒中运行 Python，预装 pandas / numpy / matplotlib。"

    out = agent_frame_plan(
        client,
        course="c",
        episode="e",
        segments=_segments(),
        sections=_sections(),
        duration_ms=90_000,
        grab=grab,
        max_frames=3,
        min_gap_ms=2500,
        max_steps=4,
    )
    assert captured == [10_000, 70_000]  # 两次都真取了（时间上离得远）
    assert [r.at_ms for r in out] == [10_000]
    assert "内容相同" in client.seen[2][-1]["content"]


def test_different_screens_are_both_kept():
    captured: list[int] = []
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 10_000}, "c1")]},
            {"content": "", "tool_calls": [_call("grab_frame", {"at_ms": 70_000}, "c2")]},
            {"content": json.dumps({"frames": [{"at_ms": 10_000}, {"at_ms": 70_000}]})},
        ]
    )
    captions = {
        10_000: "升级清单：GPT-4 Turbo、DALL·E 3、代码解释器，三项同时上线。",
        70_000: "价格页：个人版每月 20 美元，企业版按席位计费，年付有折扣。",
    }

    def grab(at_ms, reason=""):
        captured.append(at_ms)
        return captions[at_ms]

    out = agent_frame_plan(
        client,
        course="c",
        episode="e",
        segments=_segments(),
        sections=_sections(),
        duration_ms=90_000,
        grab=grab,
        max_frames=3,
        min_gap_ms=2500,
        max_steps=4,
    )
    assert len(out) == 2


def test_grabber_respects_total_budget(tmp_path):
    """截图上限是"这一集总共几张"：写作阶段补取也算，不能突破界面填的值。"""
    from types import SimpleNamespace

    from transnote.config import Config
    from transnote.pipeline.stages import FrameGrabber

    cfg = Config(app={"data_dir": tmp_path}, llm={"enabled": False}, frames={"max_per_episode": 1})
    ctx = SimpleNamespace(
        cfg=cfg,
        course=SimpleNamespace(id="c"),
        episode=SimpleNamespace(idx=1),
        store=SimpleNamespace(episode_dir=lambda *a, **k: tmp_path),
        log=lambda _m: None,
    )
    g = FrameGrabber(ctx, existing=[{"at_ms": 5_000, "text": "已有的一帧", "image": "x.jpg"}])
    try:
        g.capture(50_000, "写作时想补一帧")
        raise AssertionError("应该被上限拦住")
    except Exception as e:  # FrameSkipped
        assert "上限" in str(e)


def test_json_block_tolerates_prose_and_trailing_comma():
    text = '收尾如下：\n{"frames": [{"at_ms": 1000, "reason": "x"},], "skipped": "ok"}\n以上。'
    data = _json_block(text)
    assert data["frames"][0]["at_ms"] == 1000
    assert data["skipped"] == "ok"
