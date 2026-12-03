"""Web 任务的实时运行状态与生命周期。

以前这些状态散在一个 15 个键的全局字典里，重置靠 `_start()` 里手工逐项赋值。
漏掉一个键（例如 `course_id`）就会让上一门课的 ID 留到下一门课，只有跑到
具体接口才会暴露。这里把字段收进 dataclass，把「开始 / 结束 / 维护互斥」
三个状态转换收进 `TaskRuntime`，路由层只负责参数校验和响应。

这个模块刻意不依赖 FastAPI：状态机可以单独构造、单独测试。
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import Config
from ..errors import HINTS
from ..pipeline.progress import EpisodeProgress
from ..pipeline.runner import STAGES

STAGE_LABELS = {
    "acquire": "采集",
    "transcribe": "转写",
    "normalize": "清洗",
    "segment": "分章",
    "frames": "取帧",
    "outline": "规划",
    "summarize": "整理",
    "render": "渲染",
}
if list(STAGE_LABELS) != STAGES:
    # 以前这里是 `STAGES = list(STAGE_LABELS)`，把 runner 的定义覆盖掉，
    # 两处顺序只靠"巧合一致"。现在不一致就直接在导入时炸掉。
    raise RuntimeError(f"STAGE_LABELS 与 runner.STAGES 不一致：{list(STAGE_LABELS)} vs {STAGES}")

# 日志兜底正则：事件通道正常时只入队不解析。
_COURSE_LINE = re.compile(r"^课程：(.+?)\s*｜")
_EPISODE_LINE = re.compile(r"^\[(\d+)/(\d+)\] P(\d+)\s+(.+)$")
_STAGE_DONE = re.compile(r"^\s*\[([a-z]+)\] 完成")


@dataclass
class EpisodeState:
    """一个正在并发处理的分集的进度槽。"""

    idx: int
    index: int
    total: int
    title: str
    duration_ms: int
    stages: dict[str, str] = field(default_factory=lambda: {s: "pending" for s in STAGES})
    stage_times: dict[str, float] = field(default_factory=dict)
    tracker: EpisodeProgress | None = None


@dataclass
class RunState:
    """单进程 Web 服务的实时任务状态。

    `lock` / `cancel` 也是状态的一部分：以前它们和字典分开定义，测试和
    维护代码经常只清字典忘了清取消标志。现在一个对象就是一份完整快照。
    """

    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    running: bool = False
    job: str = ""
    course_title: str = ""
    course_id: str = ""
    episode: dict[str, Any] | None = None  # 最近启动的集，兼容旧客户端
    active: dict[int, EpisodeState] = field(default_factory=dict)  # 并发中的集
    jobs: int = 1  # 本次任务的 worker 上限
    stages: dict[str, str] = field(default_factory=dict)  # stage -> pending|running|done
    stage_times: dict[str, float] = field(default_factory=dict)
    tracker: EpisodeProgress | None = None
    progress: dict[str, Any] = field(default_factory=dict)  # 结束后保留的最后一帧
    last_error: dict[str, Any] | None = None
    run_total: int = 0
    run_index: int = 0
    run_done: int = 0
    run_succeeded: int = 0
    run_failed: int = 0
    ep_times: list[float] = field(default_factory=list)  # 已完成单集的墙钟耗时
    run_cfg: Config | None = None  # 本次任务生效的配置（含高级选项覆盖）
    profile_asr_model: str | None = None  # 课程类型预设实际升级到的 ASR 模型
    run_id: int | None = None
    run_log_path: Path | None = None
    maintenance: str | None = None  # 维护操作令牌；与启动任务互斥
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=300))
    log_seq: int = 0

    def reset_for_run(
        self,
        *,
        job: str,
        cfg: Config,
        run_id: int | None,
        log_path: Path | None,
    ) -> None:
        """在已持有 `lock` 的情况下开始一轮任务。"""
        self.running = True
        self.job = job
        self.run_cfg = cfg
        self.run_id = run_id
        self.run_log_path = log_path
        self.course_title = ""
        self.course_id = ""
        self.episode = None
        self.active = {}
        self.jobs = 1
        self.stages = {s: "pending" for s in STAGES}
        self.stage_times = {}
        self.tracker = None
        self.progress = {}
        self.last_error = None
        self.run_total = 0
        self.run_index = 0
        self.run_done = 0
        self.run_succeeded = 0
        self.run_failed = 0
        self.ep_times = []
        self.profile_asr_model = None
        self.cancel.clear()
        self.logs.clear()
        self.log_seq = 0

    def finish_run(self) -> None:
        """在已持有 `lock` 的情况下收尾：保留最后一帧进度，清掉会话标识。"""
        if self.tracker is not None:
            self.tracker.finish_episode()
            self.progress = self.tracker.snapshot()
        self.active.clear()
        self.running = False
        self.cancel.clear()
        self.run_id = None
        self.run_log_path = None


class TaskBusy(RuntimeError):
    """任务或维护操作正在占用运行槽。"""


class TaskRuntime:
    """任务状态机 + 日志/事件通道。

    `cfg_loader` 与 `priors_for` 由 app 注入，避免这个模块反向依赖 Web 层；
    tests 也可以传一个假配置，不必启动服务。
    """

    def __init__(
        self,
        *,
        state: RunState | None = None,
        cfg_loader: Callable[[], Config],
        priors_for: Callable[[int], dict[str, float]],
    ) -> None:
        self.state = state or RunState()
        self._cfg_loader = cfg_loader
        self._priors_for = priors_for
        self._log_io_lock = threading.Lock()
        self._maintenance_seq = 0

    # ------------------------------------------------------------ 日志通道
    def _apply_log_fallback(self, msg: str) -> None:
        """从日志兜底更新界面状态；调用方必须持有 state.lock。"""
        clean = msg.strip()
        if self.state.tracker is not None:
            return  # 事件通道正常，日志只入队不解析

        m = _COURSE_LINE.match(clean)
        if m:
            self.state.course_title = m.group(1).strip()
            return

        m = _EPISODE_LINE.match(clean)
        if m:
            self.state.episode = {
                "index": int(m.group(1)),
                "total": int(m.group(2)),
                "idx": int(m.group(3)),
                "title": m.group(4).strip(),
            }
            self.state.stages = {s: "pending" for s in STAGES}
            return

        m = _STAGE_DONE.match(clean)
        if m and m.group(1) in STAGE_LABELS:
            self.state.stages[m.group(1)] = "done"

    def log(self, msg: str) -> None:
        """日志兜底通道。

        正常进度走 `event`；这里的正则只在"事件因故没到"时兜住最关键的
        两个状态（换了哪一集、哪一阶段完成），不再承担百分比计算。

        文件 I/O 放在状态锁外：流水线每行日志都要 open/append，若占着状态锁，
        前端 1.5 s 一次的 `/api/running` 会被磁盘卡住。单独一把 I/O 锁保证行不会交错。
        """
        with self.state.lock:
            line = f"{datetime.now().strftime('%H:%M:%S')}  {msg}"
            self.state.logs.append(line)
            self.state.log_seq += 1
            run_log = self.state.run_log_path
            self._apply_log_fallback(msg)
        if run_log:
            with self._log_io_lock:
                try:
                    run_log.parent.mkdir(parents=True, exist_ok=True)
                    with run_log.open("a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError:
                    pass

    # ------------------------------------------------------------ 结构事件
    def event(self, kind: str, payload: dict) -> None:
        """消费 runner 的结构化事件，驱动进度模型。

        事件是主通道，`log` 里的正则只作为兜底保留。
        """
        s = self.state
        with s.lock:
            if kind == "course":
                s.course_title = str(payload.get("title") or "")
                s.course_id = str(payload.get("course_id") or "")
                s.run_total = int(payload.get("total") or 0)
                s.jobs = max(1, int(payload.get("jobs") or 1))
                s.run_index = 0
                s.run_done = 0
                s.run_succeeded = 0
                s.run_failed = 0
                s.ep_times = []
                s.profile_asr_model = None
                run_id = s.run_id
                run_cfg = s.run_cfg
                if run_id and run_cfg is not None:
                    try:
                        from ..store.db import Database

                        db = Database(run_cfg.data_dir / "transnote.db")
                        try:
                            db.update_run(
                                int(run_id),
                                course_id=s.course_id,
                                title=s.course_title,
                                total=s.run_total,
                            )
                        finally:
                            db.close()
                    except Exception:
                        pass
            elif kind == "profile":
                s.profile_asr_model = str(payload.get("asr_model") or "") or None
            elif kind == "episode_start":
                idx = int(payload.get("idx") or 0)
                duration_ms = int(payload.get("duration_ms") or 0)
                ep = EpisodeState(
                    idx=idx,
                    index=int(payload.get("index") or 0),
                    total=int(payload.get("total") or 0),
                    title=str(payload.get("title") or ""),
                    duration_ms=duration_ms,
                    tracker=EpisodeProgress(self._priors_for(duration_ms), clock=time.monotonic),
                )
                if ep.tracker is not None:
                    ep.tracker.start()
                s.active[idx] = ep
                s.episode = {
                    "index": ep.index,
                    "total": ep.total,
                    "idx": idx,
                    "title": ep.title,
                    "duration_ms": duration_ms,
                }
                s.run_index = ep.index
                # 兼容旧字段：指向最近启动的集；多 worker 的界面读 active。
                s.stages = ep.stages
                s.stage_times = ep.stage_times
                s.tracker = ep.tracker
                s.last_error = None
                s.progress = {}
            elif kind in {"stage_start", "stage_done"}:
                stage = str(payload.get("stage") or "")
                if stage not in STAGE_LABELS:
                    return
                idx = int(payload.get("idx") or 0)
                ep = s.active.get(idx)
                if ep is None:
                    current_idx = int((s.episode or {}).get("idx") or 0)
                    ep = s.active.get(current_idx)
                if ep is not None:
                    if kind == "stage_start":
                        ep.stages[stage] = "running"
                        if ep.tracker is not None:
                            ep.tracker.enter(stage)
                    else:
                        ep.stages[stage] = "done"
                        ep.stage_times[stage] = round(float(payload.get("elapsed_s") or 0), 1)
                        if ep.tracker is not None:
                            ep.tracker.finish(stage, payload.get("elapsed_s"))
                            if stage == "acquire":
                                ep.tracker.on_acquire(payload.get("mode"))
                    if s.episode and int(s.episode.get("idx") or 0) == ep.idx:
                        s.stages = ep.stages
                        s.stage_times = ep.stage_times
                        s.tracker = ep.tracker
                elif kind == "stage_start":
                    s.stages[stage] = "running"
                    if s.tracker is not None:
                        s.tracker.enter(stage)
                else:
                    s.stages[stage] = "done"
                    s.stage_times[stage] = round(float(payload.get("elapsed_s") or 0), 1)
                    if s.tracker is not None:
                        s.tracker.finish(stage, payload.get("elapsed_s"))
                        if stage == "acquire":
                            s.tracker.on_acquire(payload.get("mode"))
            elif kind == "episode_end":
                status = str(payload.get("status") or "")
                elapsed = float(payload.get("elapsed_s") or 0)
                idx = int(payload.get("idx") or 0)
                ep = s.active.pop(idx, None)
                if ep is None:
                    current_idx = int((s.episode or {}).get("idx") or 0)
                    ep = s.active.pop(current_idx, None)
                if ep is not None and ep.tracker is not None:
                    ep.tracker.finish_episode()
                    s.progress = ep.tracker.snapshot()
                if s.tracker is not None and ep is not None and s.tracker is ep.tracker:
                    s.tracker = None
                if status in {"done", "failed"}:
                    s.run_done += 1
                    if status == "done":
                        s.run_succeeded += 1
                        # 失败集常是秒级失败，混进耗时会把 ETA 严重拉低。
                        if elapsed > 0:
                            s.ep_times.append(elapsed)
                if status == "failed":
                    s.run_failed += 1
                if payload.get("error"):
                    code = str(payload.get("error_code") or "INTERNAL")
                    s.last_error = {
                        "idx": idx,
                        "code": code,
                        "message": str(payload.get("error") or ""),
                        "hint": HINTS.get(code, ""),
                    }

    def progress(self, frac: float, msg: str) -> None:
        """兼容单 worker 的阶段内进度；并发任务走 `episode_progress`。"""
        s = self.state
        with s.lock:
            if s.tracker is not None and s.jobs <= 1:
                s.tracker.tick(frac)
            if msg:
                s.logs.append(f"{datetime.now().strftime('%H:%M:%S')}  · {msg}")
                s.log_seq += 1

    def episode_progress(self, idx: int, frac: float, msg: str) -> None:
        """按分集路由阶段内进度，避免多个 worker 的百分比互相覆盖。"""
        s = self.state
        with s.lock:
            ep = s.active.get(idx)
            if ep is not None and ep.tracker is not None:
                ep.tracker.tick(frac)
            if msg:
                s.logs.append(f"{datetime.now().strftime('%H:%M:%S')}  · {msg}")
                s.log_seq += 1

    # ------------------------------------------------------------ 任务生命周期
    @staticmethod
    def run_log_path(cfg: Config, run_id: int) -> Path:
        return cfg.data_dir / "runs" / f"{int(run_id):06d}.log"

    def finalize_run(self, run_id: int | None, report=None, error: str | None = None) -> None:
        """把本次任务的最终状态写进 runs；任何异常都不能影响主流程。"""
        if not run_id:
            return
        from ..store.db import Database

        s = self.state
        cfg = s.run_cfg or self._cfg_loader()
        results = list(getattr(report, "results", None) or [])
        course = getattr(report, "course", None)
        done = sum(1 for r in results if getattr(r, "status", "") == "done")
        failed = sum(1 for r in results if getattr(r, "status", "") == "failed")
        cancelled = sum(1 for r in results if getattr(r, "status", "") == "cancelled")
        if error or failed:
            status = "failed"
        elif cancelled:
            status = "cancelled"
        elif s.cancel.is_set() and not results:
            # 第一集开始前就点了停止：runner 不会产出任何 EpisodeResult。
            # 只看 results 会把这种情况误记成 done，历史页像是"什么都没做但成功"。
            status = "cancelled"
        else:
            status = "done"
        if not error and failed:
            error = next(
                (getattr(r, "error", None) for r in results if getattr(r, "status", "") == "failed"),
                None,
            )
        # 运行中被服务重启标记过 error 的任务，正常跑完后必须把旧错误清掉，
        # 否则历史页会同时显示“done”和“服务重启，任务中断”。
        if not error and status != "failed":
            error = ""
        try:
            db = Database(cfg.data_dir / "transnote.db")
            try:
                db.finish_run(
                    int(run_id),
                    status,
                    done=done if results else s.run_done,
                    failed=failed if results else s.run_failed,
                    total=s.run_total or (len(results) if results else 0),
                    error=error,
                    course_id=str(getattr(course, "id", "") or s.course_id or ""),
                    title=str(getattr(course, "title", "") or s.course_title or ""),
                )
            finally:
                db.close()
        except Exception:
            pass

    def start(
        self,
        job: str,
        fn,
        cfg: Config | None = None,
        run_meta: dict | None = None,
    ) -> int | None:
        s = self.state
        cfg = cfg or self._cfg_loader()
        with s.lock:
            if s.running:
                raise TaskBusy("已有任务在跑")
            if s.maintenance:
                raise TaskBusy("正在执行数据维护，请稍后再启动任务")
            run_id = None
            log_path = None
            if run_meta is not None:
                try:
                    from ..store.db import Database

                    db = Database(cfg.data_dir / "transnote.db")
                    try:
                        run_id = db.create_run(**run_meta)
                        log_path = self.run_log_path(cfg, run_id)
                        db.update_run(int(run_id), log_path=str(log_path))
                    finally:
                        db.close()
                except Exception:
                    run_id = None
                    log_path = None
            s.reset_for_run(job=job, cfg=cfg, run_id=run_id, log_path=log_path)

        def runner() -> None:
            result = None
            error = None
            try:
                result = fn()
                self.log("任务结束")
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                self.log(f"✗ {error}")
            finally:
                # 即使写 runs 失败，也必须把 running 复位；否则界面会永远
                # 显示"任务运行中"，后续任务也启动不了。异常只记日志，
                # 不让后台线程抛出未处理异常。
                try:
                    self.finalize_run(run_id, result, error)
                except Exception as e:
                    self.log(f"✗ 写入任务记录失败：{type(e).__name__}: {e}")
                finally:
                    with s.lock:
                        s.finish_run()

        threading.Thread(target=runner, daemon=True).start()
        return run_id

    # ------------------------------------------------------------ 维护互斥
    @contextmanager
    def maintenance_guard(self, label: str) -> Iterator[None]:
        """维护操作与任务启动互斥。

        以前只做一次 `if running` 瞬时检查，长操作在锁外跑；检查通过后另一个
        请求仍能启动任务，删除/恢复会和流水线同时改同一批文件。现在「检查 + 置位」
        在同一把锁里完成，`start` 看到维护令牌直接拒绝。
        """
        s = self.state
        with s.lock:
            if s.maintenance:
                raise TaskBusy("另一个数据维护操作正在进行，请稍后再试")
            if s.running:
                raise TaskBusy("任务运行中，请先停止任务再做维护操作")
            self._maintenance_seq += 1
            token = f"{label}#{self._maintenance_seq}"
            s.maintenance = token
        try:
            yield
        finally:
            with s.lock:
                if s.maintenance == token:
                    s.maintenance = None

    # ------------------------------------------------------------ 只读快照
    def running_payload(self) -> dict:
        """运行状态 + 进度快照。

        进度在这里**按读取时刻现算**（而不是只在事件里更新），所以即使某个阶段
        长时间没有回调，"已用 xx 秒"和基于耗时的渐近进度也会持续变化。
        """
        s = self.state
        with s.lock:
            jobs = max(1, int(s.jobs or 1))
            active: list[dict[str, Any]] = []
            for ep in sorted(s.active.values(), key=lambda item: item.index or item.idx):
                snap = ep.tracker.snapshot() if ep.tracker is not None else {}
                active.append(
                    {
                        "idx": ep.idx,
                        "index": ep.index,
                        "total": ep.total,
                        "title": ep.title,
                        "duration_ms": ep.duration_ms,
                        "stages": dict(ep.stages),
                        "stage_times": dict(ep.stage_times),
                        "progress": {
                            "stage": snap.get("stage"),
                            "stage_index": snap.get("stage_index") or 0,
                            "stage_total": snap.get("stage_total") or len(STAGES),
                            "stage_percent": snap.get("stage_percent"),
                            "stage_elapsed_s": snap.get("stage_elapsed_s") or 0,
                            "stage_expected_s": snap.get("stage_expected_s") or 0,
                            "episode_percent": round(float(snap.get("episode_percent") or 0), 1),
                            "elapsed_s": snap.get("elapsed_s") or 0,
                            "remaining_s": snap.get("remaining_s") or 0,
                        },
                    }
                )

            tracker = s.tracker
            live = bool(s.running) and bool(active)
            snap = tracker.snapshot() if live and tracker is not None else dict(s.progress or {})
            total = int(s.run_total or 0)
            done = int(s.run_done or 0)
            succeeded = int(s.run_succeeded or 0)
            failed = int(s.run_failed or 0)
            ep_pct = float(snap.get("episode_percent") or 0.0)
            active_fraction = sum(
                float(item["progress"].get("episode_percent") or 0.0) / 100.0 for item in active
            )

            if total:
                course_pct = min(100.0, (done + active_fraction) / total * 100)
            else:
                course_pct = 0.0

            # 已结算 + 正在跑的集都不算“还在排队”，这里给的是队列剩余量。
            remaining_eps = (
                (max(0, total - done - len(active)) if s.running else max(0, total - done)) if total else 0
            )
            times = [t for t in (s.ep_times or []) if t > 0]
            eta_s: float | None = None
            if s.running and total:
                active_remaining = sum(float(item["progress"].get("remaining_s") or 0.0) for item in active)
                queued = max(0, total - done - len(active))
                if times:
                    avg = sum(times) / len(times)
                elif active:
                    avg = sum(
                        float(item["progress"].get("elapsed_s") or 0.0)
                        + float(item["progress"].get("remaining_s") or 0.0)
                        for item in active
                    ) / len(active)
                else:
                    avg = float(snap.get("elapsed_s") or 0.0) + float(snap.get("remaining_s") or 0.0)
                # 活跃集各自还有剩余时间；排队中的集按 worker 数均摊。
                eta_s = active_remaining + queued * max(0.0, avg) / jobs

            progress = {
                "stage": snap.get("stage"),
                "stage_index": snap.get("stage_index") or 0,
                "stage_total": snap.get("stage_total") or len(STAGES),
                "stage_percent": snap.get("stage_percent"),
                "stage_elapsed_s": snap.get("stage_elapsed_s") or 0,
                "stage_expected_s": snap.get("stage_expected_s") or 0,
                "episode_percent": round(ep_pct, 1),
                "elapsed_s": snap.get("elapsed_s") or 0,
                "remaining_s": snap.get("remaining_s") or 0,
                "course_percent": round(course_pct, 1),
                "episodes_done": done,
                "episodes_succeeded": succeeded,
                "episodes_failed": failed,
                "episodes_total": total,
                "remaining_episodes": remaining_eps,
                "active_count": len(active),
                "workers": jobs,
                "eta_s": round(eta_s, 1) if eta_s is not None else None,
            }
            recent_logs = list(s.logs)[-80:]
            return {
                "running": s.running,
                "cancelling": s.cancel.is_set(),
                "job": s.job,
                "course_title": s.course_title,
                "episode": s.episode,
                "active": active,
                "workers": jobs,
                "stages": dict(s.stages),
                "stage_times": dict(s.stage_times),
                "stage_labels": STAGE_LABELS,
                "progress": progress,
                "last_error": dict(s.last_error) if s.last_error else None,
                "logs": recent_logs,
                "log_seq": s.log_seq,
                "log_window_start": max(0, s.log_seq - len(recent_logs)),
            }
