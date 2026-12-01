"""工具循环：模型可以调工具，但必须有上限、可缓存、失败可恢复。"""

from __future__ import annotations

import pytest

from transnote.llm.agent import Tool, ToolsUnsupported, _result_brief, run_agent
from transnote.llm.client import ToolReply


class ScriptedClient:
    """按脚本回放的假客户端。每次 chat_tools 消费一条回复。"""

    model = "fake"

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict]] = []

    def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
        self.seen.append([dict(m) for m in messages])
        if not self.replies:
            return ToolReply(message={"content": "（脚本用完了）"})
        msg = self.replies.pop(0)
        return ToolReply(message=msg)


def _call(name: str, args: str, call_id: str = "c1") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


def _tool(handler, name: str = "echo") -> Tool:
    return Tool(
        name=name,
        description="测试用",
        parameters={"type": "object", "properties": {"x": {"type": "integer"}}},
        handler=handler,
    )


def test_tool_result_is_fed_back_then_final_text():
    seen_args: list[int] = []

    def handler(x: int) -> str:
        seen_args.append(x)
        return f"结果{x}"

    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("echo", '{"x": 7}')]},
            {"content": "最终答复"},
        ]
    )
    res = run_agent(client, system="s", user="u", tools=[_tool(handler)], max_steps=4)

    assert res.text == "最终答复"
    assert res.stop == "final"
    assert seen_args == [7]
    # 第二轮请求里必须带上 assistant(tool_calls) 和 tool 结果
    second = client.seen[1]
    assert second[-1]["role"] == "tool"
    assert second[-1]["content"] == "结果7"
    assert second[-2]["tool_calls"][0]["function"]["name"] == "echo"


def test_tool_error_is_returned_to_model_not_raised():
    def boom(x: int) -> str:
        raise RuntimeError("磁盘满了")

    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("echo", '{"x": 1}')]},
            {"content": "我换个办法"},
        ]
    )
    res = run_agent(client, system="s", user="u", tools=[_tool(boom)])
    assert res.text == "我换个办法"
    assert res.steps and res.steps[0].ok is False
    assert "磁盘满了" in client.seen[1][-1]["content"]


def test_unknown_tool_is_reported():
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("nope", "{}")]},
            {"content": "好"},
        ]
    )
    run_agent(client, system="s", user="u", tools=[_tool(lambda x: "x")])
    assert "未知工具" in client.seen[1][-1]["content"]


def test_duplicate_call_is_cached():
    calls: list[int] = []

    def handler(x: int = 0) -> str:
        calls.append(x)
        return "只该执行一次"

    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("echo", '{"x": 3}', "c1"), _call("echo", '{"x": 3}', "c2")]},
            {"content": "完成"},
        ]
    )
    run_agent(client, system="s", user="u", tools=[_tool(handler)])
    assert calls == [3]


def test_max_steps_stops_the_loop():
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("echo", '{"x": 1}')]},
            {"content": "", "tool_calls": [_call("echo", '{"x": 2}')]},
            {"content": "", "tool_calls": [_call("echo", '{"x": 3}')]},
        ]
    )
    res = run_agent(client, system="s", user="u", tools=[_tool(lambda x: "ok")], max_steps=3)
    assert res.stop == "max_steps"
    # 第 4 次是撤掉工具后的强制收尾请求。
    assert len(client.seen) == 4


def test_max_tool_calls_returns_error_to_model():
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("echo", '{"x": 1}', "c1"), _call("echo", '{"x": 2}', "c2")]},
            {"content": "用现有信息收尾"},
        ]
    )
    res = run_agent(
        client,
        system="s",
        user="u",
        tools=[_tool(lambda x: "ok")],
        max_steps=2,
        max_tool_calls=1,
    )
    assert res.text == "用现有信息收尾"
    assert "上限" in client.seen[1][-1]["content"]


def test_tools_unsupported_propagates():
    class NoTools(ScriptedClient):
        def chat_tools(self, messages, tools, *, max_tokens=2500, model=None):
            raise ToolsUnsupported("HTTP 400: tools not supported")

    with pytest.raises(ToolsUnsupported):
        run_agent(NoTools([]), system="s", user="u", tools=[_tool(lambda x: "x")])


def test_bad_arguments_are_reported():
    client = ScriptedClient(
        [
            {"content": "", "tool_calls": [_call("echo", "not-json")]},
            {"content": "算了"},
        ]
    )
    res = run_agent(client, system="s", user="u", tools=[_tool(lambda x=0: "ok")])
    assert res.text == "算了"
    assert "不是合法 JSON" in client.seen[1][-1]["content"]


def test_tool_log_does_not_dump_transcript_text():
    transcript = "[01:28] 青春的创造始终是推动中华民族勇毅前行的磅礴力量\n[01:32] 第二行"
    assert _result_brief("read_transcript", transcript) == "读取 43 字"
    assert _result_brief("grab_frame", "无有效画面") == "无有效画面"
    assert _result_brief("grab_frame", "画面为一张排名表") == "已读取画面"
