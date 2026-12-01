"""配置加载：删掉的字段要能静默丢弃，剩下的校验要拦得住明显错误。

背景：项目里曾有一批"写了但没人读"的配置项。删掉它们时不能让老 config.yaml
直接启动失败——用户应该只看到"少了一个不起作用的开关"。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from transnote.config import Config


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_removed_keys_are_dropped_silently(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        """
app: {log_level: DEBUG, debug_dump: true}
segment: {window_ms: 600000, min_sections: 2}
llm: {provider: openai-compatible, max_concurrency: 4, max_review_rounds: 2}
source: {rate_limit: {max_concurrency: 2, min_interval_ms: 100}}
frames: {max_per_course: 30, triggers: {low_confidence: 0.5}}
""",
    )
    cfg = Config.load(p)

    assert cfg.source.rate_limit.min_interval_ms == 100
    assert cfg.segment.min_sections == 2
    assert not hasattr(cfg.app, "debug_dump")
    assert not hasattr(cfg.app, "log_level")
    assert not hasattr(cfg.segment, "window_ms")
    assert not hasattr(cfg.llm, "provider")


def test_empty_retry_backoff_is_rejected(tmp_path: Path) -> None:
    p = _write(tmp_path, "source: {retry: {backoff_ms: []}}\n")
    with pytest.raises(Exception) as exc:  # pydantic 的 ValidationError
        Config.load(p)
    assert "backoff_ms" in str(exc.value)


def test_retry_attempts_must_be_positive(tmp_path: Path) -> None:
    p = _write(tmp_path, "source: {retry: {max_attempts: 0}}\n")
    with pytest.raises(Exception) as exc:
        Config.load(p)
    assert "max_attempts" in str(exc.value)


def test_vad_max_segment_has_lower_bound(tmp_path: Path) -> None:
    p = _write(tmp_path, "asr: {vad: {max_segment_ms: 10}}\n")
    with pytest.raises(Exception) as exc:
        Config.load(p)
    assert "max_segment_ms" in str(exc.value)


def test_frame_limits_are_bounded(tmp_path: Path) -> None:
    for key, value in (
        ("max_per_episode", 61),
        ("agent_max_steps", 25),
        ("vision_concurrency", 5),
    ):
        p = _write(tmp_path, f"frames: {{{key}: {value}}}\n")
        with pytest.raises(Exception) as exc:
            Config.load(p)
        assert key in str(exc.value)

    cfg = Config(
        frames={
            "max_per_episode": 30,
            "agent_max_steps": 16,
            "vision_concurrency": 2,
        }
    )
    assert cfg.frames.max_per_episode == 30
    assert cfg.frames.agent_max_steps == 16
    assert cfg.frames.vision_concurrency == 2


def test_web_settings_override_config_without_touching_yaml(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    cfg_path = _write(
        tmp_path,
        f"""
app: {{data_dir: "{data.as_posix()}"}}
frames: {{max_per_episode: 20, vision_concurrency: 1}}
factcheck: {{max_claims: 40}}
""",
    )
    (data / "web_settings.yaml").write_text(
        "frames: {max_per_episode: 45, vision_concurrency: 3}\n"
        "factcheck: {max_claims: 80}\n",
        encoding="utf-8",
    )
    cfg = Config.load(cfg_path)
    assert cfg.frames.max_per_episode == 45
    assert cfg.frames.vision_concurrency == 3
    assert cfg.factcheck.max_claims == 80
    # 原始 config.yaml 不被改写
    assert "max_per_episode: 20" in cfg_path.read_text(encoding="utf-8")


def test_llm_preset_switches_flat_fields_and_expands_paths(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        """
llm:
  active_preset: opencode
  presets:
    opencode:
      base_url: https://opencode.example/v1
      model: deepseek-v4.1-flash
      vision_model: deepseek-v4.1-flash
      api_key_file: ./secrets/opencode.txt
      timeout_s: 300
    deepseek:
      base_url: https://api.deepseek.com/v1
      model: deepseek-flash
      vision_model: deepseek-flash
      api_key_file: ./secrets/deepseek.txt
      timeout_s: 120
""",
    )
    cfg = Config.load(p)

    assert cfg.llm.active_preset == "opencode"
    assert cfg.llm.base_url == "https://opencode.example/v1"
    assert cfg.llm.model == "deepseek-v4.1-flash"
    assert cfg.llm.timeout_s == 300
    assert cfg.llm.api_key_file == (tmp_path / "secrets" / "opencode.txt").resolve()
    # preset 里的路径也要展开，否则网页切换到另一套时会拿到相对路径
    assert cfg.llm.presets["deepseek"].api_key_file == (
        tmp_path / "secrets" / "deepseek.txt"
    ).resolve()

    switched = cfg.with_llm_preset("deepseek")
    assert switched.llm.base_url == "https://api.deepseek.com/v1"
    assert switched.llm.model == "deepseek-flash"
    assert switched.llm.active_preset == "deepseek"
    assert switched.llm.api_key_file == (tmp_path / "secrets" / "deepseek.txt").resolve()

    # 供应商不同时，即使模型名相同也不能复用旧笔记
    assert cfg.stage_fingerprint()["summarize"]["base_url"] == "https://opencode.example/v1"


def test_unknown_llm_preset_is_rejected_with_options(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        """
llm:
  active_preset: nope
  presets:
    opencode: {model: deepseek-v4.1-flash}
""",
    )
    with pytest.raises(Exception) as exc:
        Config.load(p)
    assert "nope" in str(exc.value)
    assert "opencode" in str(exc.value)

def test_frame_display_flags_affect_render_and_summarize_fingerprints() -> None:
    on = Config(render={"inline_frames": True, "frame_appendix": True})
    off = Config(render={"inline_frames": False, "frame_appendix": False})
    assert on.stage_fingerprint()["render"] != off.stage_fingerprint()["render"]
    assert on.stage_fingerprint()["summarize"] != off.stage_fingerprint()["summarize"]


def test_summarize_fingerprint_includes_glossary() -> None:
    """术语表现在会进写作提示词，改了必须让旧笔记失效。"""
    one = Config(asr={"initial_prompt": "Copilot、PyTorch"})
    two = Config(asr={"initial_prompt": "Copilot、TensorFlow"})
    assert one.stage_fingerprint()["summarize"]["glossary"] == "Copilot、PyTorch"
    assert one.stage_fingerprint()["summarize"] != two.stage_fingerprint()["summarize"]


def test_vision_reasoning_effort_is_independent() -> None:
    cfg = Config(llm={"reasoning_effort": "high"})
    assert cfg.llm.reasoning_effort == "high"
    assert cfg.llm.vision_reasoning_effort is None
    assert cfg.stage_fingerprint()["frames"]["vision_reasoning_effort"] is None


def test_unknown_asr_provider_is_rejected(tmp_path: Path) -> None:
    p = _write(tmp_path, "asr: {provider: funasr}\n")
    with pytest.raises(Exception, match="faster-whisper"):
        Config.load(p)
