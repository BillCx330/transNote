"""媒体层测试：不联网，只验证本地逻辑。

重点是"音频截断"这条：CDN 干净断流时 ffmpeg 返回 0，文件却是短的。
如果不校验，笔记会看起来正常但内容少一大半——这是最难发现的一类 bug。
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from transnote.errors import ErrorCode, RetryableError
from transnote.source.media import ensure_complete, wav_duration_ms
from transnote.source.ytdlp_adapter import _audio_order, _host_rank


def _write_wav(path: Path, seconds: float, rate: int = 16000) -> None:
    """写一个静音 16k/mono/s16 的 wav。"""
    n = int(seconds * rate)
    data = b"\x00\x00" * n
    with path.open("wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + len(data)))
        f.write(b"WAVEfmt ")
        f.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
        f.write(b"data")
        f.write(struct.pack("<I", len(data)))
        f.write(data)


def test_wav_duration(tmp_path: Path):
    p = tmp_path / "a.wav"
    _write_wav(p, 3.0)
    assert 2900 < wav_duration_ms(p) < 3100


def test_ensure_complete_passes_when_matching(tmp_path: Path):
    p = tmp_path / "a.wav"
    _write_wav(p, 10.0)
    ensure_complete(p, 10_000)          # 不应抛
    ensure_complete(p, 10_400)          # 4% 差距，在容差内


def test_ensure_complete_rejects_truncated(tmp_path: Path):
    p = tmp_path / "a.wav"
    _write_wav(p, 3.0)                   # 只下了 3 秒
    with pytest.raises(RetryableError) as ei:
        ensure_complete(p, 1407_000)     # 实际 23 分钟
    assert ei.value.code == ErrorCode.NETWORK
    assert ei.value.retryable
    assert "截断" in ei.value.message


def test_ensure_complete_skips_unknown_duration(tmp_path: Path):
    p = tmp_path / "a.wav"
    _write_wav(p, 1.0)
    ensure_complete(p, None)             # 不知道预期就不校验
    ensure_complete(p, 0)


def test_audio_order_prefers_upos_over_mcdn():
    """upos 官方源比 mcdn（PCDN）稳，即使码率低也应排在前面。"""
    formats = [
        {"vcodec": "none", "acodec": "mp4a", "abr": 174, "url": "https://xy1.mcdn.bilivideo.cn/a"},
        {"vcodec": "none", "acodec": "mp4a", "abr": 44, "url": "https://upos-sz-mirrorhw.bilivideo.com/b"},
        {"vcodec": "none", "acodec": "mp4a", "abr": 94, "url": "https://xy2.mcdn.bilivideo.cn/c"},
    ]
    order = _audio_order(formats)
    assert "upos" in order[0]
    # mcdn 之间仍按码率降序
    assert order[1].endswith("/a") and order[2].endswith("/c")


def test_audio_order_ignores_video_and_empty():
    formats = [
        {"vcodec": "avc1", "acodec": "none", "url": "https://upos/v.mp4"},
        {"vcodec": "none", "acodec": "mp4a", "url": ""},
        {"vcodec": "none", "acodec": "mp4a", "abr": 64, "url": "https://upos/a.m4s"},
    ]
    assert _audio_order(formats) == ["https://upos/a.m4s"]


def test_host_rank():
    assert _host_rank("https://upos-sz-mirrorhw.bilivideo.com/x") == 0
    assert _host_rank("https://xy1.mcdn.bilivideo.cn/x") == 1
    assert _host_rank("https://example.com/x") == 2
