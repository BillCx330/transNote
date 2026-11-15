"""质量档位：内置预设、自定义档位、参数校验与指纹联动。

这里锁住的是"档位参数必须真实生效"：每个字段都能在流水线里找到消费点，
改档位会让对应阶段失效，而不是只改个显示标签。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from transnote.config import Config
from transnote.quality import (
    CUSTOM_KEY,
    TIERS,
    delete_custom_tier,
    list_tiers,
    load_custom_tier,
    resolve_profile,
    save_custom_tier,
)


def test_builtin_tiers_cover_note_generation_not_only_asr() -> None:
    """档位必须同时影响转写、分章和审校，而不只是字幕。"""
    draft, fast, balanced, thorough = (
        TIERS["draft"], TIERS["fast"], TIERS["balanced"], TIERS["thorough"]
    )
    assert draft.review_rounds == 0
    assert fast.review_rounds == 1
    assert balanced.review_rounds == 2
    assert thorough.review_rounds == 3
    assert thorough.review_threshold > fast.review_threshold
    assert thorough.asr_model == "medium" and balanced.asr_model == "small"
    assert thorough.window_ms < balanced.window_ms < fast.window_ms


def test_aliases_resolve() -> None:
    assert resolve_profile("草稿").key == "draft"
    assert resolve_profile("2").key == "fast"
    assert resolve_profile("default").key == "balanced"


def test_overrides_are_applied_and_validated() -> None:
    t = resolve_profile("balanced", {"review_rounds": 1})
    assert t.review_rounds == 1
    assert t.asr_model == "small"
    with pytest.raises(ValueError):
        resolve_profile("balanced", {"review_rounds": 9})


def test_custom_tier_roundtrip(tmp_path: Path) -> None:
    tier = save_custom_tier(
        tmp_path,
        {
            "label": "我的档位",
            "asr_model": "medium",
            "fill_gaps": True,
            "window_ms": 420_000,
            "review_rounds": 4,
            "review_threshold": 88,
        },
    )
    assert tier.key == CUSTOM_KEY and not tier.builtin
    loaded = load_custom_tier(tmp_path)
    assert loaded is not None and loaded.label == "我的档位"
    assert loaded.window_ms == 420_000 and loaded.review_rounds == 4

    keys = [t.key for t in list_tiers(tmp_path)]
    assert keys[-1] == CUSTOM_KEY

    assert resolve_profile("custom", data_dir=tmp_path).label == "我的档位"

    delete_custom_tier(tmp_path)
    assert load_custom_tier(tmp_path) is None
    with pytest.raises(ValueError):
        resolve_profile("custom", data_dir=tmp_path)


def test_custom_tier_rejects_invalid_values(tmp_path: Path) -> None:
    base = {
        "asr_model": "small",
        "fill_gaps": True,
        "window_ms": 600_000,
        "review_rounds": 2,
        "review_threshold": 80,
    }

    def bad(**kw):
        p = {**base, **kw}
        return save_custom_tier(tmp_path, p)

    with pytest.raises(ValueError, match="转写模型"):
        bad(asr_model="giant")
    with pytest.raises(ValueError, match="切分窗口"):
        bad(window_ms=60_000)
    with pytest.raises(ValueError, match="审校轮数"):
        bad(review_rounds=5)
    with pytest.raises(ValueError, match="自评阈值"):
        bad(review_threshold=20)


def test_tier_changes_invalidate_summarize(tmp_path: Path) -> None:
    """审校轮数进了 summarize 指纹：切档后不会复用旧笔记。"""
    base = Config()
    draft = Config(quality={"profile": "draft"})
    balanced = Config(quality={"profile": "balanced"})
    assert base.stage_fingerprint()["summarize"] != draft.stage_fingerprint()["summarize"]
    assert (
        draft.stage_fingerprint()["summarize"]["review_rounds"]
        < balanced.stage_fingerprint()["summarize"]["review_rounds"]
    )
    assert draft.stage_fingerprint()["segment"] != balanced.stage_fingerprint()["segment"]


def test_legacy_review_config_is_migrated(tmp_path: Path) -> None:
    """旧配置里的 llm.max_review_rounds 不应导致启动报错。"""
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  max_review_rounds: 1\n  quality_threshold: 75\n"
        "quality:\n  profile: balanced\n",
        encoding="utf-8",
    )
    cfg = Config.load(p)
    assert cfg.quality_spec.review_rounds == 2  # 由档位接管，旧值被忽略
