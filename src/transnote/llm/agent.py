"""有界工具调用循环。

为什么要有它
------------
"要不要看画面"原来是固定词表判断的：讲者说"大家注意这里"就漏，把"代码解释器"
里的"代码"当线索又会误触发。改成让模型自己决定：给它 `grab_frame` 工具，觉得
转写不够就取一帧，看完画面文字再决定要不要继续，最后给出成品。

不是放任它无限调工具。三条硬约束：

1. **轮数与调用次数有上限**（`max_steps` / `max_tool_calls`），到顶就带着现有
   信息收尾；
2. **同一工具同一参数只执行一次**，模型重复调用直接回放结果（既省钱也防死循环）；
3. **任何工具异常都变成一条 ERROR 消息喂回去**，模型可自行补救，整集不会挂。

客户端不支持 tool calling（或服务端拒绝 tools 参数）时抛 `ToolsUnsupported`，
由调用方退回确定性方案——这一点很重要，不能让"更聪明"变成"更容易失败"。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .client import LlmClient, ToolsUnsupported

__all__ = ["AgentResult", "AgentStep", "Tool", "ToolsUnsupported", "run_agent"]


class ToolNotice(Exception):
    """工具没执行，但属于正常情况（例如"这一带已经取过"）。

    和 ERROR 区分开：模型看到 ERROR 会以为工具坏了，去换参数重试；
    看到"已经取过"就知道该往下走了。
    """


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., str]

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class AgentStep:
    tool: str
    args: dict
    ok: bool
    result_preview: str


@dataclass
class AgentResult:
    text: str
    steps: list[AgentStep] = field(default_factory=list)
    stop: str = "final"  # final | max_steps | max_calls | deadline


def _parse_args(raw: str | dict | None) -> dict:
    """解析工具参数。**非法 JSON 要报错给模型**，不能静默当成空参数——

    静默降级会让模型以为"工具执行了但没结果"，比直接告诉它参数错了更难排查。
    """
    if isinstance(raw, dict):
        return raw
    text = (raw or "").strip()
    if not text:
        return {}
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("参数必须是 JSON 对象")
    return obj


def run_agent(
    client: LlmClient,
    *,
    system: str,
    user: str,
    tools: list[Tool],
    max_steps: int = 6,
    max_tool_calls: int = 8,
    max_tokens: int = 2500,
    deadline_s: float = 360.0,
    log: Callable[[str], None] | None = None,
) -> AgentResult:
    """跑一轮工具循环，返回模型的最终文本。

    `max_steps` 是"模型回合数"（一次请求算一轮），`max_tool_calls` 是"工具执行
    总次数"。两个都到顶时，把最后一次模型输出当作成品返回。
    """
    say = log or (lambda _m: None)
    registry = {t.name: t for t in tools}
    schemas = [t.schema() for t in tools]
    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    steps: list[AgentStep] = []
    cache: dict[tuple[str, str], str] = {}
    calls = 0
    started = time.monotonic()
    last_text = ""
    stop = "max_steps"

    for round_no in range(1, max_steps + 1):
        if time.monotonic() - started > deadline_s:
            stop = "deadline"
            break
        reply = client.chat_tools(messages, schemas, max_tokens=max_tokens)
        msg = reply.message or {}
        content = (msg.get("content") or "").strip()
        if content:
            last_text = content

        tool_calls = msg.get("tool_calls") or []
        assistant: dict = {"role": "assistant", "content": msg.get("content") or ""}
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        messages.append(assistant)

        if not tool_calls:
            return AgentResult(text=last_text, steps=steps, stop="final")

        for i, call in enumerate(tool_calls):
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            try:
                args = _parse_args(fn.get("arguments"))
                bad_args = ""
            except (TypeError, ValueError) as e:
                args, bad_args = {}, f"ERROR: 参数不是合法 JSON（{e}）"
            key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))

            if bad_args:
                result = bad_args
            elif calls >= max_tool_calls:
                result = "ERROR: 已达到工具调用次数上限，请直接用现有信息给出最终结果。"
                stop = "max_calls"
            elif key in cache:
                result = cache[key]          # 重复调用不回放副作用
            elif name not in registry:
                result = f"ERROR: 未知工具「{name}」"
            else:
                try:
                    result = str(registry[name].handler(**args))
                except TypeError as e:
                    result = f"ERROR: 参数不合法（{e}）"
                except ToolNotice as e:      # 正常跳过，原样回给模型
                    result = str(e)
                except Exception as e:       # 工具失败不能拖垮整集
                    result = f"ERROR: {type(e).__name__}: {e}"
                cache[key] = result
                calls += 1
                steps.append(
                    AgentStep(name, args, not result.startswith("ERROR:"), result[:120])
                )
                say(f"    工具 {name}({_brief(args)}) → {_result_brief(name, result)}".rstrip())

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or f"call_{round_no}_{i}",
                    "content": result[:16000],
                }
            )

    # 步数/时间到顶但模型还没给正文：再要一次纯文本收尾，别白费已抓到的画面。
    if not last_text:
        try:
            reply = client.chat_tools(
                messages
                + [{"role": "user", "content": "请直接用最终正文回答，不要再调用工具。"}],
                [],
                max_tokens=max_tokens,
            )
            last_text = ((reply.message or {}).get("content") or "").strip()
        except Exception as e:
            say(f"    收尾请求失败（{type(e).__name__}），保留已有工具结果")
    return AgentResult(text=last_text, steps=steps, stop=stop)


def _brief(args: dict) -> str:
    parts = []
    for key, value in args.items():
        text = str(value).replace("\n", " ")
        if len(text) > 60:
            text = text[:60] + "…"
        parts.append(f"{key}={text}")
    return ", ".join(parts)


def _result_brief(name: str, result: str) -> str:
    """日志只留可读摘要，不把转写/画面原文倒进控制台。"""
    if result.startswith("ERROR:"):
        return result[:80].replace("\n", " ")
    if name == "read_transcript":
        return f"读取 {len(result)} 字"
    if name == "grab_frame":
        return "无有效画面" if "无有效画面" in result else "已读取画面"
    return result[:60].replace("\n", " ")
