"""视觉取帧与画面转文字。

从 pipeline/stages.py 抽出：FrameGrabber、视觉 Prompt、画面摘要/完整文本。
阶段层只负责编排；这里负责 ffmpeg 抓图、dHash 预去重、并发视觉调用与用量。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from ..domain.models import Section
from ..errors import ErrorCode, TransNoteError
from ..llm.client import Usage, build_client
from ..pipeline.spec import FILE_OF_STAGE
from ..source.media import frame_dhash, grab_frame
from ..source.resolve import page_url
from ..source.ytdlp_adapter import get_streams
from ..util.timefmt import ms_to_ts
from .frames import FrameSkipped, section_at

if TYPE_CHECKING:
    from ..pipeline.stages import Ctx


# 视觉模型"这帧没有可读信息"的几种说法。落盘时统一存空串，但旧
# frames.json 里可能还留着原文，所以读取侧也兼容。
_NO_VISUAL_INFO = (
    "（画面里没有可读信息",
    "（画面没有可读信息",
    "画面里没有可读信息",
    "无有效画面信息",
)


def _no_visual_info(text: str) -> bool:
    return any(text.startswith(p) for p in _NO_VISUAL_INFO)


def _same_screen_hash(a: str, b: str, *, threshold: int = 1) -> bool:
    """64 位 dHash 的汉明距离；阈值取小一些，避免把改了公式的 PPT 误判成同页。"""
    if not a or not b or len(a) != len(b):
        return False
    try:
        distance = (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return False
    return distance <= threshold


def _merge_usage(*items: dict | None) -> dict:
    out = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "retries": 0}
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in out:
            try:
                out[key] += int(item.get(key) or 0)
            except (TypeError, ValueError):
                pass
    return out


def _visual_full(frames: list[dict]) -> str:
    """事实核查用：保留每帧完整画面文字，不做 320 字截断。"""
    lines: list[str] = []
    for f in frames:
        text = (f.get("text") or "").strip()
        if not text or _no_visual_info(text):
            continue
        at = int(f.get("at_ms") or 0)
        lines.append(f"[{ms_to_ts(at)}] {text}")
    return "\n".join(lines)


def _visual_brief(
    frames: list[dict],
    total_limit: int | None = None,
    each_limit: int = 1200,
    *,
    include_images: bool = False,
) -> str:
    """把截图文字压成一段能塞进写作提示词的摘要。

    按帧数均分预算，而不是“前面的帧吃完、后面的帧全丢”：20 帧时每帧约 300 字，
    至少保证后半节课的画面也能露脸。超长时只截断最后一帧，不直接 break。
    帧数多时预算自动放大，长课不会只能看到前十几帧。

    `include_images=True` 时给每帧附一行 Markdown 图片，写作模型可以直接把
    相关截图放进正文；事实核查仍用纯文字版本，避免图片路径被当成证据。
    """
    if not frames:
        return ""
    if total_limit is None:
        # 12 帧以内维持 6000；更多帧按每帧 360 字放大，上限 24000。
        total_limit = min(24000, max(6000, len(frames) * 360))
    per = max(120, min(each_limit, total_limit // max(1, len(frames))))
    lines: list[str] = []
    used = 0
    for f in frames:
        # 保留代码缩进和表格换行；压成一行会让写作模型丢掉公式后半段。
        text = (f.get("text") or "").strip()
        if not text or _no_visual_info(text):
            continue
        at = int(f.get("at_ms") or 0)
        line = f"[{ms_to_ts(at)}] {text[:per]}"
        remain = total_limit - used
        if remain <= 0:
            break
        if len(line) > remain:
            line = line[:remain]
        lines.append(line)
        used += len(line) + 1
        if include_images and f.get("image"):
            name = Path(str(f.get("image"))).name
            tail = f"\n  可内联截图：![画面 {ms_to_ts(at)}](frames/{name})"
            lines.append(tail)
            used += len(tail) + 1
    return "\n".join(lines)


class FrameGrabber:
    """取一帧 + 画面转文字。取帧阶段和写作阶段共用。

    写作阶段也可能再取一两帧（模型写到某处才发现需要看画面）。这些帧必须并进
    `frames.json`，否则渲染时看不到——所以把"取帧"从函数闭包提升成对象。
    """

    def __init__(self, ctx: Ctx, existing: list[dict] | None = None, *, origin: str = "frames") -> None:
        self.ctx = ctx
        self.frames: list[dict] = [dict(x) for x in (existing or [])]
        self.origin = origin
        self._streams = None
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._vision_seq = 0
        self._owned_usage = Usage()
        # 测试里常用 SimpleNamespace，未必带 id；退到 idx 即可，session 只要求稳定。
        course_key = getattr(ctx.course, "id", "course")
        episode_key = getattr(ctx.episode, "id", None) or getattr(ctx.episode, "idx", "ep")
        self._course_key = course_key
        self._episode_key = episode_key
        self._client = build_client(ctx.cfg.llm, session_id=f"transnote-{course_key}-{episode_key}")
        self._dir = ctx.store.episode_dir(ctx.course.id, ctx.episode.idx, create=True) / "frames"
        self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def client(self):
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def usage_dict(self) -> dict:
        total = Usage()
        usage = getattr(self._client, "usage", None) if self._client is not None else None
        if usage is not None:
            total.add(usage)
        total.add(self._owned_usage)
        return total.to_dict()

    def _say(self, msg: str) -> None:
        # 并发视觉调用会同时写日志：加锁避免两行日志互相插进对方。
        with self._log_lock:
            self.ctx.log(msg)

    def ensure_streams(self):
        if self._streams is None:
            url = page_url(self.ctx.course, self.ctx.episode.idx)
            self._streams = get_streams(url, self.ctx.cfg.source.cookie.file)
        return self._streams

    def _duplicate(self, at_ms: int) -> dict | None:
        gap = max(2000, self.ctx.cfg.frames.min_gap_ms)
        for f in self.frames:
            if abs(int(f["at_ms"]) - at_ms) < gap:
                return f
        return None

    def _similar_frame(self, phash: str) -> dict | None:
        """在本集已抓到的帧里找视觉上几乎相同的一帧（含旧 frames.json 的帧）。"""
        if not phash:
            return None
        for frame in self.frames:
            other = str(frame.get("phash") or "")
            if not other:
                image = str(frame.get("image") or "")
                path = self.ctx.store.root / image if image else None
                if path is not None and path.is_file():
                    other = frame_dhash(path)
                    if other:
                        frame["phash"] = other
            if _same_screen_hash(phash, other):
                return frame
        return None

    def _sections(self) -> list[Section]:
        sections_data = (
            self.ctx.store.read_json(self.ctx.course.id, self.ctx.episode.idx, FILE_OF_STAGE["segment"]) or {}
        )
        return [Section.from_dict(s) for s in sections_data.get("sections", [])]

    def _vision_text(
        self,
        out: Path,
        at_ms: int,
        sec: Section | None,
        reason: str,
        *,
        client=None,
    ) -> tuple[str, float, bool]:
        """调视觉模型读一张图；并发时每次用独立 client，避免看门狗互杀。

        返回 (画面文字, 耗时秒, 是否明确无有效信息)。最后一项用于把空白帧
        从 max_frames 预算里剔除；视觉调用失败时不算空白，保留图片。
        """
        cfg = self.ctx.cfg
        if not cfg.llm.vision_model:
            return "", 0.0
        owned = False
        if client is None:
            with self._lock:
                self._vision_seq += 1
                seq = self._vision_seq
            client = build_client(
                cfg.llm,
                session_id=(f"transnote-{self._course_key}-{self._episode_key}-vision-{seq}"),
            )
            owned = True
        if client is None:
            return "", 0.0, False
        started = time.monotonic()
        text = ""
        no_info = False
        try:
            raw = client.chat_vision(
                VISION_SYSTEM,
                VISION_PROMPT.format(
                    ts=ms_to_ts(at_ms),
                    section=sec.title if sec else "（无章节）",
                    cue=reason or "模型判断需要看画面",
                ),
                [out],
                max_tokens=cfg.frames.vision_max_tokens,
                model=cfg.llm.vision_model,
            ).strip()
            # "这帧没有可读信息"不存进 frames.json：正文摘要和渲染都会
            # 把它当噪声跳过，存空串让两边判据一致。
            if raw and not _no_visual_info(raw):
                text = raw
            else:
                no_info = bool(raw)
        except Exception as e:
            self._say(f"  画面转文字失败（{type(e).__name__}: {str(e)[:100]}），只保留图片")
        finally:
            if owned and client is not None:
                usage = getattr(client, "usage", None)
                if usage is not None:
                    with self._lock:
                        self._owned_usage.add(usage)
                client.close()
        return text, time.monotonic() - started, no_info

    def _append(
        self,
        at_ms: int,
        reason: str,
        sec: Section | None,
        out: Path,
        text: str,
        grab_s: float,
        vision_s: float,
        *,
        include_image: bool,
        phash: str = "",
    ) -> str:
        entry = {
            "at_ms": at_ms,
            "section_idx": sec.idx if sec else 0,
            "section_title": sec.title if sec else "",
            "cue": reason or "模型判断需要看画面",
            "reason": reason,
            "image": self.ctx.store.rel(out),
            "text": text,
            "origin": self.origin,
        }
        if phash:
            entry["phash"] = phash
        with self._lock:
            self.frames.append(entry)
            count = len(self.frames)
        self._say(
            f"  取帧 {count}：{ms_to_ts(at_ms)}"
            f"（抓图 {grab_s:.0f}s + 转文字 {vision_s:.0f}s；{reason or '—'}）"
        )
        body = text or "（画面里没有可读信息）"
        if include_image:
            # 写作阶段把这一行原样放进相关段落；render_note 会跳过已在正文
            # 引用的帧，避免“正文一张 + 文末画面摘录又一张”的重复。
            body += f"\n\n![画面 {ms_to_ts(at_ms)}](frames/{out.name})"
        return body

    def _clamp_at(self, at_ms: int) -> int:
        """帧时间限制在视频范围内；30:30 的课请求 30:30 会让 ffmpeg 越界。"""
        at = max(0, int(at_ms))
        duration = int(getattr(self.ctx.episode, "duration_ms", 0) or 0)
        if duration > 0:
            at = min(at, max(0, duration - 500))
        return at

    def capture(self, at_ms: int, reason: str = "", *, include_image: bool = False) -> str:
        """取帧。时间带内已有帧时抛 FrameSkipped（不是错误，是"不用重复取"）。

        `include_image=True` 只给写作阶段：返回画面文字 + 一行可直接放进正文的
        Markdown 图片；取帧规划阶段只要文字，不需要图片标记。
        """
        at_ms = self._clamp_at(at_ms)
        cfg = self.ctx.cfg
        with self._lock:
            # 上限是"这一集总共几张"，写作阶段补取也算数——否则界面填的 2 帧会被突破
            if len(self.frames) >= cfg.frames.max_per_episode:
                raise FrameSkipped(f"已达截图上限 {cfg.frames.max_per_episode} 帧，不再取。")
            hit = self._duplicate(at_ms)
        if hit is not None:
            raise FrameSkipped(
                f"这一带已经取过（{ms_to_ts(int(hit['at_ms']))}）：{(hit.get('text') or '')[:300]}"
            )
        streams = self.ensure_streams()
        if not streams.video_url:
            raise TransNoteError(ErrorCode.SOURCE_ERROR, "没有可用的视频流")

        # 文件名按时间点生成，而不是按"当前是第几张"递增。
        # agent 可能取了又丢弃，列表长度会回退；用序号命名会让写作阶段补取
        # 的帧覆盖同名旧图，而 frames.json 里两条记录指向同一张图。
        out = self._dir / f"frame_{at_ms:09d}.jpg"
        grab_started = time.monotonic()
        grab_frame(
            streams.video_url,
            at_ms,
            out,
            width=cfg.frames.width,
            quality=cfg.frames.jpeg_quality,
            proxy=cfg.source.proxy,
            timeout_s=60,
        )
        grab_s = time.monotonic() - grab_started
        phash = frame_dhash(out)
        with self._lock:
            similar = self._similar_frame(phash)
        if similar is not None:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
            raise FrameSkipped(f"这一帧和 {ms_to_ts(int(similar['at_ms']))} 画面几乎相同，跳过视觉转写。")
        sec = section_at(self._sections(), at_ms)
        text, vision_s, no_info = self._vision_text(out, at_ms, sec, reason, client=self._client)
        if no_info:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
            raise FrameSkipped("画面没有有效信息，不占用帧数")
        return self._append(
            at_ms,
            reason,
            sec,
            out,
            text,
            grab_s,
            vision_s,
            include_image=include_image,
            phash=phash,
        )

    def capture_many(self, items: list[tuple[int, str]], *, include_image: bool = False) -> list[str]:
        """批量取帧：截图串行，视觉转文字并发。

        返回与 items 等长的结果列表；重复/超限的项返回提示文字，不抛异常，
        方便模型在一次工具调用里看到哪几帧没取。
        """
        cfg = self.ctx.cfg
        results = [""] * len(items)
        jobs: list[tuple[int, int, str, Path, Section | None]] = []
        reserved: list[int] = []
        gap = max(2000, int(cfg.frames.min_gap_ms))
        with self._lock:
            for i, (at_ms, reason) in enumerate(items):
                at_ms = self._clamp_at(at_ms)
                if len(self.frames) + len(jobs) >= cfg.frames.max_per_episode:
                    results[i] = f"已达截图上限 {cfg.frames.max_per_episode} 帧，不再取。"
                    continue
                if any(abs(at_ms - other) < gap for other in reserved):
                    results[i] = f"这一批里 {ms_to_ts(at_ms)} 附近已经取过，跳过。"
                    continue
                hit = self._duplicate(at_ms)
                if hit is not None:
                    results[i] = (
                        f"这一带已经取过（{ms_to_ts(int(hit['at_ms']))}）：{(hit.get('text') or '')[:300]}"
                    )
                    continue
                reserved.append(at_ms)
                jobs.append((i, at_ms, reason, self._dir / f"frame_{at_ms:09d}.jpg", None))
        if not jobs:
            return results

        streams = self.ensure_streams()
        if not streams.video_url:
            raise TransNoteError(ErrorCode.SOURCE_ERROR, "没有可用的视频流")
        sections = self._sections()
        jobs = [(i, at, reason, out, section_at(sections, at)) for i, at, reason, out, _sec in jobs]
        workers = max(1, min(int(cfg.frames.vision_concurrency), len(jobs)))
        if len(jobs) > 1:
            self._say(f"  画面转文字并发 {workers} 路")
        executor = ThreadPoolExecutor(max_workers=workers)
        pending: list[tuple[int, int, str, Path, Section | None, float, object, str]] = []
        pending_hashes: list[tuple[str, int]] = []
        try:
            for i, at, reason, out, sec in jobs:
                started = time.monotonic()
                try:
                    grab_frame(
                        streams.video_url,
                        at,
                        out,
                        width=cfg.frames.width,
                        quality=cfg.frames.jpeg_quality,
                        proxy=cfg.source.proxy,
                        timeout_s=60,
                    )
                except Exception as e:
                    results[i] = f"ERROR: 取帧失败（{type(e).__name__}: {e}）"
                    self._say(f"  取帧 {ms_to_ts(at)} 失败（{type(e).__name__}），跳过")
                    continue
                grab_s = time.monotonic() - started

                # 先做感知哈希预去重：同一页 PPT / 黑屏在调视觉模型前就跳过。
                phash = frame_dhash(out)
                with self._lock:
                    similar = self._similar_frame(phash)
                duplicate_at = int(similar["at_ms"]) if similar is not None else None
                if duplicate_at is None and phash:
                    for other_hash, other_at in pending_hashes:
                        if _same_screen_hash(phash, other_hash):
                            duplicate_at = other_at
                            break
                if duplicate_at is not None:
                    try:
                        out.unlink(missing_ok=True)
                    except OSError:
                        pass
                    results[i] = f"这一帧和 {ms_to_ts(duplicate_at)} 画面几乎相同，跳过视觉转写。"
                    continue
                pending_hashes.append((phash, at))
                future = executor.submit(self._vision_text, out, at, sec, reason, client=None)
                pending.append((i, at, reason, out, sec, grab_s, future, phash))
            for i, at, reason, out, sec, grab_s, future, phash in pending:
                text, vision_s, no_info = future.result()
                if no_info:
                    try:
                        out.unlink(missing_ok=True)
                    except OSError:
                        pass
                    results[i] = "画面没有有效信息，未计入帧数"
                    continue
                results[i] = self._append(
                    at,
                    reason,
                    sec,
                    out,
                    text,
                    grab_s,
                    vision_s,
                    include_image=include_image,
                    phash=phash,
                )
        finally:
            executor.shutdown(wait=True)
        return results


VISION_SYSTEM = "你是课程视频截图的信息提取器。只提取画面中确实存在的信息，不要根据章节标题猜测。"

VISION_PROMPT = """这是课程视频在 {ts} 的截图，所属章节「{section}」，触发线索「{cue}」。

请按画面实际内容输出：
- 公式/推导：用 LaTeX（行内 $...$，独立成行 $$...$$）
- 代码：保留缩进，放进 ``` 代码块，并标注语言；只转写画面里可见的代码
- 表格：用 Markdown 表格完整还原行列；看不清的格子写 `[模糊]`
- 图表：说明坐标轴、趋势、关键数值
- 表格/文字：忠实转写要点
- 忽略 IDE 侧边栏、浏览器标签、B 站水印、鼠标指针等无关界面
- 画面遮挡、模糊或只露出一半时，明确写 `[模糊]` 或 `[被遮挡]`，严禁按章节标题/线索脑补

如果画面没有有效信息（例如纯人脸、空白 PPT），只回答：无有效画面信息。"""
