"""转写引擎：并发安全与断点续写的正确性。

这两件事都属于"错了也不报错"的类型：
- 并发共享同一个推理器 → 串音/乱码；
- 续写时音频没裁剪却照样加时间偏移 → 内容重复、时间轴整体后移。
所以用假模型把它们锁在测试里，不依赖真实权重。
"""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path

import numpy as np

from transnote.asr.faster_whisper import FasterWhisperEngine, _read_wav, model_cache_status


class _Seg:
    def __init__(self, start: float, end: float, text: str = "内容") -> None:
        self.start = start
        self.end = end
        self.text = text
        self.avg_logprob = -0.1


def _engine(monkeypatch, run) -> FasterWhisperEngine:
    eng = FasterWhisperEngine(model="tiny")
    monkeypatch.setattr(eng, "_load", lambda: object())
    monkeypatch.setattr(eng, "_run", run)
    return eng


def test_transcribe_is_serialized(monkeypatch, tmp_path: Path) -> None:
    """--jobs>1 时多个 worker 共用一个引擎，推理必须串行。"""
    state = {"active": 0, "peak": 0}
    guard = threading.Lock()

    def slow_run(audio_input, model, total_ms=0, on_progress=None, on_seg=None):
        with guard:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with guard:
            state["active"] -= 1
        on_seg(_Seg(0.0, 1.0))
        return [_Seg(0.0, 1.0)], None

    eng = _engine(monkeypatch, slow_run)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    threads = [
        threading.Thread(target=eng.transcribe, args=(wav, 10_000)) for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert state["peak"] == 1


def test_resume_without_decodable_audio_does_not_shift_timestamps(monkeypatch, tmp_path: Path) -> None:
    """解码不出采样点时不能假装裁过音频：否则时间戳整体偏移、内容重复。"""
    seen: dict = {}

    def fake_run(audio_input, model, total_ms=0, on_progress=None, on_seg=None):
        seen["input"] = audio_input
        seen["total"] = total_ms
        on_seg(_Seg(0.0, 2.0))
        return [], None

    eng = _engine(monkeypatch, fake_run)
    monkeypatch.setattr("transnote.asr.faster_whisper._read_wav", lambda _p, _start=0: None)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    chunks = eng.transcribe(wav, 60_000, start_ms=30_000)

    assert chunks[0].start_ms == 0          # 没有加 30s 偏移
    assert seen["input"] == str(wav)        # 没有假装传了裁剪后的数组
    assert seen["total"] == 60_000          # 时长也回到全长


def test_vad_settings_reach_the_model(monkeypatch, tmp_path: Path) -> None:
    """asr.vad.* 以前只进配置指纹、不进模型参数（改了只是白重转一遍）。"""
    captured: dict = {}

    class FakeModel:
        def transcribe(self, audio_input, **kwargs):
            captured.update(kwargs)
            return iter([]), None

    eng = FasterWhisperEngine(model="tiny", vad_enabled=False, vad_max_segment_ms=12_000)
    monkeypatch.setattr(eng, "_load", lambda: FakeModel())
    monkeypatch.setattr(
        "transnote.asr.faster_whisper._read_wav",
        lambda _p, _start=0: np.zeros(16000, dtype=np.float32),
    )
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    eng.transcribe(wav, 1000)

    assert captured["vad_filter"] is False
    assert captured["vad_parameters"]["max_speech_duration_s"] == 12


def test_glossary_is_sent_as_hotwords(monkeypatch, tmp_path: Path) -> None:
    """术语表走 hotwords，避免 initial_prompt 很快被后续音频冲掉。"""
    captured: dict = {}

    class FakeModel:
        def transcribe(self, audio_input, **kwargs):
            captured.update(kwargs)
            return iter([]), None

    eng = FasterWhisperEngine(model="tiny", initial_prompt="Python、PyCharm、tuple")
    monkeypatch.setattr(eng, "_load", lambda: FakeModel())
    monkeypatch.setattr(
        "transnote.asr.faster_whisper._read_wav",
        lambda _p, _start=0: np.zeros(16000, dtype=np.float32),
    )
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    eng.transcribe(wav, 1000)

    assert captured["hotwords"] == "Python、PyCharm、tuple"
    assert "initial_prompt" not in captured


def test_transcribe_accepts_per_call_hotwords(monkeypatch, tmp_path: Path) -> None:
    """逐集术语表要能在同一次 transcribe 里覆盖实例默认值。"""
    seen: list = []

    class FakeModel:
        def transcribe(self, audio_input, **kwargs):
            seen.append(kwargs.get("hotwords"))
            return iter([]), None

    eng = FasterWhisperEngine(model="tiny", initial_prompt="默认术语")
    monkeypatch.setattr(eng, "_load", lambda: FakeModel())
    monkeypatch.setattr(
        "transnote.asr.faster_whisper._read_wav",
        lambda _p, _start=0: np.zeros(16000, dtype=np.float32),
    )
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    eng.transcribe(wav, 1000, hotwords="本集术语")
    eng.transcribe(wav, 1000)

    assert seen == ["本集术语", "默认术语"]


def test_cuda_fallback_does_not_repeat_already_emitted_chunks(monkeypatch, tmp_path: Path) -> None:
    """GPU 中途炸掉后 CPU 从头重跑，前半段不能写两遍。"""
    attempts = {"n": 0}

    def flaky_run(audio_input, model, total_ms=0, on_progress=None, on_seg=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            on_seg(_Seg(0.0, 2.0, "前半"))
            raise RuntimeError("cublas64_12.dll is not found")
        on_seg(_Seg(0.0, 2.0, "前半"))
        on_seg(_Seg(2.0, 4.0, "后半"))
        return [], None

    eng = _engine(monkeypatch, flaky_run)
    monkeypatch.setattr(
        "transnote.asr.faster_whisper._read_wav",
        lambda _p, _start=0: np.zeros(16000 * 10, dtype=np.float32),
    )
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    written = []
    chunks = eng.transcribe(wav, 10_000, on_chunk=written.append)

    assert [c.text for c in chunks] == ["前半", "后半"]
    assert [c.text for c in written] == ["前半", "后半"]  # 增量落盘也不重复
    assert eng.device == "cpu"


def test_resume_still_offsets_when_audio_is_decodable(monkeypatch, tmp_path: Path) -> None:
    """正常续写（能解码）必须继续按 start_ms 裁剪并偏移。"""
    seen: dict = {}

    def fake_run(audio_input, model, total_ms=0, on_progress=None, on_seg=None):
        seen["len"] = len(audio_input)
        seen["total"] = total_ms
        on_seg(_Seg(0.0, 2.0))
        return [], None

    eng = _engine(monkeypatch, fake_run)
    monkeypatch.setattr(
        "transnote.asr.faster_whisper._read_wav",
        lambda _p, start=0: np.zeros(
            max(0, 16000 * 60 - int(start * 16)), dtype=np.float32
        ),
    )
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"")

    chunks = eng.transcribe(wav, 60_000, start_ms=30_000)

    assert seen["len"] == 16000 * 30        # 只把后半段交给模型
    assert seen["total"] == 30_000
    assert chunks[0].start_ms == 30_000     # 输出时间戳补回偏移

def test_read_wav_chunked_matches_pcm(tmp_path: Path) -> None:
    """分块解码不能改样本；同时覆盖 16k/mono/s16le 的快速路径。"""
    pcm = (np.linspace(-1, 1, 16_000, dtype=np.float32) * 32767).astype(np.int16)
    path = tmp_path / "a.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(pcm.tobytes())

    arr = _read_wav(path)
    assert arr is not None
    assert arr.shape == (16_000,)
    assert np.allclose(arr, pcm.astype(np.float32) / 32768.0)


def test_model_cache_status_marks_cached_and_missing(tmp_path: Path) -> None:
    """网页靠这个清单给 large-v3 等未下载模型加提示，不能漏报或误报。"""
    snap = tmp_path / "models--Systran--faster-whisper-large-v3" / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    (snap / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))

    status = model_cache_status([tmp_path])
    by_name = {m["name"]: m for m in status["models"]}

    assert by_name["large-v3"]["downloaded"] is True
    assert by_name["large-v3"]["disk_mb"] == 2
    assert by_name["medium"]["downloaded"] is False
    assert by_name["medium"]["download_mb"] > 0
    assert status["cache_dir"] == str(tmp_path)
