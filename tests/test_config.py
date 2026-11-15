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
