"""ffmpeg 封装：抽音频、抓单帧。

两个坑，都在这里一次性处理掉：
1. **必须带 Referer**。B 站 CDN 缺 Referer 会返回 403，而 ffmpeg 只会说
   "Server returned 403 Forbidden"，很容易被误判成链接过期。
2. `-ss` 必须放在 `-i` **之前**（输入定位）。放在后面会从 0 解码到目标位置，
   抓单帧的耗时从 0.2 秒变成几十秒。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ..errors import ErrorCode, FatalError, RetryableError

REFERER = "https://www.bilibili.com/"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PROXY_KEYS = {
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "ftp_proxy",
    "socks_proxy",
}


def find_ffmpeg() -> str:
    """查找顺序：环境变量 → PATH → imageio-ffmpeg 自带。"""
    env = os.environ.get("TRANSNOTE_FFMPEG")
    if env and Path(env).is_file():
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    raise FatalError(ErrorCode.FFMPEG_MISSING)


def _run(cmd: list[str], timeout: float, proxy: str | None = None) -> None:
    """执行 ffmpeg。

    **默认清空环境里的 http_proxy/https_proxy**。这不是洁癖：很多机器（包括
    装了代理软件的开发机）会设全局代理，ffmpeg 会老老实实继承，然后访问 B 站
    CDN 得到 5XX——而浏览器和 API 请求都正常，排查起来极其费劲。
    确实需要走代理时，在配置里显式写 source.proxy。
    """
    env = {k: v for k, v in os.environ.items() if k.lower() not in _PROXY_KEYS}
    if proxy:
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy

    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        raise RetryableError(ErrorCode.NETWORK, f"ffmpeg 超时（{timeout:.0f}s）") from e
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        tail = " | ".join(err[-3:]) if err else "无输出"
        if "403" in tail:
            raise FatalError(ErrorCode.FORBIDDEN, f"媒体流返回 403，疑似直链过期或 Referer 缺失：{tail}")
        if "5XX" in tail or "500" in tail or "502" in tail or "503" in tail:
            raise RetryableError(ErrorCode.NETWORK, f"CDN 返回 5XX（常见于代理干扰或直链过期）：{tail}")
        raise RetryableError(ErrorCode.SOURCE_ERROR, f"ffmpeg 失败：{tail}")


def frame_dhash(path: Path, *, timeout_s: float = 10.0) -> str:
    """用 ffmpeg 把图片缩成 9×8 灰度图，算 64 位 dHash。

    不引入 Pillow：抓图本来就要 ffmpeg，这里只多一次本地解码。返回空串表示
    算不出来（调用方应跳过预去重，不能因此丢帧）。
    """
    try:
        exe = find_ffmpeg()
    except Exception:
        return ""
    cmd = [
        exe,
        "-v",
        "error",
        "-i",
        str(path),
        "-vf",
        "scale=9:8,format=gray",
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    data = proc.stdout
    if proc.returncode != 0 or len(data) < 72:
        return ""
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | int(data[base + col] > data[base + col + 1])
    return f"{bits:016x}"


def extract_audio(
    url: str,
    out: Path,
    *,
    start_ms: int | None = None,
    duration_ms: int | None = None,
    expected_ms: int | None = None,
    timeout_s: float = 1800,
    proxy: str | None = None,
) -> Path:
    """从媒体直链抽取 16k 单声道 wav。不落盘中间文件。

    `expected_ms` 是**必须校验**的：B 站 CDN 偶尔会在中途干净地断流，
    ffmpeg 拿到一个合法的短文件就返回 0，于是"转写成功"但只有前 3 分钟。
    这种静默截断比报错危险得多——笔记看起来正常，内容却少了一大半。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    # 不加 -reconnect：VOD 流上它会在卡住的连接里无限重试，
    # 表现为"卡住直到超时"，比直接失败更难处理。断流由时长校验兜底。
    cmd = [find_ffmpeg(), "-y", "-nostdin", "-loglevel", "error"]
    if start_ms is not None:
        cmd += ["-ss", f"{start_ms / 1000:.3f}"]
    cmd += ["-referer", REFERER, "-user_agent", UA, "-i", url, "-vn"]
    if duration_ms is not None:
        cmd += ["-t", f"{duration_ms / 1000:.3f}"]
    cmd += ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)]
    _run(cmd, timeout_s, proxy)
    if not out.is_file() or out.stat().st_size < 1024:
        raise RetryableError(ErrorCode.SOURCE_ERROR, "音频文件为空，可能是直链失效")

    want = expected_ms if expected_ms is not None else duration_ms
    ensure_complete(out, want)
    return out


def ensure_complete(path: Path, expected_ms: int | None, tolerance: float = 0.95) -> None:
    """校验 wav 时长是否达到预期。

    单独抽出来是为了可测：CDN"干净断流"时 ffmpeg 返回 0、文件却是短的，
    这是整条链路里最危险的静默失败——笔记看起来正常，内容少了一大半。
    """
    if not expected_ms or expected_ms <= 5000:
        return
    got = wav_duration_ms(path)
    if got < expected_ms * tolerance:
        raise RetryableError(
            ErrorCode.NETWORK,
            f"音频被截断：期望 {expected_ms / 1000:.0f}s，实际 {got / 1000:.0f}s"
            "（CDN 中途断流，需换音源重试）",
        )


def grab_frame(
    url: str,
    at_ms: int,
    out: Path,
    *,
    width: int = 1280,
    quality: int = 3,
    timeout_s: float = 60,
    proxy: str | None = None,
) -> Path:
    """按时间点抓一帧。只取单帧，不下载整段视频。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        find_ffmpeg(),
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{at_ms / 1000:.3f}",
        "-referer",
        REFERER,
        "-user_agent",
        UA,
        "-i",
        url,
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:-2",
        "-q:v",
        str(quality),
        str(out),
    ]
    _run(cmd, timeout_s, proxy)
    if not out.is_file() or out.stat().st_size < 512:
        raise FatalError(ErrorCode.SOURCE_ERROR, f"在 {at_ms}ms 处未能取到画面")
    return out


def wav_duration_ms(path: Path) -> int:
    """不依赖 ffprobe：16k 单声道 16bit 的 wav，按文件大小反推时长。"""
    size = path.stat().st_size
    if size <= 44:
        return 0
    return int((size - 44) / (16000 * 2) * 1000)
