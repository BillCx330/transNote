"""统一错误码与异常。

设计要点：
- 错误码是**给用户看的分类**，不是给日志看的。每个码对应一句人话。
- `retryable` 决定是否重试。付费内容重试 5 次既浪费又难看，必须区分。
"""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    # 采集
    UNAVAILABLE = "UNAVAILABLE"
    PAID_CONTENT = "PAID_CONTENT"
    OGV_CONTENT = "OGV_CONTENT"
    MEMBER_ONLY = "MEMBER_ONLY"
    FORBIDDEN = "FORBIDDEN"
    RATE_LIMITED = "RATE_LIMITED"
    NETWORK = "NETWORK"
    SOURCE_ERROR = "SOURCE_ERROR"
    # 字幕
    NO_SUBTITLE = "NO_SUBTITLE"
    SUBTITLE_INCOMPLETE = "SUBTITLE_INCOMPLETE"
    SUBTITLE_INVALID = "SUBTITLE_INVALID"
    # 转写
    ASR_UNAVAILABLE = "ASR_UNAVAILABLE"
    ASR_FAILED = "ASR_FAILED"
    # 队列
    AUTH_REQUIRED = "AUTH_REQUIRED"
    TIMEOUT = "TIMEOUT"
    # 摘要
    LLM_UNAVAILABLE = "LLM_UNAVAILABLE"
    LLM_FAILED = "LLM_FAILED"
    LLM_SCHEMA_INVALID = "LLM_SCHEMA_INVALID"
    # 环境
    FFMPEG_MISSING = "FFMPEG_MISSING"
    COOKIE_MISSING = "COOKIE_MISSING"
    CONFIG_INVALID = "CONFIG_INVALID"
    INTERNAL = "INTERNAL"


MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.UNAVAILABLE: "稿件不存在或已被删除",
    ErrorCode.PAID_CONTENT: "该内容属于付费课程，本工具不支持",
    ErrorCode.OGV_CONTENT: "该内容属于番剧/影视区，本工具不支持",
    ErrorCode.MEMBER_ONLY: "该内容需要大会员权限，本工具不支持",
    ErrorCode.FORBIDDEN: "无权访问该内容",
    ErrorCode.RATE_LIMITED: "触发访问频率限制，请稍后重试",
    ErrorCode.NETWORK: "网络请求失败",
    ErrorCode.SOURCE_ERROR: "采集失败（接口返回异常）",
    ErrorCode.NO_SUBTITLE: "该视频没有可用字幕",
    ErrorCode.SUBTITLE_INCOMPLETE: "字幕覆盖不完整",
    ErrorCode.SUBTITLE_INVALID: "字幕内容无效",
    ErrorCode.ASR_UNAVAILABLE: "转写引擎不可用（未安装或模型缺失）",
    ErrorCode.ASR_FAILED: "转写失败",
    ErrorCode.AUTH_REQUIRED: "登录态失效，需要更新 Cookie",
    ErrorCode.TIMEOUT: "单集处理超时，已跳过以免阻塞队列",
    ErrorCode.LLM_UNAVAILABLE: "未配置大模型 API Key，已改用抽取式摘要",
    ErrorCode.LLM_FAILED: "大模型调用失败",
    ErrorCode.LLM_SCHEMA_INVALID: "大模型输出不符合预期结构",
    ErrorCode.FFMPEG_MISSING: "找不到 ffmpeg，请先安装并加入 PATH",
    ErrorCode.COOKIE_MISSING: "未配置登录 Cookie，多数视频将拿不到字幕",
    ErrorCode.CONFIG_INVALID: "配置有误",
    ErrorCode.INTERNAL: "内部错误",
}

# 重试策略：只有这些码值得再试一次
RETRYABLE: frozenset[ErrorCode] = frozenset(
    {ErrorCode.NETWORK, ErrorCode.RATE_LIMITED, ErrorCode.SOURCE_ERROR, ErrorCode.ASR_FAILED}
)

# 需要人工介入的错误：重试多少次都不会好，必须停下整个队列提示用户
AUTH_ERRORS: frozenset[ErrorCode] = frozenset({ErrorCode.AUTH_REQUIRED, ErrorCode.COOKIE_MISSING})

HINTS: dict[ErrorCode, str] = {
    ErrorCode.AUTH_REQUIRED: "更新 secrets/cookies.txt 后重跑；队列已暂停，避免 185 集全部失败",
    ErrorCode.COOKIE_MISSING: (
        "在浏览器登录 B 站后导出 cookie 到 secrets/cookies.txt，或改用 --subtitle-file 手动导入"
    ),
    ErrorCode.FFMPEG_MISSING: "Windows: winget install Gyan.FFmpeg；macOS: brew install ffmpeg",
    ErrorCode.NO_SUBTITLE: "可开启 asr_fallback 用音频转写，或用 --subtitle-file 提供字幕",
    ErrorCode.ASR_UNAVAILABLE: "安装可选依赖：pip install -e '.[asr-whisper]'",
    ErrorCode.PAID_CONTENT: "本工具只处理公开投稿，不做权限提升",
    ErrorCode.RATE_LIMITED: "增大 source.rate_limit.min_interval_ms，或减小 source.rate_limit.bucket_size",
    # 下面这些是"界面异常提示"要用的人话：光有错误码，用户不知道该动哪里
    ErrorCode.NETWORK: "已自动重试仍失败：检查网络；媒体下载不走系统代理（source.proxy 为 null 即直连）",
    ErrorCode.SOURCE_ERROR: "接口或媒体流异常：稍后重试；反复失败可先用 --p 单独跑这一集确认",
    ErrorCode.TIMEOUT: "单阶段超过自动超时：用 --timeout 调大，或用 --from-stage 从该阶段续跑",
    ErrorCode.ASR_FAILED: "可换更小的档位（草稿/速览）或 asr.device=cpu 后再试",
    ErrorCode.LLM_FAILED: "模型服务异常：检查 Key 余额/网络；也可勾选「不用大模型」先出抽取式笔记",
    ErrorCode.UNAVAILABLE: "稿件不可用：可能已删除、设为私密或仅限特定用户",
    ErrorCode.FORBIDDEN: "无权限访问：确认不是付费课程/大会员内容，并检查 Cookie 是否失效",
}


class TransNoteError(Exception):
    code: ErrorCode = ErrorCode.INTERNAL
    retryable: bool = False

    def __init__(
        self,
        code: ErrorCode | None = None,
        message: str | None = None,
        *,
        retryable: bool | None = None,
        hint: str | None = None,
    ) -> None:
        self.code = code or type(self).code
        self.message = message or MESSAGES.get(self.code, str(self.code))
        if retryable is not None:
            self.retryable = retryable
        elif code is not None and type(self) is TransNoteError:
            # 直接抛 TransNoteError(code=...) 时，由错误码决定
            self.retryable = code in RETRYABLE
        else:
            # FatalError / RetryableError 的子类语义优先。
            # 以前这里是 `type(self).retryable or code in RETRYABLE`，导致
            # FatalError(NETWORK) 被静默改成"可重试"——显式标了 fatal 却没生效。
            self.retryable = type(self).retryable
        self.hint = hint if hint is not None else HINTS.get(self.code)
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"

    def user_text(self) -> str:
        s = f"{self.message}（{self.code}）"
        if self.hint:
            s += f"\n  → {self.hint}"
        return s


class FatalError(TransNoteError):
    retryable = False


class RetryableError(TransNoteError):
    retryable = True
