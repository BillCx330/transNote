"""质量档位：把"这次愿意花多少成本"翻译成一组**真实参与流水线**的参数。

设计原则：
1. 档位只包含确实影响产物的参数，并且每个参数都能指出消费它的代码位置：
   - `asr_model` / `fill_gaps` → 采集与转写
   - `window_ms` → 分章（长转写的分段切点、时间轴）
   - `review_rounds` / `review_threshold` → 审校循环
2. 不在档位里放"看起来高级但没有实现"的字段。
3. 内置档位是**预设**，不是上限；用户可以在网页上保存一个自定义档位，
   参数会被逐项校验后直接生效。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class QualityTier:
    key: str
    label: str
    tagline: str
    asr_model: str  # 转写模型：tiny/base/small/medium/large-v3
    fill_gaps: bool  # 字幕覆盖率 <90% 时，是否用 ASR 补 ≥90 秒的缺口
    window_ms: int  # 无官方章节时的切分窗口；>2×窗口才真的切
    review_rounds: int  # 审校最多几轮（0 = 只写不审）
    review_threshold: int  # 自评达到多少分且无"编造"就提前停止
    asr_speed_cpu: float  # 仅用于 estimate：相对实时的倍率
    asr_speed_gpu: float
    builtin: bool = True

    @property
    def params(self) -> dict:
        """只暴露真正影响行为的参数，给界面和指纹用。"""
        return {
            "asr_model": self.asr_model,
            "fill_gaps": self.fill_gaps,
            "window_ms": self.window_ms,
            "review_rounds": self.review_rounds,
            "review_threshold": self.review_threshold,
        }


SUPPORTED_ASR = ("tiny", "base", "small", "medium", "large-v3")

# 每个模型的大致速度，仅用于还没有实测数据时的估算；
# tiny/small 的 GPU 值来自本机实测（2026-11-14），其余取保守值。
_MODEL_SPEED: dict[str, tuple[float, float]] = {
    "tiny": (8.0, 35.0),
    "base": (4.0, 25.0),
    "small": (2.4, 20.0),
    "medium": (1.2, 8.0),
    "large-v3": (0.5, 4.0),
}

TIERS: dict[str, QualityTier] = {
    "draft": QualityTier(
        key="draft",
        label="草稿",
        tagline="只求有字：不补缺口、不审校",
        asr_model="tiny",
        fill_gaps=False,
        window_ms=900_000,
        review_rounds=0,
        review_threshold=70,
        asr_speed_cpu=8.0,
        asr_speed_gpu=35.0,
    ),
    "fast": QualityTier(
        key="fast",
        label="速览",
        tagline="先扫一遍：tiny 转写，审校 1 轮",
        asr_model="tiny",
        fill_gaps=False,
        window_ms=900_000,
        review_rounds=1,
        review_threshold=75,
        asr_speed_cpu=8.0,
        asr_speed_gpu=35.0,
    ),
    "balanced": QualityTier(
        key="balanced",
        label="标准",
        tagline="日常默认：补缺口，审校 2 轮",
        asr_model="small",
        fill_gaps=True,
        window_ms=600_000,
        review_rounds=2,
        review_threshold=80,
        # 本机实测 small 约 46×（短音频）/ 26×（23 分钟，含加载），
        # 这里取 20× 作为保守初值；跑过之后按 metrics 里的实测值修正。
        asr_speed_cpu=2.4,
        asr_speed_gpu=20.0,
    ),
    "thorough": QualityTier(
        key="thorough",
        label="精读",
        tagline="字幕差时最准：medium，审校 3 轮",
        asr_model="medium",
        fill_gaps=True,
        window_ms=300_000,
        review_rounds=3,
        review_threshold=85,
        asr_speed_cpu=1.2,
        asr_speed_gpu=8.0,
    ),
}

ALIASES = {
    "1": "draft",
    "草稿": "draft",
    "draft": "draft",
    "low": "draft",
    "2": "fast",
    "速览": "fast",
    "fast": "fast",
    "3": "balanced",
    "标准": "balanced",
    "balanced": "balanced",
    "default": "balanced",
    "mid": "balanced",
    "4": "thorough",
    "精读": "thorough",
    "thorough": "thorough",
    "high": "thorough",
    "max": "thorough",
    "custom": "custom",
    "自定义": "custom",
}

CUSTOM_KEY = "custom"
_OVERRIDABLE = {"asr_model", "fill_gaps", "window_ms", "review_rounds", "review_threshold"}


def custom_tier_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "custom_tier.json"


def _validate_params(p: dict) -> dict:
    model = str(p.get("asr_model") or "").strip()
    if model not in SUPPORTED_ASR:
        raise ValueError(f"不支持的转写模型：{model}。可选：{', '.join(SUPPORTED_ASR)}")
    window_ms = int(p.get("window_ms") or 0)
    if not 120_000 <= window_ms <= 1_800_000:
        raise ValueError("切分窗口需在 2–30 分钟之间")
    rounds = int(p.get("review_rounds") or 0)
    if not 0 <= rounds <= 4:
        raise ValueError("审校轮数需在 0–4 之间")
    threshold = int(p.get("review_threshold") or 80)
    if not 50 <= threshold <= 95:
        raise ValueError("自评阈值需在 50–95 之间")
    return {
        "asr_model": model,
        "fill_gaps": bool(p.get("fill_gaps")),
        "window_ms": window_ms,
        "review_rounds": rounds,
        "review_threshold": threshold,
    }


def load_custom_tier(data_dir: Path | str) -> QualityTier | None:
    path = custom_tier_path(data_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"自定义档位文件损坏：{path}") from e
    params = _validate_params(raw)
    label = str(raw.get("label") or "自定义").strip()[:8] or "自定义"
    cpu, gpu = _MODEL_SPEED.get(params["asr_model"], (2.4, 20.0))
    return QualityTier(
        key=CUSTOM_KEY,
        label=label,
        tagline="你保存的参数，原样生效",
        builtin=False,
        asr_speed_cpu=cpu,
        asr_speed_gpu=gpu,
        **params,
    )


def save_custom_tier(data_dir: Path | str, payload: dict) -> QualityTier:
    params = _validate_params(payload)
    label = str(payload.get("label") or "自定义").strip()[:8] or "自定义"
    path = custom_tier_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps({"label": label, **params}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)
    tier = load_custom_tier(data_dir)
    assert tier is not None
    return tier


def delete_custom_tier(data_dir: Path | str) -> None:
    custom_tier_path(data_dir).unlink(missing_ok=True)


def list_tiers(data_dir: Path | str | None = None) -> list[QualityTier]:
    out = list(TIERS.values())
    if data_dir is not None:
        custom = load_custom_tier(data_dir)
        if custom is not None:
            out.append(custom)
    return out


def resolve_profile(
    name: str,
    overrides: dict | None = None,
    data_dir: Path | str | None = None,
) -> QualityTier:
    key = ALIASES.get((name or "").strip().lower(), (name or "balanced").strip().lower())
    if key == CUSTOM_KEY:
        if data_dir is None:
            raise ValueError("自定义档位需要数据目录才能加载")
        base = load_custom_tier(data_dir)
        if base is None:
            raise ValueError("自定义档位尚未配置：请先在网页「设置 → 自定义质量档位」保存")
    else:
        base = TIERS.get(key)
        if base is None:
            raise ValueError(f"未知的质量档位：{name}。可选：{', '.join(TIERS)}、{CUSTOM_KEY}")

    if not overrides:
        return base
    unknown = set(overrides) - _OVERRIDABLE
    if unknown:
        raise ValueError(f"档位覆盖里有未知字段：{', '.join(sorted(unknown))}")
    data = {f: getattr(base, f) for f in QualityTier.__slots__}
    data.update(overrides)
    data = _validate_params(data) | {
        "key": base.key,
        "label": base.label,
        "tagline": base.tagline,
        "builtin": base.builtin,
        "asr_speed_cpu": base.asr_speed_cpu,
        "asr_speed_gpu": base.asr_speed_gpu,
    }
    return QualityTier(**data)


def estimate_seconds(
    duration_ms_total: int,
    spec: QualityTier,
    *,
    episodes: int = 1,
    measured_speed: float | None = None,
    has_gpu: bool = False,
) -> dict[str, float | str]:
    """粗估耗时。

    优先级：本机实测速度 > 档位经验值。实测值由 stage_transcribe 在每次转写后
    写入 metrics 表，所以跑过一次之后估算会明显变准。
    """
    hours = duration_ms_total / 3_600_000

    if measured_speed and measured_speed > 0:
        speed = measured_speed
        source = "measured"
    elif has_gpu:
        speed = spec.asr_speed_gpu
        source = "gpu"
    else:
        speed = spec.asr_speed_cpu
        source = "cpu"

    # 采集：每集约 3 个请求（view / player / playurl）+ 音频下载
    fetch = episodes * 12.0
    # 按"需要转写"估算。fill_gaps 只影响是否补字幕缺口，
    # 不影响"没有字幕时要整段转写"这件事——这里取最坏情况，宁可高估。
    asr = hours * 3600 / speed
    render = hours * 0.5
    return {
        "fetch": fetch,
        "asr": asr,
        "render": render,
        "total": fetch + asr + render,
        "speed": speed,
        "speed_source": source,
    }
