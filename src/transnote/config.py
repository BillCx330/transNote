"""配置加载：config.yaml + 环境变量覆盖。

原则：
1. 敏感信息（Cookie 文件、API Key）只存路径或环境变量名，绝不写进配置文件。
2. 所有相对路径都相对 config.yaml 所在目录解析，而不是 cwd——这样从任何目录启动行为一致。
3. 配置对象不可变（frozen），运行期改动必须走显式重建，避免"改了没生效"的幽灵问题。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_CONFIG_PATHS = (Path("config.yaml"), Path("config.yml"))

# 曾经写在配置里、但从来没有（或不该有）消费点的字段。
# 加载时静默丢弃，而不是让 extra="forbid" 把整份配置判死——用户升级后
# 应该"少一个不起作用的开关"，不该"启动失败"。见 docs/10-review-fix-plan.md P1-1。
_LEGACY_KEYS: dict[str, tuple[str, ...]] = {
    "app": ("log_level", "debug_dump"),
    "segment": ("window_ms",),
    "llm": ("provider", "max_concurrency", "max_review_rounds", "quality_threshold"),
    "source": (),
    "frames": ("max_per_course", "triggers"),
}

WEB_SETTINGS_FILE = "web_settings.yaml"


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for key, value in extra.items():
        current = out.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            out[key] = _deep_merge(current, value)
        else:
            out[key] = value
    return out


def _apply_web_settings(raw: dict, cfg_path: Path) -> dict:
    """把网页保存的全局设置叠加到 config.yaml 上。

    单独存 `data/web_settings.yaml`，不改 config.yaml 的注释和排版；
    CLI 和网页都走同一个 Config.load，所以保存后两边行为一致。
    """
    app = raw.get("app") if isinstance(raw.get("app"), dict) else {}
    data_dir = Path(str(app.get("data_dir") or "data"))
    if not data_dir.is_absolute():
        data_dir = cfg_path.parent / data_dir
    path = data_dir / WEB_SETTINGS_FILE
    if not path.is_file():
        return raw
    try:
        extra = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{path} 不是合法 YAML：{e}") from e
    if not isinstance(extra, dict):
        raise ValueError(f"{path} 顶层必须是映射（dict）")
    # 不允许网页改写数据目录：否则覆盖文件自己的位置都会变。
    extra.pop("app", None)
    return _deep_merge(raw, extra)


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AppConfig(_Section):
    data_dir: Path = Path("./data")
    host: str = "127.0.0.1"
    allow_lan: bool = False
    port: int = 8765

    @model_validator(mode="after")
    def _guard_bind(self) -> "AppConfig":
        if self.host not in {"127.0.0.1", "localhost", "::1"} and not self.allow_lan:
            raise ValueError(
                f"host={self.host} 会暴露到局域网。本工具无鉴权，确认风险后请显式设置 allow_lan: true"
            )
        return self


class CookieConfig(_Section):
    mode: Literal["file", "browser", "none"] = "file"
    file: Path = Path("./secrets/cookies.txt")
    browser: str = "chrome"  # 预留：browser 模式尚未实现，配置会直接报错

    @model_validator(mode="after")
    def _reject_unimplemented_browser(self) -> "CookieConfig":
        if self.mode == "browser":
            raise ValueError(
                "cookie.mode=browser 尚未实现。请用网页右上角「设置」粘贴 Cookie"
                "（会写入 secrets/cookies.txt），或导出 cookies.txt 后设 mode=file"
            )
        return self


class RateLimitConfig(_Section):
    min_interval_ms: int = 1500
    bucket_size: int = 3


class RetryConfig(_Section):
    max_attempts: int = Field(default=3, ge=1)
    backoff_ms: list[int] = Field(default_factory=lambda: [5000, 15000, 60000])

    @model_validator(mode="after")
    def _guard_backoff(self) -> "RetryConfig":
        if not self.backoff_ms:
            raise ValueError("retry.backoff_ms 不能为空，至少要有一档退避时间")
        return self


class SourceConfig(_Section):
    provider: Literal["ytdlp", "manual"] = "ytdlp"
    prefer_lang: list[str] = Field(
        default_factory=lambda: ["zh-CN", "zh-Hans", "zh", "ai-zh"]
    )
    asr_fallback: bool = True
    proxy: str | None = None
    # 媒体下载使用的代理。None = 直连，且会清掉环境变量里的全局代理。
    # API 请求仍走系统代理（urllib 默认行为），只有 ffmpeg 拉流受这个开关控制——
    # 全局代理经常让 CDN 返回 5XX，而 API 一切正常，很难排查。
    cookie: CookieConfig = Field(default_factory=CookieConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)


class VadConfig(_Section):
    enabled: bool = True
    max_segment_ms: int = Field(default=30_000, ge=1_000)
    """单段语音最长毫秒数。超过就切开，避免一段吃满解码窗口。"""


class AsrConfig(_Section):
    provider: Literal["faster-whisper", "funasr"] = "faster-whisper"
    device: Literal["auto", "cpu", "cuda"] = "auto"
    language: str = "zh"
    keep_audio: bool = True
    initial_prompt: str | None = None
    # 术语表来源：off=不用；title=课程/分集标题；subtitle=从已有字幕提取；
    # title+subtitle=两者合并（默认）。热词最终传给 faster-whisper 的 hotwords。
    glossary_mode: Literal["off", "title", "subtitle", "title+subtitle"] = "title+subtitle"
    # 提示词能引导 Whisper 输出简体，但实测在 tiny 上会把内容带偏
    # （"真正八年"→"37年"），且解码耗时翻倍。默认关闭，
    # 繁简统一交给 normalize 里的 opencc 兜底——那个是确定性的。
    # 转写成功后是否保留 wav。200P × 40MB ≈ 8GB；关掉能省空间，
    # 转写成功后是否保留 wav。200P × 40MB ≈ 8GB；关掉能省空间，
    # 但换更大的模型重跑时要重新下载音频（流水线会自动重采，不会报错）。
    vad: VadConfig = Field(default_factory=VadConfig)
    # 模型与量化精度不在配置里写死，由 quality 档位决定（见 quality.py）。
    # 需要单点微调时用 quality.overrides.asr_model。

    @model_validator(mode="after")
    def _reject_unavailable_provider(self) -> "AsrConfig":
        if self.provider == "funasr":
            raise ValueError(
                "FunASR 引擎尚未接入；请把 asr.provider 改为 faster-whisper"
            )
        return self


class NormalizeConfig(_Section):
    rule_version: int = 4
    drop_noise: bool = True
    t2s: bool = True


class SegmentConfig(_Section):
    min_sections: int = 2
    """官方章节少于这个数就当没有章节。切分窗口由质量档位决定，不在这里重复配置。"""


class QualityConfig(_Section):
    """质量档位。profile 是主开关，overrides 用于单点微调。"""

    profile: str = "balanced"
    overrides: dict[str, Any] = Field(default_factory=dict)


class RenderConfig(_Section):
    export_dir: Path | None = Path("./notes")  # 额外导出一份到好找的目录
    timestamps: bool = False       # 笔记正文不标时间（要点里的跳转链接）
    # 标题前的 emoji：纯装饰，不少人不要。关掉后写作提示词、审校、质检一起改口径。
    emoji_headings: bool = True
    include_raw_subtitle: bool = False  # 是否在末尾附折叠的原始转写
    # 截图相关：两者独立。关掉 inline_frames 后写作工具只返回画面文字；
    # 关掉 frame_appendix 后文末不再附「画面摘录」。
    frame_appendix: bool = True
    inline_frames: bool = True
    link_style: Literal["markdown", "wiki"] = "markdown"
    # markdown = 普通链接，任何编辑器都能点；wiki = Obsidian 双链 [[文件名|显示名]]
    template: str = "note.md.j2"


class LlmPreset(_Section):
    """一套可切换的大模型接入配置。

    只放供应商相关的字段：地址、模型、密钥位置、超时、思考强度。
    提示词版本、分段长度这些与供应商无关的项留在 LlmConfig 顶层。
    """

    label: str = ""
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-flash"
    vision_model: str = "deepseek-flash"
    api_key_env: str = "TRANSNOTE_LLM_KEY"
    api_key_file: Path | None = Path("./secrets/llm_key.txt")
    timeout_s: int = 120
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    # 视觉 OCR 独立开关：默认不跟随文本侧自动推断，避免编程/数学课
    # 被 course_profile 注入 high 后，视觉也被迫进入思考模式。
    vision_reasoning_effort: Literal["low", "medium", "high"] | None = None


class LlmConfig(_Section):
    enabled: bool = True
    # 单套接入的扁平字段：老配置继续可用；active_preset 有值时由 preset 覆盖。
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-flash"
    api_key_env: str = "TRANSNOTE_LLM_KEY"
    api_key_file: Path | None = Path("./secrets/llm_key.txt")
    vision_model: str = "deepseek-flash"  # 需支持图片输入；无独立 Key 时复用 llm 的
    temperature: float = 0.3
    # 思考强度（实测 DeepSeek 接受：high 的思考量约为 low 的 3.5 倍）。None = 服务端默认。
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    vision_reasoning_effort: Literal["low", "medium", "high"] | None = None
    timeout_s: int = 120
    max_transcript_chars: int = 40000  # 超过这个长度才分段撰写
    prompt_version: int = 40
    # 写作阶段允许模型调工具（回看转写 / 补看一眼画面）。关掉就退回单次调用。
    write_tools: bool = True
    # 两套供应商配置，切换时只覆盖上面的扁平字段，不复制整份 config.yaml。
    active_preset: str | None = None
    presets: dict[str, LlmPreset] = Field(default_factory=dict)

    @property
    def api_key(self) -> str | None:
        """环境变量优先，其次本地密钥文件。两者都没有就返回 None（走抽取式兜底）。"""
        key = os.environ.get(self.api_key_env)
        if key and key.strip():
            return key.strip()
        if self.api_key_file and Path(self.api_key_file).is_file():
            text = Path(self.api_key_file).read_text(encoding="utf-8").strip()
            return text or None
        return None


class FramesConfig(_Section):
    # 默认开启：截图能让公式/代码/关系图真正进笔记；不需要时在网页取消勾选。
    enabled: bool = True
    # agent：模型自己决定看哪一帧（工具循环）；keywords：旧的固定词表。
    # 模型不支持 tool calling 或调用失败时，agent 会自动退回 keywords。
    mode: Literal["agent", "keywords"] = "agent"
    max_per_episode: int = Field(default=30, ge=1, le=60)  # 同时是 agent 的取帧预算
    agent_max_steps: int = Field(default=16, ge=1, le=24)  # 循环轮数上限
    vision_max_tokens: int = 5000  # 思考型模型会先烧推理 token，给小了正文为空
    # 视觉转文字的并发数。截图仍串行（ffmpeg/视频流），只并发慢的视觉请求；
    # 默认 2 路，接口限流严格时可降到 1。
    vision_concurrency: int = Field(default=2, ge=1, le=4)
    min_gap_ms: int = 2500
    width: int = 1280
    jpeg_quality: int = 3


class FactcheckConfig(_Section):
    """事实核查层。

    默认关闭，配置文件和网页任务可开启；测试/库调用不自动联网。
    """

    enabled: bool = False
    max_claims: int = Field(default=60, ge=1, le=120)


class Config(_Section):
    app: AppConfig = Field(default_factory=AppConfig)
    source: SourceConfig = Field(default_factory=SourceConfig)
    asr: AsrConfig = Field(default_factory=AsrConfig)
    quality: QualityConfig = Field(default_factory=QualityConfig)
    normalize: NormalizeConfig = Field(default_factory=NormalizeConfig)
    segment: SegmentConfig = Field(default_factory=SegmentConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    frames: FramesConfig = Field(default_factory=FramesConfig)
    factcheck: FactcheckConfig = Field(default_factory=FactcheckConfig)

    # 运行期来源标记：本次任务套用了哪个课程类型预设（不写进 config.yaml）。
    course_profile: str = ""
    base_dir: Path = Field(default=Path("."), exclude=True)

    @classmethod
    def load(cls, path: Path | str | None = None) -> "Config":
        cfg_path = _resolve_config_path(path)
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{cfg_path} 顶层必须是映射（dict），实际是 {type(raw).__name__}")

        raw = _apply_web_settings(raw, cfg_path)
        # 网页保存的 web_settings.yaml 也可能带旧键；必须在合并之后再清，
        # 否则老配置会以 extra_forbidden 直接启动失败。
        for section, drop in _LEGACY_KEYS.items():
            block = raw.get(section)
            if isinstance(block, dict):
                for key in drop:
                    block.pop(key, None)
        rate_limit = ((raw.get("source") or {}).get("rate_limit"))
        if isinstance(rate_limit, dict):
            rate_limit.pop("max_concurrency", None)
        cfg = cls(**raw, base_dir=cfg_path.parent.resolve())
        cfg = cfg.with_llm_preset(cfg.llm.active_preset)
        cfg = cfg.with_absolute_paths()
        _ = cfg.quality_spec  # 提前校验档位名/覆盖字段，启动即报错而不是跑到一半
        return cfg

    def with_llm_preset(self, name: str | None) -> "Config":
        """切换到指定 LLM preset。显式覆盖由调用方在此之后叠加。"""
        if not name:
            return self
        preset = self.llm.presets.get(name)
        if preset is None:
            options = "、".join(sorted(self.llm.presets)) or "（未配置）"
            raise ValueError(f"llm.active_preset={name!r} 不存在；可选：{options}")
        llm = self.llm.model_copy(
            update={
                "active_preset": name,
                "base_url": preset.base_url,
                "model": preset.model,
                "vision_model": preset.vision_model,
                "api_key_env": preset.api_key_env,
                "api_key_file": preset.api_key_file,
                "timeout_s": preset.timeout_s,
                "reasoning_effort": preset.reasoning_effort,
                "vision_reasoning_effort": preset.vision_reasoning_effort,
            }
        )
        return self.model_copy(update={"llm": llm})

    def with_absolute_paths(self) -> "Config":
        """把相对路径按配置文件目录展开。"""
        data = self.model_dump()
        data["app"]["data_dir"] = str(self._abspath(self.app.data_dir))
        data["source"]["cookie"]["file"] = str(self._abspath(self.source.cookie.file))
        if self.render.export_dir:
            data["render"]["export_dir"] = str(self._abspath(self.render.export_dir))
        if self.llm.api_key_file:
            data["llm"]["api_key_file"] = str(self._abspath(self.llm.api_key_file))
        # preset 里的密钥路径也要展开：否则在网页上切换到第二套时会拿到相对路径，
        # 从别的目录启动就读不到文件。
        for preset in (data.get("llm", {}).get("presets") or {}).values():
            key_file = preset.get("api_key_file")
            if key_file:
                preset["api_key_file"] = str(self._abspath(Path(key_file)))
        data["base_dir"] = str(self.base_dir)
        return Config(**data)

    def _abspath(self, p: Path) -> Path:
        return p if p.is_absolute() else (self.base_dir / p).resolve()

    @property
    def data_dir(self) -> Path:
        return self.app.data_dir

    @property
    def quality_spec(self):
        """解析后的质量档位。profile + overrides 合并的结果。

        自定义档位存放在 data/custom_tier.json，因此要把数据目录传进去。
        """
        from .quality import resolve_profile

        return resolve_profile(self.quality.profile, self.quality.overrides, self.data_dir)

    def stage_fingerprint(self) -> dict[str, dict]:
        """每个阶段只纳入真正影响它的配置，避免改无关项触发全量重跑。"""
        from .enrich.segment import RULE_VERSION as SEGMENT_RULES

        spec = self.quality_spec
        return {
            "acquire": {
                "prefer_lang": self.source.prefer_lang,
                "asr_fallback": self.source.asr_fallback,
                "fill_gaps": spec.fill_gaps,
            },
            "transcribe": {
                "engine": self.asr.provider,
                "language": self.asr.language,
                "model": spec.asr_model,
                "compute_type": "int8",
                "vad_enabled": self.asr.vad.enabled,
                "vad_max_ms": self.asr.vad.max_segment_ms,
                "initial_prompt": self.asr.initial_prompt,
                "glossary_mode": self.asr.glossary_mode,
            },
            "normalize": {
                "rules": self.normalize.rule_version,
                "t2s": self.normalize.t2s,
                "drop_noise": self.normalize.drop_noise,
            },
            "segment": {
                "window_ms": spec.window_ms,
                "min_sections": self.segment.min_sections,
                "rules": SEGMENT_RULES,
            },
            "render": {
                "template": self.render.template,
                "include_raw": self.render.include_raw_subtitle,
                "timestamps": self.render.timestamps,
                "link_style": self.render.link_style,
                "frame_appendix": self.render.frame_appendix,
                "inline_frames": self.render.inline_frames,
            },
            "frames": {
                "enabled": self.frames.enabled,
                "mode": self.frames.mode,
                "max": self.frames.max_per_episode,
                "agent_steps": self.frames.agent_max_steps,
                "min_gap_ms": self.frames.min_gap_ms,
                "width": self.frames.width,
                "quality": self.frames.jpeg_quality,
                "vision_model": self.llm.vision_model,
                "vision_base_url": self.llm.base_url,
                "vision_max_tokens": self.frames.vision_max_tokens,
                "vision_reasoning_effort": self.llm.vision_reasoning_effort,
                # agent 的取帧提示词/工具变了就重选帧；并发数不影响产物，不进来。
                "agent_version": 5,
            },
            "outline": {
                "enabled": self.llm.enabled,
                "preset": self.llm.active_preset or "",
                "base_url": self.llm.base_url,
                "model": self.llm.model,
                "prompt_version": self.llm.prompt_version,
                "reasoning_effort": self.llm.reasoning_effort,
                "temperature": self.llm.temperature,
                "max_transcript_chars": self.llm.max_transcript_chars,
                "course_profile": self.course_profile,
                "glossary": self.asr.initial_prompt or "",
            },
            "summarize": {
                "enabled": self.llm.enabled,
                "preset": self.llm.active_preset or "",
                "base_url": self.llm.base_url,
                "model": self.llm.model,
                # 正文会引用画面文字，开关/模式变了要重写
                "frames": [self.frames.enabled, self.frames.mode],
                "prompt_version": self.llm.prompt_version,
                "write_tools": self.llm.write_tools,
                "emoji": self.render.emoji_headings,
                "reasoning_effort": self.llm.reasoning_effort,
                "temperature": self.llm.temperature,
                "max_transcript_chars": self.llm.max_transcript_chars,
                "review_rounds": spec.review_rounds,
                "review_threshold": spec.review_threshold,
                # 内联截图会改变写作工具返回值和提示词。
                "inline_frames": self.render.inline_frames,
                # 事实核查会改写正文/增加审计，开启或换策略都必须重算。
                "factcheck": [self.factcheck.enabled, self.factcheck.max_claims],
                # 术语表现在会进规划/写作提示词，不再只影响 ASR；
                # 改了统一用语必须重写笔记。
                "glossary": self.asr.initial_prompt or "",
            },
        }


def config_path(path: Path | str | None = None) -> Path:
    """解析后的配置文件路径。

    读配置的人常常需要按 (mtime, size) 做缓存，所以把"路径怎么找"暴露出来，
    而不是让每个调用方自己猜默认文件名。
    """
    return _resolve_config_path(path)


def _resolve_config_path(path: Path | str | None) -> Path:
    if path is not None:
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"配置文件不存在：{p}")
        return p

    env_path = os.environ.get("TRANSNOTE_CONFIG")
    if env_path:
        p = Path(env_path)
        if not p.is_file():
            raise FileNotFoundError(f"TRANSNOTE_CONFIG 指向的文件不存在：{p}")
        return p

    for candidate in DEFAULT_CONFIG_PATHS:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "找不到 config.yaml。请先复制 config.example.yaml 为 config.yaml，或设置 TRANSNOTE_CONFIG。"
    )
