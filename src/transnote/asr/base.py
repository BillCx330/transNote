"""转写引擎抽象。

M0 用 faster-whisper 跑通链路；中文质量更好的 SenseVoice 是 M1 的事。
只要守住这个 Protocol，换引擎不影响流水线任何一行代码。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol


@dataclass(slots=True)
class AsrChunk:
    start_ms: int
    end_ms: int
    text: str
    confidence: float | None = None


ProgressFn = Callable[[float, str], None]
"""进度回调：(0~1 的比例, 说明文字)。"""


class AsrEngine(Protocol):
    name: str

    def transcribe(
        self,
        audio: Path,
        duration_ms: int,
        on_progress: ProgressFn | None = None,
    ) -> list[AsrChunk]: ...


def build_engine(
    provider: str,
    model: str,
    device: str,
    compute_type: str,
    language: str,
    initial_prompt: str | None = None,
    *,
    vad_enabled: bool = True,
    vad_max_segment_ms: int = 30_000,
) -> AsrEngine:
    if provider == "faster-whisper":
        from .faster_whisper import FasterWhisperEngine

        return FasterWhisperEngine(
            model=model,
            device=device,
            compute_type=compute_type,
            language=language,
            initial_prompt=initial_prompt,
            vad_enabled=vad_enabled,
            vad_max_segment_ms=vad_max_segment_ms,
        )
    if provider == "funasr":
        from .funasr_engine import FunAsrEngine

        return FunAsrEngine(model=model, device=device, language=language)
    raise ValueError(f"未知的转写引擎：{provider}")
