"""流水线执行器：阶段编排、幂等、重试、断点恢复。

「恢复」不是重跑，而是**重新判断哪些已经做完了**。
启动时先 reset 掉租约过期的 job，再让每个阶段自己去看产物在不在。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config
from ..domain.models import Course, Episode
from ..errors import ErrorCode, TransNoteError
from ..source.bili_api import BiliClient
from ..source.resolve import build_course, page_url, parse_target, resolve_cid_from_web
from ..store.artifacts import ArtifactStore, artifact_key
from ..store.db import Database
from ..util.ratelimit import Backoff, RateLimiter
from .spec import STAGE_BY_NAME
from .stages import FILE_OF_STAGE, HANDLERS, STAGES, Ctx

LogFn = Callable[[str], None]
ProgressFn = Callable[[float, str], None]
EpisodeProgressFn = Callable[[int, float, str], None]
"""进度回调：`ProgressFn` 是旧的两参接口；`EpisodeProgressFn` 额外带分集号，
用于 Web 并发时把不同 worker 的阶段进度路由到各自的进度槽。
"""


@dataclass
class EpisodeResult:
    idx: int
    title: str
    status: str  # done | failed | cancelled
    stages_done: list[str] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    """错误码单独给出来：界面要据此显示人话提示，别去正则解析 error 文案。"""


@dataclass
class RunReport:
    course: Course
    results: list[EpisodeResult] = field(default_factory=list)

    @property
    def done(self) -> int:
        return sum(1 for r in self.results if r.status == "done")

    @property
    def failed(self) -> list[EpisodeResult]:
        return [r for r in self.results if r.status == "failed"]


def _fp(cfg: Config, stage: str) -> str:
    payload = cfg.stage_fingerprint().get(stage, {})
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def _make_episodes(course: Course) -> list[Episode]:
    eps: list[Episode] = []
    for p in course.pages:
        bvid = p.bvid or course.bvid
        eps.append(
            Episode(
                id=f"{course.id}_p{p.page:03d}",
                course_id=course.id,
                idx=p.page,
                bvid=bvid,
                cid=p.cid,
                title=p.title,
                duration_ms=p.duration_ms,
                page_url=page_url(course, p.page),
            )
        )
    return eps


def stage_key(ctx: Ctx, stage: str, prev: str, dep_keys: dict[str, str] | None = None) -> str:
    """算一个阶段的幂等键；下游键包含 `requires` 声明的上游键。"""
    fp = _fp(ctx.cfg, stage)
    # 手动导入的字幕必须参与指纹：否则先用 --subtitle-file 跑过一遍，
    # 之后直接抓取时会误判"已存在"而复用旧产物。
    if stage == "acquire" and ctx.subtitle_file:
        p = ctx.subtitle_file
        try:
            stamp = p.stat().st_mtime_ns
        except OSError:
            stamp = 0
        fp += f"|manual:{p.name}:{stamp}"
    # 抽取式摘要是"降级产物"，不能冒充大模型结果被长期缓存
    if stage == "summarize":
        fp += f"|extractive={ctx.force_extractive}"
    if dep_keys is not None:
        spec = STAGE_BY_NAME[stage]
        upstream = "|".join(dep_keys.get(dep, "") for dep in spec.requires)
    else:
        # 旧调用/测试仍可传单个 prev；保留兼容。
        upstream = prev
    return artifact_key(ctx.episode.bvid, ctx.episode.cid, stage, f"{fp}|{upstream}")


def stage_plan(ctx: Ctx) -> list[tuple[str, str]]:
    """按依赖顺序串出每个阶段的幂等键（测试/诊断用）。

    下游的键只包含 `spec.requires` 声明的上游键，不再无脑包含前一个阶段：
    只改 frames 不会让 outline 失效，只改 outline 不会让 frames 失效。
    """
    plan: list[tuple[str, str]] = []
    keys: dict[str, str] = {}
    for stage in STAGES:
        key = stage_key(ctx, stage, "", keys)
        keys[stage] = key
        plan.append((stage, key))
    return plan


def _downstream_stages(from_stage: str | None) -> set[str]:
    """沿 StageSpec.requires 求 from_stage 的传递下游（含自身）。"""
    if not from_stage:
        return set()
    forced = {from_stage}
    changed = True
    while changed:
        changed = False
        for name, spec in STAGE_BY_NAME.items():
            if name in forced:
                continue
            if any(dep in forced for dep in spec.requires):
                forced.add(name)
                changed = True
    return forced


def refresh_glossary_from_acquire(ctx: Ctx, *, base_cfg: Config | None = None) -> None:
    """采集到字幕后，把课程专名补进术语表。

    字幕是这门课自己的用词，比外部通用表更贴近 ASR 的上下文。
    必须在 acquire 之后、transcribe 之前改 cfg：transcribe 的幂等键会包含
    最终术语表，改了术语表不会错误复用旧转写。
    """
    if ctx.cfg.asr.glossary_mode not in {"subtitle", "title+subtitle"}:
        return
    manifest = ctx.store.read_json(ctx.course.id, ctx.episode.idx, FILE_OF_STAGE["acquire"]) or {}
    cues = (manifest.get("subtitle") or {}).get("cues") or []
    if not cues:
        return
    base_cfg = base_cfg or ctx.cfg
    base = base_cfg.asr.initial_prompt or ""
    texts = [str(c.get("text") or "") for c in cues if isinstance(c, dict)]
    from ..course_profile import augment_glossary_from_subtitles

    merged = augment_glossary_from_subtitles(base, ctx.course.title, ctx.episode.title, texts)
    if merged == base:
        return
    data = base_cfg.model_dump()
    data["base_dir"] = str(base_cfg.base_dir)
    data["asr"] = {**data["asr"], "initial_prompt": merged}
    ctx.cfg = Config(**data)
    before = len([x for x in base.split("、") if x])
    after = len([x for x in merged.split("、") if x])
    ctx.log(f"  术语表：从字幕补充 {after - before} 项（{after} 项）")


def _run_stage(ctx: Ctx, stage: str, key: str, *, force: bool) -> bool:
    """返回 True 表示真的执行了，False 表示命中缓存跳过。"""
    ep = ctx.episode
    path = ctx.store.path(ctx.course.id, ep.idx, FILE_OF_STAGE[stage])

    if not force and ctx.store.is_fresh(ctx.db, key, path):
        job = ctx.db.get_job(ep.id, stage)
        if job is None or job["status"] != "done":
            ctx.db.ensure_jobs(ep.id, [stage])
            ctx.db.finish_job(ep.id, stage, "done")
        return False

    ctx.db.ensure_jobs(ep.id, [stage])
    ctx.db.start_job(ep.id, stage)
    original_progress = ctx.progress
    last_renew = [0.0]

    def _progress_with_lease(frac: float, msg: str) -> None:
        now = time.monotonic()
        if now - last_renew[0] >= 120:
            last_renew[0] = now
            try:
                ctx.db.renew_job(ep.id, stage)
            except Exception:
                pass
        original_progress(frac, msg)

    ctx.progress = _progress_with_lease
    try:
        HANDLERS[stage](ctx)
    except TransNoteError as e:
        ctx.db.finish_job(ep.id, stage, "failed", e.code, e.message)
        raise
    except Exception as e:  # 未预期异常也要落库，否则排查时一片空白
        ctx.db.finish_job(ep.id, stage, "failed", ErrorCode.INTERNAL, f"{type(e).__name__}: {e}")
        raise
    finally:
        ctx.progress = original_progress
    ctx.store.record(ctx.db, key, ep.id, stage, path, _fp(ctx.cfg, stage))
    ctx.db.finish_job(ep.id, stage, "done")
    return True


def _auto_stage_timeout(duration_ms: int) -> float:
    """自动阶段超时：防 hang 的兜底，不是限制作业。

    按时长给 1.5 倍余量；时长未知（元数据缺失）时给 1 小时——2 小时的课用
    CPU + small 转写大约 50 分钟，原来固定 1200s 会把它误判成超时。
    """
    if duration_ms and duration_ms > 0:
        return max(1200.0, duration_ms / 1000 * 1.5)
    return 3600.0


def run_episode(
    ctx: Ctx,
    *,
    force: bool = False,
    from_stage: str | None = None,
    max_attempts: int | None = None,
    timeout_s: float = 0,
    should_stop: Callable[[], bool] | None = None,
) -> EpisodeResult:
    """timeout_s=0 表示自动：按视频时长给每个阶段留足余量（防 hang 是兜底，不是限制作业）。

    max_attempts=None 表示读配置 `source.retry.max_attempts`——这个开关以前写了
    但没人看，改它不会改变重试次数。
    """
    ep = ctx.episode
    attempts_allowed = max_attempts if max_attempts is not None else ctx.cfg.source.retry.max_attempts
    ctx.db.ensure_jobs(ep.id, STAGES)
    backoff = Backoff(ctx.cfg.source.retry.backoff_ms)
    done: list[str] = []

    if from_stage and from_stage not in STAGES:
        raise TransNoteError(ErrorCode.CONFIG_INVALID, f"未知阶段：{from_stage}，可选 {', '.join(STAGES)}")
    start_idx = STAGES.index(from_stage) if from_stage else 0

    if timeout_s <= 0:
        timeout_s = _auto_stage_timeout(ep.duration_ms or 0)
    # 超时按**阶段**计时，不是按整集累计。
    # 整集累计会误杀：83 分钟的课转写+两轮审校就要十几分钟，正常跑完后
    # 只剩秒级的 render，却因为"整集超 900s"被判失败——成果差一步渲染就丢了。
    # 先读一次已有 acquire（断点续跑/从 transcribe 起重跑时也能拿到字幕术语）。
    # 如果本次会重跑 acquire，不能用旧 acquire 的术语污染新字幕。
    forced_stages = _downstream_stages(from_stage)
    base_cfg = ctx.cfg
    if not force and "acquire" not in forced_stages:
        refresh_glossary_from_acquire(ctx, base_cfg=base_cfg)
    prev = ""
    keys: dict[str, str] = {}
    for i, stage in enumerate(STAGES):
        key = stage_key(ctx, stage, prev, keys)
        keys[stage] = key
        prev = key
        if i < start_idx:
            continue
        stage_deadline = time.monotonic() + timeout_s if timeout_s > 0 else None
        # 用户点了「停止」：在当前阶段间隙退出。已有成品的单集保持 done，
        # 避免"停止一次，合集进度从 100% 掉到 0%"这种吓人的假象。
        if should_stop and should_stop():
            has_note = ctx.store.path(ctx.course.id, ep.idx, FILE_OF_STAGE["render"]).is_file()
            ctx.log(f"  收到停止请求，本集停止（{'旧笔记保留' if has_note else '进度保留，可续跑'}）")
            ctx.db.set_episode_status(ep.id, "done" if has_note else "pending")
            return EpisodeResult(ep.idx, ep.title, "cancelled", done)
        # 超时检查放在重试循环内：阶段一开始时 stage_deadline 刚算出来，
        # 立刻比较永远不会触发；有意义的是每次重试前判断是否还值得再跑。
        # 它不能中断正在执行的阻塞调用——ffmpeg / httpx / yt-dlp 各自有超时，
        # 这里只防止重试把阶段拖过时间预算。
        # --from-stage：该阶段及其下游强制重跑，上游仍然吃缓存。
        # 注意 to 的短路顺序：from_stage 为 None 时必须是 False，
        # 否则 i >= 0 恒真，会把所有阶段都强制重跑。
        force_this = force or (stage in forced_stages)
        attempt = 0
        stage_t0 = time.monotonic()
        ctx.event("stage_start", {"stage": stage, "idx": ep.idx})
        while True:
            attempt += 1
            try:
                if stage_deadline and time.monotonic() > stage_deadline:
                    ctx.db.set_episode_status(ep.id, "failed")
                    return EpisodeResult(
                        ep.idx,
                        ep.title,
                        "failed",
                        done,
                        f"[{ErrorCode.TIMEOUT}] {stage} 阶段超过 {timeout_s:.0f}s，已跳过",
                        ErrorCode.TIMEOUT,
                    )
                ran = _run_stage(ctx, stage, key, force=force_this)
                if ran:
                    ctx.log(f"  [{stage}] 完成")
                # 命中缓存的阶段也算"已完成"：界面要一次性把前面几步点亮，
                # 而不是等它们真的重跑一遍。
                payload = {
                    "stage": stage,
                    "idx": ep.idx,
                    "ran": ran,
                    "elapsed_s": round(time.monotonic() - stage_t0, 2),
                }
                if stage == "acquire":
                    # 采集结果决定"要不要真转写"：字幕路径下转写只有几秒，
                    # 进度模型据此把转写阶段的成本压下去。
                    manifest = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"]) or {}
                    payload["mode"] = manifest.get("mode")
                ctx.event("stage_done", payload)
                done.append(stage)
                if stage == "acquire":
                    refresh_glossary_from_acquire(ctx, base_cfg=base_cfg)
                break
            except TransNoteError as e:
                if not e.retryable or attempt >= attempts_allowed:
                    ctx.db.set_episode_status(ep.id, "failed")
                    return EpisodeResult(ep.idx, ep.title, "failed", done, str(e), e.code)
                wait = backoff.sleep(attempt)
                ctx.log(
                    f"  [{stage}] 失败可重试（{e.code}），{wait:.0f}s 后重试 {attempt}/{attempts_allowed}"
                )

    # 导出到 notes/：即使所有阶段都命中缓存也要执行，否则换了机器或清了目录就没有成品
    try:
        from ..render.markdown import export_note

        note_path = ctx.store.path(ctx.course.id, ep.idx, FILE_OF_STAGE["render"])
        if note_path.is_file():
            frames_data = ctx.store.read_json(ctx.course.id, ep.idx, "frames.json") or {}
            out = export_note(
                note_path.read_text(encoding="utf-8"),
                ctx.cfg,
                ctx.course,
                ep,
                frames=frames_data.get("frames") or [],
                frames_root=ctx.store.root,
            )
            if out:
                ctx.log(f"  已导出：{out}")
    except Exception as e:  # 导出失败不该让整集算失败
        ctx.log(f"  导出失败（{type(e).__name__}: {e}），产物仍在 data/ 下")

    manifest = ctx.store.read_json(ctx.course.id, ep.idx, FILE_OF_STAGE["acquire"]) or {}
    doc = manifest.get("subtitle") or {}
    ctx.db.set_episode_status(
        ep.id,
        "done",
        subtitle_source=manifest.get("mode", "unknown"),
        coverage=float(doc.get("coverage") or 0.0),
    )
    return EpisodeResult(ep.idx, ep.title, "done", done)


def run_course(
    cfg: Config,
    url: str,
    *,
    only: list[int] | None = None,
    limit: int | None = None,
    subtitle_file: Path | None = None,
    force: bool = False,
    from_stage: str | None = None,
    no_llm: bool = False,
    course_profile: str | None = None,
    all_pages: bool = False,
    jobs: int = 1,
    timeout_s: float = 0,
    should_stop: Callable[[], bool] | None = None,
    on_event: Callable[[str, dict], None] | None = None,
    log: LogFn = lambda _m: None,
    progress: ProgressFn = lambda _f, _m: None,
    on_episode_progress: EpisodeProgressFn | None = None,
) -> RunReport:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.data_dir / "transnote.db")
    store = ArtifactStore(cfg.data_dir)
    try:
        from ..render.markdown import migrate_note_folders

        migrate_note_folders(cfg)
    except Exception:
        pass
    client = BiliClient(
        cookie_file=cfg.source.cookie.file if cfg.source.cookie.mode == "file" else None,
        rate=RateLimiter(cfg.source.rate_limit.min_interval_ms, cfg.source.rate_limit.bucket_size),
    )
    profile_info = None

    # 从这里到 return 的所有异常路径都必须关闭连接：Web 是常驻进程，
    # 泄漏的连接会一直占着 sqlite 的文件锁，也会让 --p 写错这种小错
    # 变成"库被占用"的怪现象。
    try:
        log(f"解析：{url}")
        target = parse_target(url)
        course = build_course(client, url, target)
        if subtitle_file:
            log(f"手动字幕：{subtitle_file}（只用于第 1 个处理的分集）")
        log(
            f"课程：{course.title} ｜ {course.up_name} ｜ "
            f"{len(course.pages)} 个分集 ｜ 结构 {course.structure}"
        )

        if course_profile:
            from ..course_profile import apply_course_profile

            cfg, profile_info = apply_course_profile(cfg, course, course_profile)
            if profile_info is not None:
                log(f"课程类型：{profile_info.summary}")
                if not any([profile_info.asr_model, profile_info.glossary, profile_info.reasoning_effort]):
                    log("  当前档位/显式选项优先，预设只用于识别，不改参数")

        db.upsert_course(course)
        episodes = _make_episodes(course)
        for ep in episodes:
            db.upsert_episode(ep)
        stale = db.reset_stale_jobs()
        if stale:
            log(f"恢复：{stale} 个中断的任务已重置")

        # URL 里带 ?p=N / ?cid=N 时默认只处理那一集。
        # 否则用户粘贴 ?p=46 却触发 185 集全量，是灾难性的默认值。
        if only is None and not all_pages:
            if target.page:
                only = [target.page]
                log(f"链接指定了第 {target.page} 集，只处理这一集（要全量请加 --all）")
            elif target.cid:
                hit = [p.page for p in course.pages if p.cid == target.cid]
                if hit:
                    only = [hit[0]]
                    log(f"链接的 cid={target.cid} 对应第 {hit[0]} 集，只处理这一集（要全量请加 --all）")
                else:
                    log(
                        f"⚠ 链接里的 cid={target.cid} 不在本合集分集列表中，将处理全部 {len(course.pages)} 集"
                    )
            else:
                # 链接没带集数：先看网页服务端渲染的当前集（无需登录，
                # 分享链接的 share_session_id 等参数会让 B 站把分享时所在集写进 HTML）
                cid, _title = resolve_cid_from_web(url)
                hit = [p.page for p in course.pages if cid and p.cid == cid]
                if hit:
                    only = [hit[0]]
                    log(f"链接未带分集参数，从网页定位到第 {hit[0]} 集（cid={cid}）")
                    log("  要处理全部：加 --all")
                else:
                    # 退回观看历史（需 Cookie）
                    hist = client.history_for_bvid(course.bvid) if client.has_cookie else None
                    hit2 = [p.page for p in course.pages if hist and p.cid == hist.get("cid")]
                    if hit2:
                        only = [hit2[0]]
                        prog = hist.get("progress")
                        where = f"（已看到 {int(prog or 0) // 60} 分）" if prog and prog > 0 else ""
                        log(f"链接未带分集参数，按你的观看历史定位到第 {hit2[0]} 集{where}")
                        log("  要处理全部：加 --all")
                    elif len(course.pages) > 1:
                        log(
                            f"⚠ 链接未带分集参数（?p= / ?cid=），将处理全部 {len(course.pages)} 集。"
                            " 只想跑某一集：用 --p N"
                        )

        selected = episodes
        if only:
            wanted = set(only)
            selected = [e for e in selected if e.idx in wanted]
            if not selected:
                raise TransNoteError(ErrorCode.CONFIG_INVALID, f"指定的分集不存在：{sorted(wanted)}")
        if limit:
            selected = selected[:limit]

        spec = cfg.quality_spec
        log(f"质量档位：{spec.label}（{spec.tagline}）")
        log(f"开始处理 {len(selected)} 个分集\n")

        report = RunReport(course=course)
        total = len(selected)
        log_lock = threading.Lock()
        stop = threading.Event()

        def safe_log(msg: str) -> None:
            with log_lock:
                log(msg)

        def emit(kind: str, payload: dict) -> None:
            """结构化事件：界面据此更新进度，不必再正则解析日志文案。"""
            if on_event is None:
                return
            try:
                on_event(kind, payload)
            except Exception:  # 界面回调出错不能影响流水线
                pass

        emit(
            "course",
            {"title": course.title, "total": total, "course_id": course.id, "jobs": jobs},
        )
        if profile_info is not None:
            # 进度先验要知道实际 ASR 模型（编程课可能从 small 升到 medium）
            emit(
                "profile",
                {
                    "key": profile_info.key,
                    "asr_model": cfg.quality_spec.asr_model,
                    "glossary_chars": len(profile_info.glossary or ""),
                },
            )

        def process(i: int, ep: Episode) -> EpisodeResult | None:
            if stop.is_set():
                return None
            if should_stop and should_stop():
                return None
            safe_log(f"[{i}/{total}] P{ep.idx} {ep.title}")
            started = time.monotonic()
            emit(
                "episode_start",
                {
                    "index": i,
                    "total": total,
                    "idx": ep.idx,
                    "title": ep.title,
                    "duration_ms": ep.duration_ms,
                },
            )

            def episode_progress(frac: float, msg: str) -> None:
                if on_episode_progress is not None:
                    try:
                        on_episode_progress(ep.idx, frac, msg)
                    except Exception:
                        pass
                else:
                    progress(frac, msg)

            ctx = Ctx(
                cfg=cfg,
                db=db,
                store=store,
                client=client,
                course=course,
                episode=ep,
                spec=spec,
                subtitle_file=subtitle_file if (subtitle_file and i == 1) else None,
                force_extractive=no_llm,
                log=safe_log,
                # progress 现在是**阶段内**比例（0–1），课程级进度由消费方
                # 用 EpisodeProgress 折算。并发时按分集号路由，避免互相覆盖。
                progress=episode_progress,
                event=emit,
            )
            try:
                res = run_episode(
                    ctx,
                    force=force,
                    from_stage=from_stage,
                    timeout_s=timeout_s,
                    should_stop=should_stop,
                )
            except TransNoteError as e:
                res = EpisodeResult(ep.idx, ep.title, "failed", [], str(e), e.code)
            except Exception as e:  # 单集异常不能拖垮整条队列
                res = EpisodeResult(
                    ep.idx,
                    ep.title,
                    "failed",
                    [],
                    f"[INTERNAL] {type(e).__name__}: {e}",
                    ErrorCode.INTERNAL,
                )

            emit(
                "episode_end",
                {
                    "idx": ep.idx,
                    "status": res.status,
                    "error": res.error,
                    "error_code": res.error_code,
                    "elapsed_s": round(time.monotonic() - started, 1),
                },
            )

            # 错误码是权威判据；早期版本的 EpisodeResult 可能没填 error_code，
            # 这时才退回字符串匹配（错误文案里通常带 [AUTH_REQUIRED]）。
            auth_failure = res.error_code in (
                ErrorCode.AUTH_REQUIRED,
                ErrorCode.COOKIE_MISSING,
            )
            if not auth_failure and not res.error_code and res.error:
                auth_failure = any(c in res.error for c in ("AUTH_REQUIRED", "COOKIE_MISSING"))
            if auth_failure:
                stop.set()
                safe_log("  ⚠ 登录态失效，暂停队列；更新 Cookie 后用 retry 继续，避免整批失败")
            if res.status == "cancelled":
                safe_log("  ‖ 已停止，本集产物保留，下次接着跑")
            elif res.status == "failed":
                safe_log("  ✗ 失败：" + res.error)
            else:
                safe_log("  ✓ 完成")
            progress(i / total, f"完成 {i}/{total}")
            return res

        results: list[EpisodeResult] = []
        if jobs > 1:
            # timeout_s=0 表示"按视频时长自动"，别打成"单集超时 0s"
            timeout_text = f"{timeout_s:.0f}s" if timeout_s > 0 else "自动（按视频时长）"
            safe_log(f"并发 {min(jobs, total)} 个 worker，单集超时 {timeout_text}")
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                # 滚动窗口：一次只放 jobs 个任务在飞。
                # 不能一次性 submit 全部——那样 AUTH 熔断时，已经入队的 180 集照样会跑废。
                iterator = iter(enumerate(selected, start=1))
                pending: set = set()
                cancelled_logged = False

                def submit_next() -> bool:
                    nonlocal cancelled_logged
                    if stop.is_set():
                        return False
                    if should_stop and should_stop():
                        if not cancelled_logged:
                            safe_log("  已收到停止请求：不再提交新分集，等在跑的单集收尾")
                            cancelled_logged = True
                        return False
                    try:
                        i, ep = next(iterator)
                    except StopIteration:
                        return False
                    pending.add(pool.submit(process, i, ep))
                    return True

                for _ in range(min(jobs, total)):
                    submit_next()
                while pending:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for fut in done:
                        r = fut.result()
                        if r is not None:
                            results.append(r)
                    while len(pending) < jobs and submit_next():
                        pass
        else:
            for i, ep in enumerate(selected, start=1):
                if should_stop and should_stop():
                    safe_log("  已收到停止请求：停止后续分集")
                    break
                r = process(i, ep)
                if r is not None:
                    results.append(r)
        report.results = sorted(results, key=lambda r: r.idx)

        # 课程目录：200P 跑完后没有目录等于没有索引
        try:
            from ..render.markdown import export_course_index, note_basename

            rows = []
            for ep in episodes:
                note_md = store.path(course.id, ep.idx, "note.md")
                if not note_md.is_file():
                    rows.append(
                        {"idx": ep.idx, "title": ep.title, "done": False, "filename": note_basename(ep)}
                    )
                    continue
                summ = store.read_json(course.id, ep.idx, "summary.json") or {}
                rows.append(
                    {
                        "idx": ep.idx,
                        "title": ep.title,
                        "done": True,
                        "note_title": summ.get("note_title"),
                        "learner_goal": summ.get("learner_goal"),
                        "filename": note_basename(ep),
                    }
                )
            index_path = export_course_index(cfg, course, rows)
            if index_path:
                log(f"目录：{index_path}")
        except Exception as e:
            log(f"目录生成失败（{type(e).__name__}: {e}）")

    finally:
        db.close()
    return report


def status(cfg: Config) -> list[dict]:
    """课程进度。按**时长**加权，不按 P 数——长短不一的合集按 P 计数会误导。"""
    db = Database(cfg.data_dir / "transnote.db")
    try:
        out = []
        for c in db.list_courses():
            eps = db.list_episodes(c["id"])
            total_ms = sum(int(e["duration_ms"] or 0) for e in eps)
            done_ms = sum(int(e["duration_ms"] or 0) for e in eps if e["status"] == "done")
            failed = []
            for e in eps:
                if e["status"] != "failed":
                    continue
                rows = db.conn.execute(
                    "SELECT stage, error_code, error_msg FROM jobs "
                    "WHERE episode_id = ? AND status = 'failed'",
                    (e["id"],),
                ).fetchall()
                code = rows[0]["error_code"] if rows else None
                stage = rows[0]["stage"] if rows else None
                msg = (rows[0]["error_msg"] if rows else "") or ""
                failed.append(
                    {
                        "idx": e["idx"],
                        "title": e["title"],
                        "stage": stage,
                        "code": code,
                        "msg": msg[:120],
                    }
                )
            out.append(
                {
                    "course_id": c["id"],
                    "source_url": c["source_url"],
                    "title": c["title"],
                    "total": len(eps),
                    "done": sum(1 for e in eps if e["status"] == "done"),
                    # 时长未知（元数据缺失）时退回按集数算，避免整表恒为 0%
                    "percent": (
                        (done_ms / total_ms * 100)
                        if total_ms
                        else (sum(1 for e in eps if e["status"] == "done") / len(eps) * 100 if eps else 0.0)
                    ),
                    "failed": failed,
                    "updated_at": c["updated_at"],
                }
            )
        return out
    finally:
        # /api/status 每 4 秒调用一次；查询中途异常也必须释放 sqlite 句柄。
        db.close()
