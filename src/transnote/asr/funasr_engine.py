"""转写引擎（占位）。M1 实现：SenseVoice-Small，中文首选的默认引擎。"""

from __future__ import annotations

from pathlib import Path

from ..errors import ErrorCode, FatalError
from .base import AsrChunk, ProgressFn


class FunAsrEngine:
    name = "funasr"

    def __init__(self, model: str = "SenseVoiceSmall", device: str = "auto", language: str = "zh") -> None:
        self.model = model
        self.device = device
        self.language = language

    def transcribe(
        self,
        audio: Path,
        duration_ms: int,
        on_progress: ProgressFn | None = None,
        *,
        start_ms: int = 0,
        on_chunk=None,
    ) -> list[AsrChunk]:
        raise FatalError(
            ErrorCode.ASR_UNAVAILABLE,
            "FunASR 引擎尚未接入（计划 M1）。当前请使用 faster-whisper。",
        )
