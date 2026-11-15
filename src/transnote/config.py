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


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AppConfig(_Section):
    data_dir: Path = Path("./data")
    host: str = "127.0.0.1"
    allow_lan: bool = False
    port: int = 8765
    log_level: str = "INFO"
    debug_dump: bool = False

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
    max_concurrency: int = 2
    min_interval_ms: int = 1500
    bucket_size: int = 3


class RetryConfig(_Section):
    max_attempts: int = 3
    backoff_ms: list[int] = Field(default_factory=lambda: [5000, 15000, 60000])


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
    max_segment_ms: int = 30_000


class AsrConfig(_Section):
    provider: Literal["faster-whisper", "funasr"] = "faster-whisper"
    device: Literal["auto", "cpu", "cuda"] = "auto"
    language: str = "zh"
    keep_audio: bool = True
    initial_prompt: str | None = None
    # 提示词能引导 Whisper 输出简体，但实测在 tiny 上会把内容带偏
    # （"真正八年"→"37年"），且解码耗时翻倍。默认关闭，
    # 繁简统一交给 normalize 里的 opencc 兜底——那个是确定性的。
    # 转写成功后是否保留 wav。200P × 40MB ≈ 8GB；关掉能省空间，
    # 但换更大的模型重跑时要重新下载音频（流水线会自动重采，不会报错）。
    vad: VadConfig = Field(default_factory=VadConfig)
    # 模型与量化精度不在配置里写死，由 quality 档位决定（见 quality.py）。
    # 需要单点微调时用 quality.overrides.asr_model。


class NormalizeConfig(_Section):
    rule_version: int = 4
    drop_noise: bool = True
    t2s: bool = True


class SegmentConfig(_Section):
    window_ms: int = 600_000
    min_sections: int = 2


class QualityConfig(_Section):
    """质量档位。profile 是主开关，overrides 用于单点微调。"""

    profile: str = "balanced"
    overrides: dict[str, Any] = Field(default_factory=dict)


class RenderConfig(_Section):
    export_dir: Path | None = Path("./notes")  # 额外导出一份到好找的目录
    timestamps: bool = False       # 笔记正文不标时间（要点里的跳转链接）
    include_raw_subtitle: bool = False  # 是否在末尾附折叠的原始转写
    link_style: Literal["markdown", "wiki"] = "markdown"
    # markdown = 普通链接，任何编辑器都能点；wiki = Obsidian 双链 [[文件名|显示名]]
    template: str = "note.md.j2"


class LlmConfig(_Section):
    enabled: bool = True
    provider: str = "openai-compatible"
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-flash"
    api_key_env: str = "TRANSNOTE_LLM_KEY"
    api_key_file: Path | None = Path("./secrets/llm_key.txt")
    vision_model: str = "deepseek-flash"  # 需支持图片输入；无独立 Key 时复用 llm 的
    max_concurrency: int = 4
    temperature: float = 0.3
    timeout_s: int = 120
    max_transcript_chars: int = 40000  # 超过这个长度才分段撰写
    prompt_version: int = 22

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


class FrameTriggers(_Section):
    low_confidence: float = 0.55
    semantic_self_sufficiency: bool = True


class FramesConfig(_Section):
    enabled: bool = False
    max_per_episode: int = 6
    vision_max_tokens: int = 5000  # 思考型模型会先烧推理 token，给小了正文为空
    max_per_course: int = 30
    min_gap_ms: int = 8000
    width: int = 800
    jpeg_quality: int = 3
    triggers: FrameTriggers = Field(default_factory=FrameTriggers)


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

    base_dir: Path = Field(default=Path("."), exclude=True)

    @classmethod
    def load(cls, path: Path | str | None = None) -> "Config":
        cfg_path = _resolve_config_path(path)
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{cfg_path} 顶层必须是映射（dict），实际是 {type(raw).__name__}")

        # 旧配置把审校参数放在 llm 下；现在由质量档位统一管理。
        # 静默丢弃（而不是报 extra_forbidden），避免升级后配置直接不可用。
        llm_raw = raw.get("llm")
        if isinstance(llm_raw, dict):
            for legacy in ("max_review_rounds", "quality_threshold"):
                llm_raw.pop(legacy, None)

        cfg = cls(**raw, base_dir=cfg_path.parent.resolve())
        cfg = cfg.with_absolute_paths()
        _ = cfg.quality_spec  # 提前校验档位名/覆盖字段，启动即报错而不是跑到一半
        return cfg

    def with_absolute_paths(self) -> "Config":
        """把相对路径按配置文件目录展开。"""
        data = self.model_dump()
        data["app"]["data_dir"] = str(self._abspath(self.app.data_dir))
        data["source"]["cookie"]["file"] = str(self._abspath(self.source.cookie.file))
        if self.render.export_dir:
            data["render"]["export_dir"] = str(self._abspath(self.render.export_dir))
        if self.llm.api_key_file:
            data["llm"]["api_key_file"] = str(self._abspath(self.llm.api_key_file))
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
            },
            "normalize": {"rules": self.normalize.rule_version, "t2s": self.normalize.t2s},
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
            },
            "frames": {
                "enabled": self.frames.enabled,
                "max": self.frames.max_per_episode,
                "min_gap_ms": self.frames.min_gap_ms,
                "width": self.frames.width,
                "quality": self.frames.jpeg_quality,
                "vision_model": self.llm.vision_model,
                "vision_max_tokens": self.frames.vision_max_tokens,
            },
            "summarize": {
                "enabled": self.llm.enabled,
                "model": self.llm.model,
                "prompt_version": self.llm.prompt_version,
                "max_transcript_chars": self.llm.max_transcript_chars,
                "review_rounds": spec.review_rounds,
                "review_threshold": spec.review_threshold,
            },
        }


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
