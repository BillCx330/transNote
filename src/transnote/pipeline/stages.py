"""七个阶段的实现。

每个阶段只做一件事，输入来自上一个阶段的文件，输出写成文件。
阶段之间不共享内存状态——这是断点续传能成立的前提。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..asr.base import build_engine
from ..config import Config
from ..domain.models import Cue, Episode, Section, Segment, SubtitleDoc
from ..enrich.frames import (
    FrameRequest,
    agent_frame_plan,
    pick_frame_requests,
)
from ..enrich.normalize import normalize as normalize_segments
from ..enrich.segment import build_sections
from ..enrich.vision import (  # noqa: F401  (re-export for callers/tests)
    VISION_PROMPT,
    VISION_SYSTEM,
    FrameGrabber,
    _merge_usage,
    _same_screen_hash,
    _visual_brief,
    _visual_full,
)
from ..errors import ErrorCode, FatalError, RetryableError, TransNoteError
from ..llm.client import build_client
from ..quality import QualityTier
from ..render.markdown import render_note
from ..source.bili_api import BiliClient
from ..source.media import extract_audio
from ..source.subtitle import (
    evaluate,
    is_usable,
    load_subtitle_file,
    parse_bili_json,
    pick_subtitle_candidates,
    subtitle_ownership,
)
from ..source.ytdlp_adapter import get_streams
from ..store.artifacts import ArtifactStore
from ..store.db import Database
from ..summarize import NoteSummary, summarize
from ..util.timefmt import ms_to_ts
from .spec import FILE_OF_STAGE, STAGE_SPECS, STAGES  # noqa: F401  (re-export for callers/tests)

# 取帧排在整理之前：模型看过的画面信息要参与正文写作，而不是只进附录。
# 阶段声明集中在 pipeline/spec.py。

GAP_THRESHOLD_MS = 90_000
MAX_GAPS = 40


@dataclass
class Ctx:
    cfg: Config
    db: Database
    store: ArtifactStore
    client: BiliClient
    course: object
    episode: Episode
    spec: QualityTier
    subtitle_file: Path | None = None
    force_extractive: bool = False
    warned_no_subtitle: bool = False  # 字幕提示只打一次，避免重试时刷屏
    log: Callable[[str], None] = lambda _msg: None
    # 当前阶段内的进度回调（0–1）。别在这里做课程级折算——那需要各阶段耗时权重。
    progress: Callable[[float, str], None] = lambda _f, _m: None
    # 结构化事件：给界面用，不要去正则解析上面那些人类可读日志。
    event: Callable[[str, dict], None] = lambda _kind, _payload: None


def _cues_to_segments(cues: list[Cue], source: str) -> list[Segment]:
    return [
        Segment(
            id=f"raw_{i:06d}",
            start_ms=c.start_ms,
            end_ms=c.end_ms,
            text=c.text,
            source=source,
        )
        for i, c in enumerate(cues, start=1)
    ]


# ---------------------------------------------------------------- acquire


def stage_acquire(ctx: Ctx) -> None:
    """拿字幕；拿不到就准备音频（全量或仅缺口）。"""
    ep = ctx.episode
    store = ctx.store
    cid_dir = store.episode_dir(ctx.course.id, ep.idx, create=True)

    chapters: list[dict] = []
    doc: SubtitleDoc | None = None
    subtitle_failure = ""

    if ctx.subtitle_file:
        ctx.log(f"使用手动导入字幕：{ctx.subtitle_file.name}")
        cues = load_subtitle_file(ctx.subtitle_file)
        doc = evaluate(cues, ep.duration_ms, source="manual", lan="manual", is_machine=False)
    else:
        foreign_tracks = 0
        aid: int | None = None
        subs: list[dict] = []
        try:
            player = ctx.client.player(ep.bvid, ep.cid, ctx.cfg.source.prefer_lang)
            aid = player.get("aid")
            chapters = player.get("view_points") or []
            subs = (player.get("subtitle") or {}).get("subtitles") or []
        except TransNoteError as e:
            # 字幕接口是增强项：失败时仍然继续走音频转写，不把整集判死。
            subtitle_failure = f"字幕信息获取失败（{e.message}）"
            ctx.log(f"  字幕信息获取失败，将走音频转写：{e.message}")

        foreign_tracks = sum(
            1
            for s in subs
            if s.get("subtitle_url")
            and subtitle_ownership(str(s.get("subtitle_url")), aid, ep.cid) == "foreign"
        )
        track_without_url = bool(subs and not any(s.get("subtitle_url") for s in subs))
        if foreign_tracks:
            ctx.log(f"  已丢弃 {foreign_tracks} 条不属于本集的 AI 字幕轨（B 站接口串集）")

        candidates = pick_subtitle_candidates(
            subs,
            ctx.cfg.source.prefer_lang,
            aid=aid,
            cid=ep.cid,
        )
        preferred = [c for c in candidates if c.get("lan") in ctx.cfg.source.prefer_lang]
        candidates = preferred or candidates[:3]

        if candidates:
            best_doc = None
            best_rank: tuple[bool, float, bool, int] | None = None
            best_lan = ""
            best_cues = 0
            best_cand: dict = {}
            seen_urls: set[str] = set()
            download_error = ""

            # 两轮：第一轮失败后重新发现一次，刷新可能过期的 auth_key / 换接口节点。
            for attempt in range(2):
                for cand in candidates[:4]:
                    url = str(cand.get("subtitle_url") or "")
                    if not url or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    lan = str(cand.get("lan") or "")
                    try:
                        body = ctx.client.subtitle_body(url)
                        cues = parse_bili_json(body)
                        cur = evaluate(
                            cues,
                            ep.duration_ms,
                            source=lan,
                            lan=lan,
                            is_machine=lan.startswith("ai"),
                        )
                    except TransNoteError as e:
                        download_error = e.message
                        ctx.log(f"  字幕候选下载失败（{lan or '?'}）：{e.message}")
                        continue
                    rank = (
                        bool(is_usable(cur)),
                        float(cur.coverage),
                        not lan.startswith("ai"),
                        len(cues),
                    )
                    if best_rank is None or rank > best_rank:
                        best_rank, best_doc, best_lan = rank, cur, lan
                        best_cues, best_cand = len(cues), cand
                    # 已经拿到高覆盖字幕，不必再把同语言的其他候选都下完。
                    if is_usable(cur) and cur.coverage >= 0.92:
                        break
                if best_doc is not None and is_usable(best_doc) and best_doc.coverage >= 0.92:
                    break
                if attempt == 0:
                    ctx.log("  字幕候选都不可用，重新获取字幕信息…")
                    try:
                        refreshed = ctx.client.player(ep.bvid, ep.cid, ctx.cfg.source.prefer_lang)
                        aid = refreshed.get("aid") or aid
                        chapters = refreshed.get("view_points") or chapters
                        new_subs = (refreshed.get("subtitle") or {}).get("subtitles") or []
                        new_candidates = pick_subtitle_candidates(
                            new_subs,
                            ctx.cfg.source.prefer_lang,
                            aid=aid,
                            cid=ep.cid,
                        )
                        if new_candidates:
                            candidates = new_candidates
                    except TransNoteError as e:
                        ctx.log(f"  重新获取字幕失败：{e.message}")

            if best_doc is not None:
                doc = best_doc
                ownership = str(best_cand.get("_ownership") or "")
                suffix = f"，{ownership}" if ownership else ""
                if len(candidates) > 1:
                    ctx.log(
                        f"  字幕候选 {len(candidates)} 条，选用 {best_lan or '?'}"
                        f"（{best_cues} 句，覆盖 {doc.coverage * 100:.0f}%{suffix}）"
                    )
                else:
                    ctx.log(
                        f"  字幕：{best_lan or '?'}（{best_cues} 句，覆盖 {doc.coverage * 100:.0f}%{suffix}）"
                    )
            elif candidates:
                subtitle_failure = (
                    f"字幕候选均下载失败（{download_error}）" if download_error else "字幕候选不可用"
                )
        else:
            if track_without_url:
                subtitle_failure = "B 站返回了字幕轨但没有下载 URL（接口临时问题）"
            elif foreign_tracks:
                subtitle_failure = "B 站只返回了其他视频的字幕轨（接口串集，已丢弃）"
            elif not subtitle_failure:
                subtitle_failure = "接口返回为空（该视频没有当前语言的字幕）"

    if doc is not None and not ctx.subtitle_file and not is_usable(doc):
        ctx.log(f"  字幕质量不合格（{', '.join(doc.issues) or '未知'}），改用音频转写")

    if doc is None and not ctx.subtitle_file and not ctx.warned_no_subtitle:
        ctx.warned_no_subtitle = True
        if not ctx.client.has_cookie:
            ctx.log("  未取到字幕：未配置 Cookie（部分视频的字幕接口需要登录态）")
            ctx.log("  → 将走音频转写；配 secrets/cookies.txt 后对这类视频更稳")
        else:
            login = ctx.client.login_state()
            if login is False:
                ctx.log("  未取到字幕：Cookie 未登录或已失效（部分视频的字幕接口需要有效登录态）")
                ctx.log("  → 将走音频转写；可在设置 → 凭据里扫码或重新粘贴 Cookie 后重试")
            elif login is None:
                ctx.log("  未取到字幕：Cookie 验证暂时失败（网络/接口异常）")
        if subtitle_failure:
            ctx.log(f"  具体原因：{subtitle_failure}；将走音频转写")
        else:
            ctx.log("  将走音频转写")

    usable = bool(doc and is_usable(doc))
    if usable and doc is not None and doc.coverage >= 0.90:
        mode = "subtitle"
    elif usable and doc is not None and ctx.spec.fill_gaps:
        mode = "asr_gap"
    elif usable:
        mode = "subtitle"
    elif ctx.cfg.source.asr_fallback:
        mode = "asr_full"
    else:
        raise FatalError(
            ErrorCode.NO_SUBTITLE,
            "没有可用字幕，且未开启 asr_fallback",
        )

    manifest: dict = {
        "mode": mode,
        "chapters": chapters,
        "subtitle": doc.to_dict() if doc else None,
        "audio": {"full": None, "gaps": []},
        "gaps": [],
    }

    if mode in ("asr_full", "asr_gap"):
        from ..source.resolve import page_url as build_page_url

        url = build_page_url(ctx.course, ep.idx)
        proxy = ctx.cfg.source.proxy

        def _extract(out: Path, expected_ms: int, **kw) -> None:
            """按可靠性依次尝试多个音源。

            mcdn（PCDN）节点会"干净地"中途断流：ffmpeg 返回 0，文件却只有几分钟。
            所以每次都校验时长，不合格就换下一个源——只重试同一个 URL 没有意义。

            注意时长口径：`x/web-interface/view` 的 `arc.duration` 可能与实际流不符
            （实测遇到元数据报 231s、实际流只有 93s 的合集单集）。以流为准，
            否则会把完整音频判成"被截断"。
            """
            streams = get_streams(url, ctx.cfg.source.cookie.file)
            real = streams.duration_ms or 0
            want = expected_ms
            if real > 0:
                if expected_ms:
                    want = min(expected_ms, real)
                else:
                    want = real
                if expected_ms and abs(real - expected_ms) > 5000:
                    ctx.log(
                        f"  元数据时长 {expected_ms / 1000:.0f}s 与实际音频 "
                        f"{real / 1000:.0f}s 不一致，以实际为准"
                    )
                    ep.duration_ms = real
                    ctx.db.set_duration(ep.id, real)

            candidates = streams.audio_candidates
            last: TransNoteError | None = None
            for i, src in enumerate(candidates[:4], start=1):
                try:
                    extract_audio(src, out, expected_ms=want, proxy=proxy, **kw)
                    if i > 1:
                        ctx.log(f"  第 {i} 个音源成功")
                    return
                except TransNoteError as e:
                    last = e
                    if not e.retryable:
                        raise
                    ctx.log(f"  音源 {i} 失败：{e.message}")
                    out.unlink(missing_ok=True)
            if last:
                raise last

        if mode == "asr_full":
            out = cid_dir / "audio" / "full.wav"
            ctx.log(f"抽取全量音频…（{url}）")
            _extract(out, ep.duration_ms, timeout_s=max(120, ep.duration_ms / 1000 / 8))
            manifest["audio"]["full"] = store.rel(out)
        else:
            assert doc is not None
            gaps = doc.gap_ranges(GAP_THRESHOLD_MS)[:MAX_GAPS]
            manifest["gaps"] = [[s, e] for s, e in gaps]
            for i, (start, end) in enumerate(gaps):
                out = cid_dir / "audio" / f"gap_{i:02d}.wav"
                ctx.log(f"抽取缺口音频 {i + 1}/{len(gaps)}：{start / 1000:.0f}s–{end / 1000:.0f}s")
                _extract(
                    out,
                    end - start,
                    start_ms=start,
                    duration_ms=end - start,
                    timeout_s=max(90, (end - start) / 1000 / 8),
                )
                manifest["audio"]["gaps"].append({"start_ms": start, "end_ms": end, "path": store.rel(out)})

    store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"], manifest)


# ------------------------------------------------------------- transcribe


_ENGINE_CACHE: dict[tuple, object] = {}
# 只保留最近几个配置的模型。合集里每集改了术语表也不该把模型一份份留在
# 显存里；换设备/模型后旧实例被淘汰，进程也不会越跑越胖。
_ENGINE_CACHE_MAX = 3
# 并发分集（--jobs>1）时多个线程会同时走到这里。没有这把锁，两个线程可能
# 各自加载一份模型（显存翻倍、GPU 上直接 OOM），甚至拿到半初始化的实例。
_ENGINE_LOCK = threading.Lock()


def _engine_key(ctx: Ctx) -> tuple:
    """引擎缓存键。

    **不包含 asr.initial_prompt**：runner 会按每集字幕补充术语表，如果把它
    放进键里，每一集都会重新加载一次模型（并在缓存里多驻留一份）。
    术语表改为 transcribe(hotwords=...) 逐次传入。
    """
    return (
        ctx.cfg.asr.provider,
        ctx.spec.asr_model,
        ctx.cfg.asr.device,
        "int8",
        ctx.cfg.asr.language,
        ctx.cfg.asr.vad.enabled,
        ctx.cfg.asr.vad.max_segment_ms,
    )


def _engine(ctx: Ctx):
    """按配置缓存引擎实例。

    每个分集都重建 WhisperModel 会反复加载权重（GPU 上几秒，CPU 上十几秒），
    200P 的合集就是白白多花十几分钟。同一个进程里复用同一个实例。
    实例本身由引擎内部的推理锁保护，这里只负责"只创建一次"。
    """
    key = _engine_key(ctx)
    with _ENGINE_LOCK:
        if key not in _ENGINE_CACHE:
            _ENGINE_CACHE[key] = build_engine(
                provider=ctx.cfg.asr.provider,
                model=ctx.spec.asr_model,
                device=ctx.cfg.asr.device,
                compute_type="int8",
                language=ctx.cfg.asr.language,
                # 术语表逐次传给 transcribe；这里不放一份"某一集"的默认值。
                initial_prompt=None,
                vad_enabled=ctx.cfg.asr.vad.enabled,
                vad_max_segment_ms=ctx.cfg.asr.vad.max_segment_ms,
            )
            while len(_ENGINE_CACHE) > _ENGINE_CACHE_MAX:
                oldest = next(iter(_ENGINE_CACHE))
                _ENGINE_CACHE.pop(oldest, None)
        else:
            # 简单 LRU：命中的键移到末尾，淘汰时先丢最久没用的。
            _ENGINE_CACHE[key] = _ENGINE_CACHE.pop(key)
        return _ENGINE_CACHE[key]


def _call_transcribe(
    engine,
    audio: Path,
    duration_ms: int,
    progress,
    *,
    hotwords: str | None,
    **kwargs,
):
    """调用转写引擎；不支持 hotwords 的老引擎/占位实现保持原签名。

    FunASR 目前还是占位实现，签名里没有 hotwords。用签名探测而不是
    try/except TypeError，避免把引擎内部真正的参数错误误当成"不支持"。
    """
    fn = engine.transcribe
    if hotwords:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        supports = "hotwords" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if supports:
            kwargs["hotwords"] = hotwords
    return fn(audio, duration_ms, progress, **kwargs)


def _audio_present(store, manifest: dict) -> bool:
    audio = manifest.get("audio") or {}
    if audio.get("full"):
        return (store.root / audio["full"]).is_file()
    gaps = audio.get("gaps") or []
    return bool(gaps) and all((store.root / g["path"]).is_file() for g in gaps)


def _cleanup_audio(ctx: Ctx) -> None:
    if ctx.cfg.asr.keep_audio:
        return
    audio_dir = ctx.store.episode_dir(ctx.course.id, ctx.episode.idx) / "audio"
    if not audio_dir.is_dir():
        return
    for f in audio_dir.glob("*.wav"):
        f.unlink(missing_ok=True)
    try:
        audio_dir.rmdir()
    except OSError:
        pass


def stage_transcribe(ctx: Ctx) -> None:
    ep = ctx.episode
    store = ctx.store
    manifest = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"])
    if not manifest:
        raise FatalError(ErrorCode.INTERNAL, "缺少 acquire 产物")

    mode = manifest["mode"]
    doc = SubtitleDoc.from_dict(manifest["subtitle"]) if manifest.get("subtitle") else None

    if mode == "subtitle":
        if doc is None:
            raise FatalError(ErrorCode.INTERNAL, "mode=subtitle 但没有字幕数据")
        segs = _cues_to_segments(doc.cues, doc.source)
        store.write_segments(ctx.course.id, ep.idx, segs, "segments.raw.jsonl")
        return
    engine = _engine(ctx)
    # 这一集的术语表可能已在 acquire 后由字幕补充过；逐次传给引擎，
    # 不参与引擎缓存键。
    hotwords = (ctx.cfg.asr.initial_prompt or "").strip() or None
    segments: list[Segment] = []
    asr_audio_s = 0.0
    asr_elapsed_s = 0.0

    # 音频可能被清理过（asr.keep_audio: false）。这时重新采集一次，
    # 而不是报"文件缺失"——用户不该知道产物目录里有什么。
    if not _audio_present(store, manifest):
        ctx.log("音频已被清理，重新采集…")
        stage_acquire(ctx)
        _refresh_artifact(ctx, "acquire")
        manifest = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"]) or manifest
        mode = manifest["mode"]
        if mode == "subtitle":
            doc = SubtitleDoc.from_dict(manifest["subtitle"]) if manifest.get("subtitle") else None
            if doc is not None:
                segs = _cues_to_segments(doc.cues, doc.source)
                store.write_segments(ctx.course.id, ep.idx, segs, "segments.raw.jsonl")
                return

    if mode == "asr_full":
        rel = manifest["audio"]["full"]
        audio = store.root / rel
        if not audio.is_file():
            raise RetryableError(ErrorCode.INTERNAL, "音频文件缺失，需要重跑 acquire")
        # 阶段内断点：每转出一段就追加写盘。
        # 没有它，Ctrl+C 会把整集已经转好的部分全部丢掉——20 分钟的课等于白跑 5 分钟。
        partial = store.episode_dir(ctx.course.id, ep.idx, create=True) / "segments.raw.partial.jsonl"
        resumed: list[dict] = []
        start_ms = 0
        if partial.is_file():
            header: dict = {}
            for line in partial.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if item.get("__asr_checkpoint__"):
                    header = item
                    continue
                resumed.append(item)
            expected = {
                "model": ctx.spec.asr_model,
                "engine": ctx.cfg.asr.provider,
                "audio": (manifest.get("audio") or {}).get("full") or "",
            }
            if header and any(str(header.get(k) or "") != str(v) for k, v in expected.items()):
                ctx.log("  ASR 模型/引擎/音频已变化，丢弃旧断点从头转写")
                resumed = []
                partial.unlink(missing_ok=True)
            if resumed:
                start_ms = int(resumed[-1]["end_ms"])
                ctx.log(f"  续写：已有 {len(resumed)} 段，从 {start_ms / 1000:.0f}s 继续")

        ctx.log(f"转写开始（{ctx.spec.asr_model}）…")
        _t0 = time.monotonic()
        header_needed = not partial.exists() or partial.stat().st_size == 0
        with partial.open("a", encoding="utf-8") as fh:
            if header_needed:
                fh.write(
                    json.dumps(
                        {
                            "__asr_checkpoint__": 1,
                            "model": ctx.spec.asr_model,
                            "engine": ctx.cfg.asr.provider,
                            "audio": (manifest.get("audio") or {}).get("full") or "",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                fh.flush()

            def _sink(chunk) -> None:
                # 引擎发现音频无法按采样点裁剪时会悄悄改回从头转写；此时
                # 前 start_ms 秒已经在 partial 里，再写一遍就是重复内容。
                if chunk.start_ms < start_ms:
                    return
                fh.write(
                    json.dumps(
                        {
                            "start_ms": chunk.start_ms,
                            "end_ms": chunk.end_ms,
                            "text": chunk.text,
                            "confidence": chunk.confidence,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                fh.flush()

            try:
                chunks = _call_transcribe(
                    engine,
                    audio,
                    ep.duration_ms,
                    ctx.progress,
                    hotwords=hotwords,
                    start_ms=start_ms,
                    on_chunk=_sink,
                )
            except Exception:
                # 已写入的部分保留，下次接着写；不在这里删，否则断点白做
                raise
        asr_elapsed_s += time.monotonic() - _t0
        asr_audio_s += max(0, ep.duration_ms - start_ms) / 1000

        merged = resumed + [
            {"start_ms": c.start_ms, "end_ms": c.end_ms, "text": c.text, "confidence": c.confidence}
            for c in chunks
            if c.start_ms >= start_ms
        ]
        merged.sort(key=lambda x: x["start_ms"])
        segments = [
            Segment(
                id=f"raw_{i:06d}",
                start_ms=int(m["start_ms"]),
                end_ms=int(m["end_ms"]),
                text=str(m["text"]),
                source="asr",
                confidence=m.get("confidence"),
            )
            for i, m in enumerate(merged, start=1)
            if str(m.get("text") or "").strip()
        ]
        partial.unlink(missing_ok=True)

    elif mode == "asr_gap":
        base = _cues_to_segments(doc.cues, doc.source) if doc else []
        gaps = manifest["audio"]["gaps"]
        n_gaps = len(gaps)
        all_chunks = []
        for i, gap in enumerate(gaps):
            audio = store.root / gap["path"]
            if not audio.is_file():
                raise RetryableError(ErrorCode.INTERNAL, f"缺口音频缺失：{gap['path']}")
            ctx.log(f"补转缺口 {i + 1}/{len(gaps)}…")

            def _cb(frac: float, msg: str, _i=i, _n=n_gaps) -> None:
                ctx.progress((_i + frac) / _n, msg)

            _t0 = time.monotonic()
            chunks = _call_transcribe(
                engine,
                audio,
                gap["end_ms"] - gap["start_ms"],
                _cb,
                hotwords=hotwords,
            )
            asr_elapsed_s += time.monotonic() - _t0
            asr_audio_s += (gap["end_ms"] - gap["start_ms"]) / 1000
            offset = int(gap["start_ms"])
            for c in chunks:
                all_chunks.append(
                    Segment(
                        id="tmp",
                        start_ms=c.start_ms + offset,
                        end_ms=c.end_ms + offset,
                        text=c.text,
                        source="asr",
                        confidence=c.confidence,
                    )
                )

        merged = sorted(base + all_chunks, key=lambda s: s.start_ms)
        segments = [
            Segment(
                id=f"raw_{i:06d}",
                start_ms=s.start_ms,
                end_ms=s.end_ms,
                text=s.text,
                source=s.source,
                confidence=s.confidence,
            )
            for i, s in enumerate(merged, start=1)
        ]
    else:
        raise FatalError(ErrorCode.INTERNAL, f"未知模式：{mode}")

    if not segments:
        # 纯音乐/画面类视频转写为空是正常的，不是失败——不重试，往下走空流程
        ctx.log("  未检测到语音（可能是纯音乐 / 画面类视频），本集将生成信息型笔记")

    if segments and ep.duration_ms and segments[-1].end_ms < ep.duration_ms * 0.85:
        cover = segments[-1].end_ms / ep.duration_ms * 100
        ctx.log(f"  ⚠ 转写只覆盖 {cover:.0f}% 的时长，请检查音频是否完整")

    store.write_segments(ctx.course.id, ep.idx, segments, "segments.raw.jsonl")

    # 记录实测速度，供 estimate 使用。取"音频秒数 / 耗时秒数"，
    # 首次运行会含模型加载时间，所以估得偏保守——偏保守比偏乐观好。
    if asr_elapsed_s > 0 and asr_audio_s > 0:
        # 设备必须进键：同一模型在 GPU 和 CPU 上速度差好几倍，
        # 混在一起会把估算带偏（强制 CPU 时却按 GPU 的实测值算）。
        actual_device = str(getattr(engine, "device", ctx.cfg.asr.device) or ctx.cfg.asr.device)
        key = f"asr_speed:{ctx.cfg.asr.provider}:{ctx.spec.asr_model}:{actual_device}"
        cur = asr_audio_s / asr_elapsed_s
        old = ctx.db.get_metric(key)
        # 指数滑动平均：单次异常（CPU 被抢占、显存抖动）不该把估算带偏
        ctx.db.set_metric(key, cur if old is None else 0.6 * old + 0.4 * cur)

    _cleanup_audio(ctx)


# ---------------------------------------------------------------- 后续阶段


def stage_normalize(ctx: Ctx) -> None:
    ep = ctx.episode
    raw = ctx.store.read_segments(ctx.course.id, ep.idx, "segments.raw.jsonl")
    if not raw:
        ctx.store.write_segments(ctx.course.id, ep.idx, [], "segments.jsonl")
        return
    cleaned = normalize_segments(
        raw,
        drop_noise=ctx.cfg.normalize.drop_noise,
        t2s=ctx.cfg.normalize.t2s,
    )
    ctx.store.write_segments(ctx.course.id, ep.idx, cleaned)


def stage_segment(ctx: Ctx) -> None:
    ep = ctx.episode
    manifest = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"]) or {}
    segments = ctx.store.read_segments(ctx.course.id, ep.idx)
    sections = build_sections(
        segments,
        manifest.get("chapters"),
        ep.duration_ms,
        window_ms=ctx.spec.window_ms,
        min_sections=ctx.cfg.segment.min_sections,
    )
    ctx.store.write_json(
        ctx.course.id,
        ep.idx,
        FILE_OF_STAGE["segment"],
        {"schema_version": 1, "sections": [s.to_dict() for s in sections]},
    )


def low_content_reason(segments: list[Segment], duration_ms: int) -> str | None:
    """判断这一集是否"没有可讲的内容"。返回原因，None 表示正常。

    旧规则是「段数 < 3 或覆盖率 < 20%」，太死板：
    一段 3 分钟的总结可能只有 2 段话，却完全能写出笔记；
    反过来，纯音乐视频可能存在几十段歌词碎片，段数不少但没有知识内容。
    现在以**有效文本量**为主判据，覆盖率只用来兜住"长时间几乎没说话"。
    """
    if not segments:
        return "未检测到语音"
    usable = [s for s in segments if "noise" not in s.flags]
    chars = sum(len(s.text) for s in usable)
    speech_ms = sum(max(0, s.end_ms - s.start_ms) for s in usable)
    coverage = speech_ms / duration_ms if duration_ms else 0.0
    if chars < 60:
        return f"有效文本仅 {chars} 字"
    if chars < 500 and coverage < 0.10:
        return f"有效文本 {chars} 字、语音覆盖率 {coverage * 100:.0f}%"
    return None


def stage_outline(ctx: Ctx) -> None:
    """先规划知识点结构，独立于时间轴章节和最终写作。"""
    ep = ctx.episode
    store = ctx.store
    segments = store.read_segments(ctx.course.id, ep.idx)
    sections_data = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["segment"]) or {}
    sections = [Section.from_dict(s) for s in sections_data.get("sections", [])]
    empty = {
        "content_type": "general",
        "note_title": ep.title,
        "learner_goal": "",
        "sections": [],
    }
    if (
        not segments
        or not sections
        or ctx.force_extractive
        or not ctx.cfg.llm.enabled
        or low_content_reason(segments, ep.duration_ms)
    ):
        store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["outline"], empty)
        return

    from ..summarize.author import _sample_for_plan, plan_note
    from ..summarize.sampling import plan_budget

    client = build_client(ctx.cfg.llm, session_id=f"transnote-{ctx.course.id}-{ep.id}-outline")
    if client is None:
        store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["outline"], empty)
        return
    try:
        # 与写作阶段保持同一份输入：过滤噪声后再规划，规划里的句子区间
        # 才能直接对上下游写作使用的句号编号。
        usable = [s for s in segments if "noise" not in s.flags] or segments
        profile_label = {
            "programming": "编程",
            "math": "数学",
            "language": "语言",
            "general": "通识",
        }.get(ctx.cfg.course_profile, "")
        course_map = ""
        try:
            from ..render.markdown import read_course_index

            course_map = read_course_index(ctx.cfg, ctx.course, before_idx=ep.idx)
        except Exception:
            course_map = ""
        total_chars = sum(len(s.text) for s in usable)
        max_chars = ctx.cfg.llm.max_transcript_chars
        budget = plan_budget(max_chars)
        plan_segments = usable if total_chars <= max_chars else _sample_for_plan(usable, budget)
        plan = plan_note(
            client,
            ctx.course.title,
            ep.title,
            plan_segments,
            profile_hint=profile_label,
            glossary=(ctx.cfg.asr.initial_prompt or "").strip(),
            course_map=course_map,
        )
        outline = plan.to_dict()
        # 规划也是付费调用；单独阶段需要自己的成本可见性。
        usage = getattr(client, "usage", None)
        if usage is not None:
            outline["usage"] = usage.to_dict()
        store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["outline"], outline)
        ctx.log(f"  知识点规划：{len(plan.sections)} 节")
    except Exception as e:
        # 规划失败不阻断：summarize 会再试一次（或走抽取式）。
        ctx.log(f"  知识点规划失败（{type(e).__name__}: {str(e)[:100]}），写作阶段回退")
        store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["outline"], empty)
    finally:
        client.close()


def stage_summarize(ctx: Ctx) -> None:
    """把逐章文本压成要点。失败一律降级，绝不让整集出不来。"""
    ep = ctx.episode
    segments = ctx.store.read_segments(ctx.course.id, ep.idx)
    data = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["segment"]) or {}
    sections = [Section.from_dict(s) for s in data.get("sections", [])]
    # 语音太少就别让模型硬编讲义——它会拿零星噪声编出几千字。
    reason = low_content_reason(segments, ep.duration_ms)
    if reason or not sections:
        if reason:
            ctx.log(f"  {reason}，判定为低内容，生成信息型笔记")
        else:
            ctx.log("  没有可用章节，生成信息型笔记")
        # 纯音乐 / 画面类视频：没有可讲的知识点，别让模型硬编一份讲义
        from ..util.timefmt import human_duration

        lines = [
            "> 本集未检测到语音内容，无法生成讲义笔记。",
            "",
            "可能属于纯音乐、画面展示、MV 或无声演示类视频。",
            "",
            f"- 时长：{human_duration(ep.duration_ms)}",
        ]
        if sections:
            lines.append(f"- 官方章节：{len(sections)} 个")
            lines.extend(f"  - {s.title}" for s in sections[:10])
        summary = NoteSummary(
            mode="empty",
            model="",
            note_title=ep.title,
            content_type="other",
            markdown="\n".join(lines),
        )
        ctx.store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["summarize"], summary.to_dict())
        return

    # 取帧阶段排在前面，画面里读到的文字在这里参与写作（纠正听错的产品名/符号）
    frames_data = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"]) or {}
    all_frames = list(frames_data.get("frames") or [])
    # 写作阶段补抓的帧标记 origin=summary；重跑 summarize 时只把 frames 阶段
    # 的帧当输入，避免上一次补抓的帧污染提示词和 max_per_episode 配额。
    prev_frames = [f for f in all_frames if str(f.get("origin") or "frames") != "summary"]
    visual = _visual_brief(prev_frames, include_images=ctx.cfg.render.inline_frames)
    if visual:
        ctx.log(f"  画面信息 {len(prev_frames)} 帧参与写作")

    outline_data = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["outline"]) or {}
    plan = None
    if outline_data.get("sections"):
        from ..summarize.schema import NotePlan

        plan = NotePlan.from_dict(outline_data)
        ctx.log(f"  使用独立规划：{len(plan.sections)} 个知识点")

    # 写作时模型可能再要一两帧（读到某处才发现文字不够），这里给它一个取帧器；
    # 新取的帧要并回 frames.json，否则渲染时看不到。
    grabber = None
    grab = None
    if ctx.cfg.frames.enabled and ctx.cfg.frames.mode == "agent":
        grabber = FrameGrabber(ctx, existing=prev_frames, origin="summary")
        grab = grabber.capture

    def _snapshot_summary_frames():
        if grabber is None:
            return []
        return [dict(f) for f in grabber.frames if str(f.get("origin") or "frames") == "summary"]

    def _restore_summary_frames(frames):
        if grabber is None:
            return
        seen = {str(f.get("image") or "") for f in grabber.frames}
        for frame in frames or []:
            image = str(frame.get("image") or "")
            if not image or image in seen:
                continue
            if not (ctx.store.root / image).is_file():
                continue
            grabber.frames.append(dict(frame))
            seen.add(image)

    glossary_text = ctx.cfg.asr.initial_prompt or ""
    visual_salt = hashlib.sha1(visual.encode("utf-8")).hexdigest()[:12]
    glossary_salt = hashlib.sha1(glossary_text.encode("utf-8")).hexdigest()[:12]
    frame_salt = hashlib.sha1(
        json.dumps(
            [(f.get("image"), f.get("at_ms")) for f in prev_frames],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()[:12]
    try:
        summary = summarize(
            ctx.cfg,
            ctx.course,
            ep,
            sections,
            segments,
            log=ctx.log,
            on_progress=ctx.progress,
            force_extractive=ctx.force_extractive,
            visual=visual,
            grab=grab,
            grab_many=(getattr(grabber, "capture_many", None) if grabber is not None else None),
            visual_getter=(lambda: _visual_full(grabber.frames if grabber else prev_frames)),
            plan=plan,
            partial_dir=ctx.store.episode_dir(ctx.course.id, ep.idx, create=True),
            partial_salt=(
                f"{ctx.cfg.llm.prompt_version}|{ctx.cfg.llm.model}|"
                f"{ctx.cfg.llm.write_tools}|{ctx.cfg.render.emoji_headings}|"
                f"{ctx.cfg.render.inline_frames}|{ctx.cfg.llm.reasoning_effort}|"
                f"{glossary_salt}|{visual_salt}|{frame_salt}"
            ),
            frame_snapshot=_snapshot_summary_frames,
            frame_restore=_restore_summary_frames,
        )
    finally:
        if grabber is not None:
            grabber.close()

    old_summary_frames = [f for f in all_frames if str(f.get("origin") or "frames") == "summary"]
    added = len(grabber.frames) - len(prev_frames) if grabber is not None else 0
    # frames.json["usage"] 只记 frames 阶段的视觉开销；写作补帧单独记在
    # summary_usage。这样重跑 summarize 时丢掉旧补帧，也不会把旧开销留在
    # 总量里，更不会覆盖 frames 阶段的真实用量。
    frames_usage = frames_data.get("usage") or {}
    summary_usage = {}
    if grabber is not None and added > 0:
        usage_fn = getattr(grabber, "usage_dict", None)
        if callable(usage_fn):
            summary_usage = usage_fn() or {}
    vision_usage = _merge_usage(frames_usage, summary_usage)
    if grabber is not None and (added > 0 or old_summary_frames):
        frames_data["frames"] = grabber.frames
        frames_data["usage"] = frames_usage
        frames_data["summary_usage"] = summary_usage
        ctx.store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"], frames_data)
        # frames.json 变了，artifacts 里 frames 阶段的 bytes/sha 也要跟着变。
        # 否则下次启动 is_fresh 会因大小对不上而重跑取帧，重新截图还可能把
        # 这里补取的图清掉，frames.json 与磁盘图片就错位了。
        _refresh_artifact(ctx, "frames")
        if added > 0:
            ctx.log(f"  写作时补取 {added} 帧")
        kept = {str(f.get("image") or "") for f in grabber.frames}
        for frame in old_summary_frames:
            image = str(frame.get("image") or "")
            if not image or image in kept:
                continue
            try:
                (ctx.store.root / image).unlink(missing_ok=True)
            except OSError:
                pass
        if old_summary_frames:
            ctx.log(f"  清理上次 summarize 补帧 {len(old_summary_frames)} 帧")
    summary.usage["vision"] = vision_usage

    # 写作模型有时不复制图片行：按规划知识点确定性补一张，保证正文里
    # 至少能看到关键电路图/表格/界面，而不是全堆在文末。
    if ctx.cfg.render.inline_frames and plan is not None and summary.markdown.strip():
        from ..summarize.figures import inline_frame_images

        summary.markdown, inlined = inline_frame_images(
            summary.markdown,
            grabber.frames if grabber is not None else prev_frames,
            plan,
            segments,
            max_chars=ctx.cfg.llm.max_transcript_chars,
        )
        if inlined:
            ctx.log(f"  正文内联 {inlined} 张截图")

    ctx.store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["summarize"], summary.to_dict())
    # 只有真正由 LLM 完整生成、且没有失败组时才清组级断点。
    # 降级成抽取式或部分组失败时保留，下一次仍可接着写。
    if summary.mode == "llm" and not summary.usage.get("part_failures"):
        try:
            (ctx.store.episode_dir(ctx.course.id, ep.idx) / "summary.groups.json").unlink(missing_ok=True)
        except OSError:
            pass


def _refresh_artifact(ctx: Ctx, stage: str) -> None:
    """产物被当前阶段改写后，同步 artifacts 表的大小/哈希（键不变）。

    优先只更新"当前配置指纹"对应的一行；旧配置的登记保持陈旧，这样用户
    把配置改回去时 frames 阶段仍会重跑，不会误用另一套配置产出的图。
    """
    try:
        fp = json.dumps(
            ctx.cfg.stage_fingerprint().get(stage, {}),
            sort_keys=True,
            ensure_ascii=False,
        )
        rows = ctx.db.conn.execute(
            "SELECT key, path, config_fp FROM artifacts WHERE episode_id = ? AND stage = ? AND config_fp = ?",
            (ctx.episode.id, stage, fp),
        ).fetchall()
        if not rows:
            # 测试或早期版本没有记录指纹时，退回按 episode/stage 更新。
            rows = ctx.db.conn.execute(
                "SELECT key, path, config_fp FROM artifacts WHERE episode_id = ? AND stage = ?",
                (ctx.episode.id, stage),
            ).fetchall()
        for row in rows:
            path = ctx.store.root / row["path"]
            if path.is_file():
                ctx.store.record(ctx.db, row["key"], ctx.episode.id, stage, path, row["config_fp"])
    except Exception as e:
        # 记账失败不该让整集笔记失败；最坏只是下次多跑一次 frames。
        log = getattr(ctx, "log", None)
        if log:
            log(f"  产物登记更新失败（{type(e).__name__}: {str(e)[:100]}）")


FRAME_CHUNK_MS = 20 * 60 * 1000


def _frame_chunks(
    segments: list[Segment],
    duration_ms: int,
    sections: list[Section] | None = None,
) -> list[tuple[list[Segment], int, int]]:
    """长课按约 20 分钟切块选帧，并尽量把边界对齐到章节起点。"""
    if not segments or duration_ms <= 45 * 60 * 1000:
        return [(segments, 0, max(0, duration_ms))]
    section_starts = sorted({int(s.start_ms) for s in (sections or []) if 0 < int(s.start_ms) < duration_ms})
    chunks: list[tuple[list[Segment], int, int]] = []
    start = 0
    while start < duration_ms:
        target = start + FRAME_CHUNK_MS
        end = min(duration_ms, target)
        if section_starts:
            # 章首落在目标 ±20% 内时吸附过去，避免一章被硬劈成两半。
            near = [
                b
                for b in section_starts
                if start + FRAME_CHUNK_MS * 0.8 <= b <= target + FRAME_CHUNK_MS * 0.2
            ]
            if near:
                end = min(near, key=lambda b: abs(b - target))
        part = [s for s in segments if s.end_ms > start and s.start_ms < end]
        if part:
            chunks.append((part, start, end))
        start = end
    return chunks


def _share_frame_budget(remaining: int, left: int) -> int:
    """给当前段分预算，同时给后面的段至少留 1 帧，避免尾段饿死。"""
    if remaining <= 0 or left <= 0:
        return 0
    even = max(1, round(remaining / left))
    reserve = remaining - (left - 1)
    return max(1, min(remaining, reserve, even))


def stage_frames(ctx: Ctx) -> None:
    """按需截取画面并转成文字；失败不影响整集，最差只是没有截图。

    挑帧有两种方式：
    - agent（默认）：模型读转写、调 grab_frame，看完画面文字再决定要不要继续；
    - keywords：固定词表，模型不支持工具调用时自动退回。

    最终以"模型/规则要的那几帧"为准落盘；agent 取了又放弃的图会删掉。
    """
    ep = ctx.episode
    store = ctx.store
    cfg = ctx.cfg
    data: dict = {"enabled": bool(cfg.frames.enabled), "mode": cfg.frames.mode, "frames": []}
    if not cfg.frames.enabled:
        store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"], data)
        return

    segments = store.read_segments(ctx.course.id, ep.idx)
    sections_data = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["segment"]) or {}
    sections = [Section.from_dict(s) for s in sections_data.get("sections", [])]
    duration_ms = ep.duration_ms or (segments[-1].end_ms if segments else 0)

    grabber = FrameGrabber(ctx)
    try:
        requests: list[FrameRequest] | None = None
        if cfg.frames.mode == "agent" and grabber.client is not None and cfg.llm.vision_model:
            try:
                chunks = _frame_chunks(segments, duration_ms, sections)
                if len(chunks) == 1:
                    requests = agent_frame_plan(
                        grabber.client,
                        course=ctx.course.title,
                        episode=ep.title,
                        segments=segments,
                        sections=sections,
                        duration_ms=duration_ms,
                        window_start_ms=0,
                        window_end_ms=duration_ms,
                        inline_transcript=True,
                        grab=grabber.capture,
                        grab_many=grabber.capture_many,
                        max_frames=cfg.frames.max_per_episode,
                        min_gap_ms=cfg.frames.min_gap_ms,
                        max_steps=cfg.frames.agent_max_steps,
                        log=ctx.log,
                    )
                else:
                    # 长课分段选帧：约 20 分钟一块，优先对齐章节起点。
                    # 本段转写直接内嵌，避免模型反复 read_transcript 造成
                    # O(N²) 输入 token 和尾部段落被轮数上限截断。
                    ctx.log(f"  长课分 {len(chunks)} 段选帧")
                    requests = []
                    remaining = cfg.frames.max_per_episode
                    unsupported = False
                    for ci, (part, c_start, c_end) in enumerate(chunks, start=1):
                        if remaining <= 0:
                            break
                        left = len(chunks) - ci + 1
                        budget = _share_frame_budget(remaining, left)
                        part_sections = [s for s in sections if s.end_ms > c_start and s.start_ms < c_end]
                        before_ids = {id(f) for f in grabber.frames}
                        sub = agent_frame_plan(
                            grabber.client,
                            course=ctx.course.title,
                            episode=ep.title,
                            segments=part,
                            sections=part_sections,
                            duration_ms=c_end,
                            window_start_ms=c_start,
                            window_end_ms=c_end,
                            inline_transcript=True,
                            grab=grabber.capture,
                            grab_many=grabber.capture_many,
                            max_frames=budget,
                            min_gap_ms=cfg.frames.min_gap_ms,
                            max_steps=cfg.frames.agent_max_steps,
                            log=ctx.log,
                        )
                        if sub is None:
                            unsupported = True
                            break
                        wanted = {int(r.at_ms) for r in sub}
                        # 本段 agent 抓了但收尾时丢弃的帧，不能占着单集配额；
                        # 删图和记录，把预算留给后面的章节。
                        for frame in list(grabber.frames):
                            if id(frame) in before_ids or int(frame["at_ms"]) in wanted:
                                continue
                            path = ctx.store.root / str(frame.get("image") or "")
                            try:
                                path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            grabber.frames.remove(frame)
                        if sub:
                            requests.extend(sub)
                            remaining -= len(sub)
                        if ci < len(chunks):
                            ctx.log(f"  第 {ci}/{len(chunks)} 段选帧：{len(sub)} 帧（剩余预算 {remaining}）")
                    if unsupported:
                        requests = None
                        ctx.log("  分段选帧遇到不支持工具的模型，改用关键词规则")
            except Exception as e:  # 规划失败不该让整集没图，退回词表
                ctx.log(f"  取帧规划失败（{type(e).__name__}: {str(e)[:100]}），改用关键词规则")
                requests = None

        if requests is None:
            requests = pick_frame_requests(
                segments,
                sections,
                max_frames=cfg.frames.max_per_episode,
                min_gap_ms=cfg.frames.min_gap_ms,
            )
            if not requests:
                ctx.log("  未发现需要看画面的位置，跳过截图")
                store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"], data)
                return
            try:
                grabber.ensure_streams()
            except TransNoteError as e:
                ctx.log(f"  取视频流失败，跳过截图：{e.message}")
                store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"], data)
                return
            for req in requests:
                try:
                    grabber.capture(req.at_ms, req.cue)
                except Exception as e:  # 单帧失败不影响其它帧
                    ctx.log(f"  取帧 {ms_to_ts(req.at_ms)} 失败（{type(e).__name__}），跳过")
    finally:
        grabber.close()

    captured = grabber.frames
    if not captured:
        if cfg.frames.mode == "agent":
            ctx.log("  模型判断这一集不需要看画面")
        store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"], data)
        return

    # 只保留"最终要的帧"：agent 可能取了几帧又放弃，图留在盘上会让人误会。
    # 到这里 requests 一定不是 None：agent 返回 None/抛异常都会走上面的
    # keyword 降级并重新赋值，没有可取的帧时也已提前 return。
    wanted = {int(r.at_ms) for r in requests}
    # keywords 模式的请求时间没有经过 FrameGrabber 的 duration-500 钳制，
    # 尾帧会被写成 29.5s 而 wanted 里还是 30s，随后被静默删掉。
    wanted |= {grabber._clamp_at(int(r.at_ms)) for r in requests}
    frames = [c for c in captured if c["at_ms"] in wanted]
    if len(frames) < len(captured):
        ctx.log(
            f"  截图 {len(captured)} 张，画面重复或未被最终选用 {len(captured) - len(frames)} 张，"
            f"保留 {len(frames)} 帧"
        )
    keep = {c["image"].rsplit("/", 1)[-1] for c in frames}
    for img in grabber._dir.glob("frame_*.jpg"):
        if img.name not in keep:
            img.unlink(missing_ok=True)

    data["frames"] = frames
    data["usage"] = grabber.usage_dict()
    store.write_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"], data)


def stage_render(ctx: Ctx) -> None:
    ep = ctx.episode
    store = ctx.store
    manifest = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"]) or {}
    doc_data = manifest.get("subtitle")
    if doc_data:
        doc = SubtitleDoc.from_dict(doc_data)
    else:
        # 全文 ASR：没有原始字幕，用清洗后的段落反推 coverage，避免 frontmatter 显示 0%
        segs = store.read_segments(ctx.course.id, ep.idx)
        doc = SubtitleDoc(
            source="asr",
            lan=ctx.cfg.asr.language,
            is_machine=False,
            cues=[Cue(s.start_ms, s.end_ms, s.text) for s in segs],
            duration_ms=ep.duration_ms,
        )
    sections_data = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["segment"]) or {}
    sections = [Section.from_dict(s) for s in sections_data.get("sections", [])]
    segments = store.read_segments(ctx.course.id, ep.idx)

    summary_data = store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["summarize"])
    summary = NoteSummary.from_dict(summary_data) if summary_data else None
    frames_data = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["frames"]) or {}
    frames = frames_data.get("frames") or []

    md = render_note(
        ctx.course,
        ep,
        doc,
        segments,
        sections,
        ctx.cfg,
        summary=summary,
        frames=frames,
        log=ctx.log,
    )
    store.write_text(ctx.course.id, ep.idx, FILE_OF_STAGE["render"], md)


HANDLERS = {
    "acquire": stage_acquire,
    "transcribe": stage_transcribe,
    "normalize": stage_normalize,
    "segment": stage_segment,
    "outline": stage_outline,
    "summarize": stage_summarize,
    "frames": stage_frames,
    "render": stage_render,
}

# 启动时校验声明与处理器一致，避免新增 stage 只改一处。
assert set(HANDLERS) == set(STAGES)
assert {s.name for s in STAGE_SPECS} == set(STAGES)
