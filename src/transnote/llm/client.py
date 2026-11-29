"""OpenAI 兼容的 LLM 客户端。

只做一件事：给定 system + user，拿回一个**合法 JSON**。
所有"不是 JSON 怎么办"的脏活都在这里处理掉，上层不用关心。
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import random
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

import httpx

from .. import __version__
from ..errors import ErrorCode, FatalError, TransNoteError

logger = logging.getLogger(__name__)

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
# 实测服务端接受 64k；设 32k 留余量。max_tokens 只是上限，不写那么多就不花那份钱，
# 所以宁可给宽——预算给窄导致的截断/重试，反而更贵。
_MAX_TOKENS_CEILING = 32000


class ToolsUnsupported(RuntimeError):
    """服务端/模型不支持 function calling。调用方应退回非工具方案。"""


@dataclass
class ToolReply:
    message: dict
    finish_reason: str = ""


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    retries: int = 0

    def add(self, other: "Usage") -> None:
        self.calls += other.calls
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.retries += other.retries

    def to_dict(self) -> dict:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "retries": self.retries,
        }


def _unwrap_outer_fence(text: str) -> str:
    """只剥掉"整段被一层 ``` 包住"的情况。

    注意不能像 JSON 那样无脑替换 ```：Markdown 正文里的代码块本身就含 ```，
    误删会把代码全毁掉。所以只有内部再无围栏时才认为是外包。
    """
    t = text.strip()
    if not (t.startswith("```") and t.endswith("```")):
        return t
    first_nl = t.find("\n")
    if first_nl < 0:
        return t
    body = t[first_nl + 1 :].rstrip()
    if body.endswith("```"):
        body = body[:-3].rstrip()
    return body if "```" not in body else t


class LlmClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        *,
        timeout_s: float = 120,
        temperature: float = 0.3,
        max_retries: int = 3,
        reasoning_effort: str | None = None,
        vision_reasoning_effort: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self.reasoning_effort = reasoning_effort
        self.vision_reasoning_effort = vision_reasoning_effort
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.temperature = temperature
        self.max_retries = max_retries
        self.usage = Usage()
        # 供应商能力缓存：某些兼容端点不认 response_format/reasoning_effort，
        # 第一次 400 后记住，别每次请求都先失败一次。
        self._no_response_format = False
        self._no_reasoning_effort = False
        # OpenCode Go 要求稳定会话头；其它供应商会忽略这个自定义头。
        # 同一集的所有调用复用同一个 id，便于服务端做路由与 prompt 缓存。
        self.session_id = session_id or f"transnote-{uuid.uuid4().hex}"
        # 每线程独立连接：并发视觉/写作请求各自持有自己的 httpx.Client，
        # 一个请求超时只关自己的连接，不会连带杀掉同刻其它正常请求。
        self._http_local = threading.local()
        self._http_clients: set[httpx.Client] = set()
        self._http_lock = threading.Lock()

    def _client(self) -> httpx.Client:
        client = getattr(self._http_local, "client", None)
        if client is None:
            client = httpx.Client(timeout=self.timeout_s)
            self._http_local.client = client
            with self._http_lock:
                self._http_clients.add(client)
        return client

    def _abort_request(self, client: httpx.Client) -> None:
        """看门狗：只关闭触发超时的那条连接，不影响其它线程。"""
        if getattr(self._http_local, "client", None) is client:
            self._http_local.client = None
        with self._http_lock:
            self._http_clients.discard(client)
        try:
            client.close()
        except Exception:
            pass

    def close(self) -> None:
        self._http_local.client = None
        with self._http_lock:
            clients = list(self._http_clients)
            self._http_clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def __enter__(self) -> "LlmClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _post(self, payload: dict) -> dict:
        if self._no_response_format:
            payload = {k: v for k, v in payload.items() if k != "response_format"}
        if self._no_reasoning_effort:
            payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
        # 允许单次调用覆盖思考强度（视觉转文字用 low），默认仍跟随配置。
        if self.reasoning_effort and "reasoning_effort" not in payload:
            payload = {**payload, "reasoning_effort": self.reasoning_effort}
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": f"transNote/{__version__}",
            "x-opencode-session": self.session_id,
        }
        last: Exception | None = None
        prompt_chars = len(
            json.dumps(payload.get("messages") or [], ensure_ascii=False)
        )
        max_tokens = payload.get("max_tokens")
        for attempt in range(self.max_retries + 1):
            attempt_started = time.monotonic()
            http = self._client()
            # read timeout 会被服务端慢速分块/心跳重置；这里再加一道总时长看门狗。
            timer = threading.Timer(
                max(0.1, float(self.timeout_s)), self._abort_request, args=(http,)
            )
            timer.daemon = True
            timer.start()
            try:
                try:
                    r = http.post(
                        f"{self.base_url}/chat/completions", json=payload, headers=headers
                    )
                finally:
                    timer.cancel()
                if r.status_code == 429 or r.status_code >= 500:
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                if r.status_code >= 400:
                    body = r.text[:300]
                    # 有的供应商不认 response_format / reasoning_effort，去掉再试一次
                    if r.status_code == 400 and "response_format" in payload:
                        self._no_response_format = True
                        payload = {k: v for k, v in payload.items() if k != "response_format"}
                        continue
                    if r.status_code == 400 and "reasoning_effort" in payload:
                        self._no_reasoning_effort = True
                        payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
                        continue
                    raise FatalError(
                        ErrorCode.LLM_FAILED, f"HTTP {r.status_code}: {body}"
                    )
                return r.json()
            except (httpx.HTTPError, RuntimeError, ValueError) as e:
                last = e
                if attempt >= self.max_retries:
                    logger.warning(
                        "LLM 请求最终失败（%s/%s, prompt=%s字, max_tokens=%s, %.1fs）：%s",
                        attempt + 1, self.max_retries + 1,
                        prompt_chars, max_tokens,
                        time.monotonic() - attempt_started, e,
                    )
                    break
                self.usage.retries += 1
                logger.warning(
                    "LLM 请求失败/超时（attempt %s/%s, prompt=%s字, max_tokens=%s, %.1fs），准备重试：%s",
                    attempt + 1, self.max_retries + 1,
                    prompt_chars, max_tokens,
                    time.monotonic() - attempt_started, e,
                )
                # 网络抖动/超时/5xx：给足 2/6/15 秒退避，避免 185P 批量跑
                # 因一次短时断网直接丢掉整组。
                wait = float((2, 6, 15)[min(attempt, 2)])
                response = getattr(e, "response", None)
                if response is not None:
                    resp_headers = getattr(response, "headers", None)
                    raw = resp_headers.get("Retry-After", "") if hasattr(resp_headers, "get") else ""
                    try:
                        wait = max(wait, min(60.0, float(raw)))
                    except (TypeError, ValueError):
                        pass
                # 抖动避免同批视觉请求在同一秒一起重试。
                time.sleep(wait + random.uniform(0, 0.5))
        raise FatalError(ErrorCode.LLM_FAILED, f"{type(last).__name__}: {last}") from last

    def chat_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        tool_choice: str = "auto",
        max_tokens: int = 2500,
        model: str | None = None,
    ) -> ToolReply:
        """原生 function calling。返回的 message 里可能带 tool_calls。

        服务端不认 tools（400 且文案提到 tool/function）时抛 ToolsUnsupported，
        让调用方降级到确定性方案；其它错误照常抛。
        """
        payload = {
            "model": model or self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
        }
        # tools=[] 用于“收尾只要正文”的最后一轮；不要给供应商发空 tools 数组。
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        try:
            data = self._post(payload)
        except TransNoteError as e:
            text = str(e).lower()
            if "tool" in text or "function" in text:
                raise ToolsUnsupported(str(e)) from e
            raise
        self._charge(data)
        choice = (data.get("choices") or [{}])[0]
        if str(choice.get("finish_reason") or "") == "length" and max_tokens < _MAX_TOKENS_CEILING:
            # 工具调用/收尾 JSON 被截断时，自动放大一次预算再试，和
            # chat_markdown/chat_vision 的行为保持一致。
            payload["max_tokens"] = min(_MAX_TOKENS_CEILING, max_tokens * 2)
            data = self._post(payload)
            self._charge(data)
            choice = (data.get("choices") or [{}])[0]
        return ToolReply(
            message=choice.get("message") or {},
            finish_reason=str(choice.get("finish_reason") or ""),
        )

    @staticmethod
    def _extract_json(text: str) -> dict:
        t = _FENCE.sub("", text.strip()).strip()
        start = t.find("{")
        if start < 0:
            raise ValueError("输出里没有 JSON 对象")
        # raw_decode 只吃第一个完整对象，后面即使有解释文字/第二个 JSON 也不影响。
        obj, _end = json.JSONDecoder().raw_decode(t, start)
        if not isinstance(obj, dict):
            raise ValueError("JSON 顶层不是对象")
        return obj

    def chat_json(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 3000,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict:
        """返回解析后的 JSON。解析失败会自动请求模型"只输出 JSON"。"""
        payload = {
            "model": model or self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

        data = self._post(payload)
        self._charge(data)
        msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
        content = msg.get("content") or ""
        if not content and msg.get("reasoning_content") and payload["max_tokens"] < _MAX_TOKENS_CEILING:
            payload["max_tokens"] = min(_MAX_TOKENS_CEILING, payload["max_tokens"] * 3)
            data = self._post(payload)
            self._charge(data)
            msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
            content = msg.get("content") or ""
        try:
            return self._extract_json(content)
        except (ValueError, json.JSONDecodeError):
            pass

        # 输出被截断（或几乎为空）时，多半是思考占了预算：直接加预算重来一次，
        # 比让模型"修 JSON"更有效——它压根没写完。
        if (self._truncated(data) or len(content) < 120) and payload["max_tokens"] < _MAX_TOKENS_CEILING:
            payload["max_tokens"] = min(_MAX_TOKENS_CEILING, payload["max_tokens"] * 3)
            data = self._post(payload)
            self._charge(data)
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            try:
                return self._extract_json(content)
            except (ValueError, json.JSONDecodeError):
                pass

        # 一次修复尝试：把上一次的原文丢回去，明确要求纯 JSON
        payload["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "assistant", "content": content[:2000]},
            {"role": "user", "content": "上面的输出不是合法 JSON。请重新输出，只给 JSON 对象，不要任何解释和代码块标记。"},
        ]
        data = self._post(payload)
        self._charge(data)
        msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
        content = msg.get("content") or ""
        try:
            return self._extract_json(content)
        except (ValueError, json.JSONDecodeError) as e:
            hint = "（只有思考过程，没有正文）" if msg.get("reasoning_content") else ""
            raise FatalError(
                ErrorCode.LLM_SCHEMA_INVALID, f"模型两次都没给出合法 JSON{hint}：{content[:120]}"
            ) from e

    def chat_markdown(
        self, system: str, user: str, *, max_tokens: int = 4000, model: str | None = None
    ) -> str:
        """要一段纯文本（Markdown）。不走 JSON 模式，也不做解析。"""
        payload = {
            "model": model or self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
            "max_tokens": max_tokens,
        }
        data = self._post(payload)
        self._charge(data)
        msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
        content = _unwrap_outer_fence(msg.get("content") or "")

        # 思考型模型（如 deepseek-flash 直接调用）可能把预算全花在思维链上，
        # 正文为空。这时自动放大预算重试一次，而不是让上层降级成抽取式。
        need_more = (not content and msg.get("reasoning_content")) or (
            content and self._truncated(data)
        )
        if need_more and payload["max_tokens"] < _MAX_TOKENS_CEILING:
            payload["max_tokens"] = min(_MAX_TOKENS_CEILING, payload["max_tokens"] * 3)
            data = self._post(payload)
            self._charge(data)
            msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
            content = _unwrap_outer_fence(msg.get("content") or "")

        if not content:
            raise FatalError(ErrorCode.LLM_FAILED, "模型返回空内容")
        return content

    def chat_vision(
        self,
        system: str,
        user: str,
        image_paths: list,
        *,
        max_tokens: int = 4000,
        model: str | None = None,
    ) -> str:
        """图文输入：把本地图片转成 data URL，连同文字一起发给模型。

        默认给 4000：思考型模型会先用掉约 2000 token 推理，给 1200 会只返回空正文。
        """
        from pathlib import Path

        parts: list[dict] = [{"type": "text", "text": user}]
        for raw in image_paths:
            path = Path(raw)
            if not path.is_file():
                continue
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
            )
        if len(parts) == 1:
            raise FatalError(ErrorCode.LLM_FAILED, "没有可用的图片")
        payload = {
            "model": model or self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": parts},
            ],
            "temperature": self.temperature,
            "max_tokens": max_tokens,
        }
        # 视觉只做 OCR。默认不传该字段；只有显式配置 vision_reasoning_effort
        # 时才下发，避免文本侧的 high/medium 把视觉也拖进思考模式。
        if self.vision_reasoning_effort:
            payload["reasoning_effort"] = self.vision_reasoning_effort
        data = self._post(payload)
        self._charge(data)
        msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
        content = _unwrap_outer_fence(msg.get("content") or "")
        if not content or (content and self._truncated(data)):
            # 空正文不一定带 reasoning_content（服务端可能只返回 finish_reason），
            # 也要用更大的预算重试一次；否则整帧只能留下图片、丢掉画面文字。
            payload["max_tokens"] = min(_MAX_TOKENS_CEILING, max_tokens * 2)
            data = self._post(payload)
            self._charge(data)
            msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
            content = _unwrap_outer_fence(msg.get("content") or "")
        if not content:
            raise FatalError(ErrorCode.LLM_FAILED, "视觉模型返回空内容")
        return content

    @staticmethod
    def _truncated(data: dict) -> bool:
        """输出是否被 max_tokens 截断。思考型模型很容易把预算烧在思维链上。"""
        choice = (data.get("choices") or [{}])[0] or {}
        return choice.get("finish_reason") == "length"

    def _charge(self, data: dict) -> None:
        u = data.get("usage") or {}
        self.usage.calls += 1
        self.usage.prompt_tokens += int(u.get("prompt_tokens") or 0)
        self.usage.completion_tokens += int(u.get("completion_tokens") or 0)


def build_client(cfg, *, session_id: str | None = None) -> LlmClient | None:
    """有 key 就建客户端，没有就返回 None（上层走抽取式）。

    `session_id` 建议按单集传入（如 `transnote-<bvid>-<cid>`）：OpenCode Go
    要求稳定的 `x-opencode-session`，同一集复用还能吃到 prompt 缓存。
    """
    key = cfg.api_key
    if not key:
        return None
    return LlmClient(
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=key,
        timeout_s=cfg.timeout_s,
        temperature=cfg.temperature,
        reasoning_effort=getattr(cfg, "reasoning_effort", None),
        vision_reasoning_effort=getattr(cfg, "vision_reasoning_effort", None),
        session_id=session_id,
    )
