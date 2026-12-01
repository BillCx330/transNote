"""faster-whisper 引擎。

两个刻意的参数选择：
- `condition_on_previous_text=False`：长音频上开启它极易陷入"复读"循环，
  输出一大段重复文本。关掉后用 VAD 分段保证连贯性，代价小得多。
- `vad_filter=True` + `max_speech_duration_s=30`：静音段直接跳过，速度提升明显，
  且天然给出段落级时间戳（笔记锚点只需要这个粒度）。
"""

from __future__ import annotations

import gc
import inspect
import math
import os
import sys
import threading
import time
from pathlib import Path

from ..errors import ErrorCode, FatalError, RetryableError
from ..quality import SUPPORTED_ASR
from .base import AsrChunk, ProgressFn

_SAMPLE_RATE = 16000
_CUDA_DLL_DIRS: list[str] = []


def _cuda_dll_dirs() -> list[str]:
    """找出 pip 安装的 CUDA 运行库目录（nvidia-*-cu12 系列）。

    ctranslate2 在 Windows 上不会自动找到这些 DLL，需要显式 add_dll_directory。
    没装这些包但系统装了 CUDA Toolkit 的话，这里返回空，交给系统 PATH 处理。
    """
    import site

    roots: list[str] = []
    try:
        roots.extend(site.getsitepackages())
    except Exception:
        pass
    roots.append(str(Path(sys.prefix) / "Lib" / "site-packages"))
    roots.append(
        str(
            Path(sys.prefix)
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
    )

    found: list[str] = []
    for root in dict.fromkeys(roots):
        nv = Path(root) / "nvidia"
        if not nv.is_dir():
            continue
        for pkg in nv.iterdir():
            for sub in ("bin", "lib"):
                d = pkg / sub
                if d.is_dir() and (any(d.glob("*.dll")) or any(d.glob("*.so*"))):
                    found.append(str(d))
    return found


def enable_cuda_dlls() -> list[str]:
    """把 CUDA 运行库加进 DLL 搜索路径。返回加入的目录。"""
    global _CUDA_DLL_DIRS
    if _CUDA_DLL_DIRS:
        return _CUDA_DLL_DIRS
    for d in _cuda_dll_dirs():
        try:
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(d)
        except OSError:
            pass
        if d not in os.environ.get("PATH", ""):
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
        _CUDA_DLL_DIRS.append(d)
    return _CUDA_DLL_DIRS


def cuda_status() -> tuple[bool, str]:
    """报告 GPU 能不能真的用起来。给 doctor 用。"""
    try:
        import ctranslate2

        n = ctranslate2.get_cuda_device_count()
    except Exception as e:
        return False, f"检测失败：{type(e).__name__}: {e}"
    if n == 0:
        return False, "未检测到 NVIDIA 显卡"
    dirs = _cuda_dll_dirs()
    if not dirs:
        return False, f"检测到 {n} 张显卡，但缺少 cuBLAS/cuDNN 9（pip install -e '.[cuda]'）"
    return True, f"{n} 张显卡，CUDA 库已就绪（{len(dirs)} 个目录）"


def _read_wav(path: Path, start_ms: int = 0):
    """自己解 16k 单声道 wav，绕开 PyAV。

    原因很实际：faster-whisper 会调 `av.open(..., metadata_errors=...)`，
    而 PyAV 的版本一旦对不上就直接 TypeError。我们抽取音频时已经固定成
    16k/mono/s16le，用标准库 wave 解码既稳定又快，还少一层依赖行为差异。
    `start_ms` 用于续写：直接 setpos 跳过已转写部分，不再把整段读进内存。
    返回 None 时回退给 faster-whisper 自己处理。
    """
    try:
        import wave

        import numpy as np
    except ImportError:
        return None
    try:
        with wave.open(str(path), "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != _SAMPLE_RATE:
                return None
            total = w.getnframes()
            if total <= 0:
                return None
            start_frame = int(max(0, start_ms) * _SAMPLE_RATE / 1000)
            if start_frame >= total:
                return None
            w.setpos(start_frame)
            count = total - start_frame
            # 预分配 float32 后按块读取：避免"整段 bytes + 整段 float32"两份
            # 同时驻留（83 分钟约多占 160MB，jobs=2 时很可观）。
            out = np.empty(count, dtype=np.float32)
            pos = 0
            while pos < count:
                frames = w.readframes(min(65536, count - pos))
                if not frames:
                    break
                chunk = np.frombuffer(frames, dtype=np.int16)
                end = pos + len(chunk)
                out[pos:end] = chunk.astype(np.float32) / 32768.0
                pos = end
            if pos == 0:
                return None
            return out[:pos] if pos < count else out
    except (wave.Error, OSError, EOFError):
        # EOFError：文件为空或被截断（抽取中途被杀）。这种情况必须回退给
        # faster-whisper 自己判断，而不是把 EOFError 抛给上层当成内部错误。
        return None


def _set_hf_endpoint(url: str | None) -> None:
    """运行时切换 HF 端点。

    只改 os.environ 没用：huggingface_hub 在 import 时就把 ENDPOINT 和
    **URL 模板**都固化成了常量，而真正的下载地址是模板拼出来的。
    所以必须同时改模板，否则"换镜像重试"是个假的。
    """
    import os as _os

    if url:
        _os.environ["HF_ENDPOINT"] = url
    else:
        _os.environ.pop("HF_ENDPOINT", None)

    try:
        import huggingface_hub.constants as hc

        endpoint = url or "https://huggingface.co"
        template = endpoint + "/{repo_id}/resolve/{revision}/{filename}"
        hc.ENDPOINT = endpoint
        hc.HUGGINGFACE_CO_URL_TEMPLATE = template

        for name in (
            "huggingface_hub.file_download",
            "huggingface_hub._snapshot_download",
            "huggingface_hub.hf_api",
        ):
            mod = sys.modules.get(name)
            if mod is None:
                continue
            if hasattr(mod, "ENDPOINT"):
                mod.ENDPOINT = endpoint
            if hasattr(mod, "HUGGINGFACE_CO_URL_TEMPLATE"):
                mod.HUGGINGFACE_CO_URL_TEMPLATE = template
    except Exception:
        pass


class FasterWhisperEngine:
    name = "faster-whisper"

    def __init__(
        self,
        model: str = "small",
        device: str = "auto",
        compute_type: str = "int8",
        language: str = "zh",
        download_root: Path | None = None,
        initial_prompt: str | None = None,
        vad_enabled: bool = True,
        vad_max_segment_ms: int = 30_000,
    ) -> None:
        self.model_name = model
        self.device = device
        self.compute_type = compute_type
        self.language = language
        self.download_root = download_root
        self.initial_prompt = initial_prompt
        self.vad_enabled = vad_enabled
        self.vad_max_segment_ms = vad_max_segment_ms
        self._model = None
        # 推理锁：`--jobs N` 时多个 worker 共用同一个缓存实例（stages._engine），
        # 而 faster-whisper / ctranslate2 的推理器不是线程安全的——并发调用会
        # 串音、乱码，甚至把显存打爆。这里串行化整个 transcribe，代价只是
        # "ASR 阶段不并行"（它本来就是 GPU 密集型，并行也没有收益）。
        self._lock = threading.Lock()

    def _load(self):
        if self._model is not None:
            return self._model
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise FatalError(ErrorCode.ASR_UNAVAILABLE, "未安装 faster-whisper") from e

        if self.device in ("auto", "cuda"):
            enable_cuda_dlls()

        kwargs = {"device": self.device, "compute_type": self.compute_type}
        if self.download_root:
            kwargs["download_root"] = str(self.download_root)

        # 三段式加载：缓存 → 在线 → 镜像。
        # 先试 local_files_only 是因为：只要模型下过一次，就完全不该再碰网络，
        # 否则每次转写都要等一次 etag 请求，弱网下直接失败。
        attempts: list[tuple[str, dict]] = [
            ("缓存", {"local_files_only": True}),
            ("在线", {}),
        ]
        if not os.environ.get("HF_ENDPOINT"):
            attempts.append(("镜像", {"_mirror": True}))

        last: Exception | None = None
        for _label, extra in attempts:
            use_mirror = extra.pop("_mirror", False)
            if use_mirror:
                _set_hf_endpoint("https://hf-mirror.com")
            try:
                self._model = WhisperModel(self.model_name, **kwargs, **extra)
                return self._model
            except Exception as e:
                last = e
            finally:
                if use_mirror:
                    _set_hf_endpoint(None)

        raise FatalError(
            ErrorCode.ASR_UNAVAILABLE,
            f"加载模型 {self.model_name} 失败：{type(last).__name__}: {last}\n"
            "  已尝试本地缓存、huggingface.co 与 hf-mirror.com。\n"
            "  也可手动下载模型目录，然后用 quality.overrides.asr_model 指向本地路径。",
        ) from last

    def _run(
        self,
        audio_input,
        model,
        total_ms: int = 0,
        on_progress: ProgressFn | None = None,
        on_seg=None,
        hotwords: str | None = None,
    ):
        # hotwords=None 表示"沿用实例初始化时的术语表"；显式传空串表示本次不要偏置。
        effective = self.initial_prompt if hotwords is None else hotwords
        segments, info = model.transcribe(
            audio_input,
            language=self.language or None,
            beam_size=5,
            vad_filter=self.vad_enabled,
            vad_parameters={
                "max_speech_duration_s": max(1.0, self.vad_max_segment_ms / 1000),
                "min_silence_duration_ms": 500,
            },
            condition_on_previous_text=False,
            # 术语表走 hotwords，而不是 initial_prompt：
            # faster-whisper 会把 hotwords 放在上一段上下文里，形成持续偏置，
            # 不会被后续音频很快冲掉；initial_prompt 更适合"上一段文本"的续写提示。
            hotwords=effective or None,
        )
        # 必须立刻消费生成器：CUDA 相关错误是在迭代时抛出的，不是调用时。
        # 同时在这里报进度，否则用户在长音频上会看到进度条一直停在 0%。
        out = []
        # 进度回调节流：日志刷屏比看不到进度更难受。
        # 只在跨过 10% 边界、或距上次 >= 8 秒时上报。
        last_emit = 0.0
        last_pct = -1
        for seg in segments:
            out.append(seg)
            if on_seg:
                on_seg(seg)
            if on_progress and total_ms:
                now = time.monotonic()
                pct = int(seg.end * 1000 / total_ms * 10)
                if pct > last_pct or now - last_emit >= 8.0:
                    last_pct, last_emit = pct, now
                    on_progress(
                        min(0.99, seg.end * 1000 / total_ms),
                        f"已转写 {seg.end:.0f}s / {total_ms / 1000:.0f}s",
                    )
        return out, info

    def transcribe(
        self,
        audio: Path,
        duration_ms: int,
        on_progress: ProgressFn | None = None,
        *,
        start_ms: int = 0,
        on_chunk=None,
        hotwords: str | None = None,
    ) -> list[AsrChunk]:
        """start_ms > 0 时从音频中间续写（配合阶段内断点）。

        on_chunk 会在每段产出时立刻回调，调用方可以据此增量落盘——
        这样半路 Ctrl+C 不会把整集已经转好的部分丢掉。

        hotwords 是"本次转写"的术语表，默认沿用实例初始化时的 initial_prompt。
        流水线按集从字幕补充术语，所以必须逐次传入；把它放进引擎缓存键会让
        每一集都重新加载模型。
        """
        with self._lock:
            return self._transcribe(
                audio,
                duration_ms,
                on_progress,
                start_ms=start_ms,
                on_chunk=on_chunk,
                hotwords=hotwords,
            )

    def _run_with_hotwords(self, *args, hotwords: str | None = None, **kwargs):
        """调用 _run；兼容测试/旧子类里不接受 hotwords 的实现。"""
        fn = self._run
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "hotwords" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["hotwords"] = hotwords
        return fn(*args, **kwargs)

    def _release_model(self) -> None:
        """显式释放模型/显存，避免一次 CUDA OOM 后旧模型一直占着卡。"""
        self._model = None
        gc.collect()
        try:
            import torch  # type: ignore

            torch.cuda.empty_cache()
        except Exception:
            pass

    def _transcribe(
        self,
        audio: Path,
        duration_ms: int,
        on_progress: ProgressFn | None = None,
        *,
        start_ms: int = 0,
        on_chunk=None,
        hotwords: str | None = None,
    ) -> list[AsrChunk]:
        model = self._load()
        arr = _read_wav(audio, start_ms)
        if arr is None and start_ms > 0:
            # 解码不出采样点就没法裁剪音频。此时若仍按 start_ms 给时间戳偏移，
            # 会得到"内容重复 + 时间轴整体后移"的错笔记——这种错不会报错，
            # 只会让笔记悄悄变成垃圾。宁可从头转一遍。
            if on_progress:
                on_progress(0.0, "音频无法按采样点裁剪，本次从头转写（放弃这次续写）")
            start_ms = 0
        audio_input = arr if arr is not None else str(audio)
        done: list[AsrChunk] = []
        # GPU 在中途炸掉时，前面已经通过 on_chunk 落盘/返回过一段。CPU 重跑
        # 会从 0 开始再产一遍，必须跳过这段，否则笔记里会出现两份相同内容。
        # 只在回退时设置截止点，正常转写不做任何去重（whisper 偶尔会有
        # 时间上轻微交叠的 segment，那不该在正常路径被吞掉）。
        skip_before_ms = 0

        def _emit(seg) -> None:
            text = (seg.text or "").strip()
            if not text:
                return
            start = int(seg.start * 1000) + start_ms
            if start < skip_before_ms:
                return
            conf = None
            if getattr(seg, "avg_logprob", None) is not None:
                conf = round(min(1.0, math.exp(max(-3.0, min(0.0, seg.avg_logprob)))), 3)
            chunk = AsrChunk(
                start_ms=start,
                end_ms=int(seg.end * 1000) + start_ms,
                text=text,
                confidence=conf,
            )
            done.append(chunk)
            if on_chunk:
                on_chunk(chunk)

        try:
            segs, info = self._run_with_hotwords(
                audio_input, model, duration_ms - start_ms, on_progress, _emit, hotwords=hotwords
            )
        except RuntimeError as e:
            # 有 NVIDIA 显卡但没装 CUDA 运行库时，ctranslate2 会在推理阶段才炸，
            # 报 "cublas64_12.dll is not found"。这时候自动退回 CPU，比让用户
            # 去配环境变量友善得多。
            msg = str(e).lower()
            if not (any(k in msg for k in ("cublas", "cudnn", "cuda")) and self.device != "cpu"):
                raise RetryableError(ErrorCode.ASR_FAILED, f"{type(e).__name__}: {e}") from e
            # 没有 on_chunk 时调用方没拿到前半段，直接清空重来更完整；
            # 有 on_chunk 时前半段已经落盘，保留并跳过重复部分。跨在边界上的
            # 那一段也跳过——宁可少一句，也不要在笔记里出现两份相同内容。
            if on_chunk is None:
                done.clear()
            else:
                skip_before_ms = max((c.end_ms for c in done), default=0)
            if on_progress:
                on_progress(0.0, "GPU 不可用（缺少 CUDA 运行库），已切换 CPU")
            self.device = "cpu"
            self._release_model()
            model = self._load()
            try:
                segs, info = self._run_with_hotwords(
                    audio_input, model, duration_ms - start_ms, on_progress, _emit, hotwords=hotwords
                )
            except Exception as e2:
                raise FatalError(ErrorCode.ASR_FAILED, f"{type(e2).__name__}: {e2}") from e2
        except Exception as e:
            raise RetryableError(ErrorCode.ASR_FAILED, f"{type(e).__name__}: {e}") from e

        chunks = done

        if on_progress:
            on_progress(1.0, f"转写完成，共 {len(chunks)} 段")
        # 不在这里抛错：纯音乐/画面类视频转写为空是正常的，由上层判定
        return chunks


def default_download_root() -> Path:
    return Path(os.environ.get("TRANSNOTE_MODEL_DIR", "./data/models")).resolve()


# 首次下载的大致体积（MB），用于界面提前提示；已缓存时另给实际 model.bin 大小。
MODEL_DOWNLOAD_MB: dict[str, int] = {
    "tiny": 75,
    "base": 145,
    "small": 484,
    "medium": 1_530,
    "large-v3": 3_090,
}

_MODEL_REPOS = {name: f"models--Systran--faster-whisper-{name}" for name in SUPPORTED_ASR}


def model_cache_dirs() -> list[Path]:
    """faster-whisper / huggingface_hub 可能使用的权重目录，按优先级排列。"""
    out: list[Path] = []

    def add(path: Path | str | None) -> None:
        if not path:
            return
        p = Path(path).expanduser()
        if p not in out:
            out.append(p)

    add(os.environ.get("HF_HUB_CACHE"))
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        add(Path(hf_home) / "hub")
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        add(Path(xdg) / "huggingface" / "hub")
    add(Path.home() / ".cache" / "huggingface" / "hub")
    add(default_download_root())
    return out


def _model_bin(repo: Path) -> Path | None:
    direct = repo / "model.bin"
    if direct.is_file():
        return direct
    snapshots = repo / "snapshots"
    if not snapshots.is_dir():
        return None
    try:
        for snap in snapshots.iterdir():
            candidate = snap / "model.bin"
            if snap.is_dir() and candidate.is_file():
                return candidate
    except OSError:
        return None
    return None


def cached_model_paths(roots: list[Path] | None = None) -> dict[str, Path]:
    """返回已缓存的模型名 → model.bin 路径。"""
    found: dict[str, Path] = {}
    for root in roots if roots is not None else model_cache_dirs():
        for name, repo_name in _MODEL_REPOS.items():
            if name in found:
                continue
            path = _model_bin(root / repo_name)
            if path is not None:
                found[name] = path
    return found


def model_cache_status(roots: list[Path] | None = None) -> dict:
    """给网页用的模型缓存清单；不下载、不加载权重。"""
    dirs = [Path(p) for p in (roots if roots is not None else model_cache_dirs())]
    found = cached_model_paths(dirs)
    existing = [p for p in dirs if p.exists()]
    primary = existing[0] if existing else (dirs[0] if dirs else default_download_root())
    models = []
    for name in SUPPORTED_ASR:
        path = found.get(name)
        disk_mb = None
        if path is not None:
            try:
                disk_mb = max(1, round(path.stat().st_size / 1024 / 1024))
            except OSError:
                pass
        models.append(
            {
                "name": name,
                "downloaded": path is not None,
                "download_mb": MODEL_DOWNLOAD_MB.get(name, 0),
                "disk_mb": disk_mb,
            }
        )
    return {
        "models": models,
        "cache_dir": str(primary),
        "cache_dirs": [str(p) for p in dirs],
    }
