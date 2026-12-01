"""命令行入口。

日常三条命令：doctor 自检、grab 干活、status 看进度；另外有 plan / estimate /
retry / export / models / serve。图形界面在 `serve`（本地 Web，见 web/app.py）。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .config import Config
from .errors import TransNoteError
from .util.pages import EpisodeSpecError, parse_episode_spec

app = typer.Typer(add_completion=False, no_args_is_help=True, help="B 站课程视频 → 结构化学习笔记")
console = Console()

_LAST_PROGRESS = 0.0


def _log(msg: str) -> None:
    # markup=False：日志里会出现 [acquire] 这种方括号，Rich 会误当标签吞掉
    console.print(msg, highlight=False, markup=False)


def _progress(frac: float, msg: str) -> None:
    """只打印阶段内进度：课程级百分比由 Web 界面算，CLI 看文字更直观。"""
    global _LAST_PROGRESS
    now = time.monotonic()
    if now - _LAST_PROGRESS < 2.0 and frac < 1.0:
        return
    _LAST_PROGRESS = now
    console.print(f"    · {msg}", style="dim", highlight=False)


def _load(config: Path | None) -> Config:
    try:
        return Config.load(config)
    except FileNotFoundError as e:
        console.print(f"[red]{e}[/red]")
        console.print("提示：cp config.example.yaml config.yaml")
        raise typer.Exit(2) from e
    except ValueError as e:
        console.print(f"[red]配置有误：{e}[/red]")
        raise typer.Exit(2) from e


@app.command()
def serve(
    port: int = typer.Option(None, "--port", "-P", help="端口，默认读 config 的 app.port"),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """启动本地 Web 界面（Ctrl+C 退出）。"""
    cfg = _load(config)
    if config is not None:
        # Web 应用自己通过 config_path() 读取配置；把 CLI 指定的路径固定下来，
        # 否则 --config 只影响 serve 自己，接口仍会读写默认 config.yaml。
        os.environ["TRANSNOTE_CONFIG"] = str(Path(config).resolve())
    try:
        import uvicorn

        from .web.app import app as web_app
    except ImportError as e:
        console.print(f"[red]缺少 Web 依赖：{e}[/red]")
        console.print("安装：pip install -e '.[web]'")
        raise typer.Exit(2) from e

    p = port or cfg.app.port
    # 控制台可能处于 65001/旧代码页混合状态，中文启动提示在部分 Windows
    # 终端会重复字符；这里用 ASCII，避免把“打开”显示成“打打开开”。
    console.print(f"Open http://{cfg.app.host}:{p}")
    uvicorn.run(web_app, host=cfg.app.host, port=p, log_level="warning")


@app.command()
def version() -> None:
    """显示版本。"""
    console.print(f"transnote {__version__}")


@app.command()
def doctor(config: Path = typer.Option(None, "--config", "-c", help="配置文件路径")) -> None:
    """环境自检：ffmpeg / yt-dlp / Cookie / 网络 / 转写引擎。"""
    cfg = _load(config)
    ok = True
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("项", style="cyan", no_wrap=True)
    table.add_column("状态")
    table.add_column("说明", style="dim")

    table.add_row("python", "[green]ok[/green]", sys.version.split()[0])

    try:
        from .source.media import find_ffmpeg

        ff = find_ffmpeg()
        table.add_row("ffmpeg", "[green]ok[/green]", ff)
    except TransNoteError as e:
        ok = False
        table.add_row("ffmpeg", "[red]缺失[/red]", e.hint or "")

    try:
        import yt_dlp

        table.add_row("yt-dlp", "[green]ok[/green]", yt_dlp.version.__version__)
    except ImportError:
        ok = False
        table.add_row("yt-dlp", "[red]缺失[/red]", "pip install yt-dlp")

    cookie = cfg.source.cookie.file
    if cfg.source.cookie.mode == "none":
        table.add_row("cookie", "[yellow]跳过[/yellow]", "已配置为不使用 Cookie，多数视频将拿不到字幕")
    elif cookie.is_file():
        from .source.bili_api import parse_netscape_cookies

        c = parse_netscape_cookies(cookie)
        has = "SESSDATA" in c
        table.add_row(
            "cookie",
            "[green]ok[/green]" if has else "[yellow]无 SESSDATA[/yellow]",
            f"{cookie}（{len(c)} 项）" if has else "文件存在但没有 SESSDATA",
        )
        ok = ok and has
    else:
        table.add_row("cookie", "[yellow]未配置[/yellow]", str(cookie))

    try:
        from .source.bili_api import BiliClient

        client = BiliClient(cookie_file=cookie if cookie.is_file() else None, timeout=8)
        t0 = time.monotonic()
        d = client.view("BV1GJ411x7h7")
        table.add_row(
            "网络", "[green]ok[/green]", f"api.bilibili.com {int((time.monotonic() - t0) * 1000)}ms"
        )
        _ = d
    except TransNoteError as e:
        ok = False
        table.add_row("网络", "[red]失败[/red]", e.message)

    try:
        import faster_whisper  # noqa: F401

        table.add_row("转写引擎", "[green]ok[/green]", f"faster-whisper {faster_whisper.__version__}")
    except ImportError:
        table.add_row("转写引擎", "[yellow]缺失[/yellow]", "pip install -e '.[asr-whisper]'")

    try:
        from .asr.faster_whisper import cuda_status

        gpu_ok, gpu_msg = cuda_status()
        table.add_row(
            "GPU",
            "[green]可用[/green]" if gpu_ok else "[dim]不可用[/dim]",
            gpu_msg,
        )
    except Exception as e:  # 引擎没装时不该让 doctor 崩掉
        table.add_row("GPU", "[dim]未知[/dim]", f"{type(e).__name__}")

    spec = cfg.quality_spec
    table.add_row("质量档位", spec.label, f"{spec.key} · ASR {spec.asr_model}")

    key = cfg.llm.api_key
    if not cfg.llm.enabled:
        table.add_row("大模型", "[dim]已关闭[/dim]", "摘要将使用抽取式")
    elif key:
        masked = f"{key[:5]}…{key[-4:]}" if len(key) > 12 else "已配置"
        preset = cfg.llm.active_preset or "扁平配置"
        table.add_row(
            "大模型",
            "[green]就绪[/green]",
            f"{preset} · {cfg.llm.model} @ {cfg.llm.base_url}（{masked}）",
        )
    else:
        table.add_row("大模型", "[yellow]无 Key[/yellow]", "摘要将使用抽取式（效果弱但不需要网络）")

    data_dir = cfg.data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write_test"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        table.add_row("数据目录", "[green]可写[/green]", str(data_dir))
    except OSError as e:
        ok = False
        table.add_row("数据目录", "[red]不可写[/red]", str(e))

    console.print(table)
    if ok:
        console.print("\n[green]可以开始。[/green]")
    else:
        console.print("\n[yellow]还有问题需要先解决。[/yellow]")
        raise typer.Exit(1)


@app.command()
def grab(
    url: str = typer.Argument(..., help="B 站视频/合集链接，支持 b23.tv 短链"),
    p: str = typer.Option(None, "--p", "-p", help="只处理指定单集，如 3、1,2,5 或 1-9,12"),
    limit: int = typer.Option(None, "--limit", "-n", help="只处理前 N 个分集"),
    subtitle_file: Path = typer.Option(
        None, "--subtitle-file", "-s", help="手动导入字幕（.srt/.json），只用于第一个分集"
    ),
    quality: str = typer.Option(
        None, "--quality", "-q", help="质量档位：draft/fast/balanced/thorough/custom"
    ),
    force: bool = typer.Option(False, "--force", help="忽略已有产物，全部重跑"),
    no_llm: bool = typer.Option(False, "--no-llm", help="不用大模型，改用抽取式摘要"),
    frames: bool = typer.Option(None, "--frames/--no-frames", help="按需截图并用视觉模型转文字"),
    factcheck: bool = typer.Option(None, "--factcheck/--no-factcheck", help="claim 级事实核查（默认读配置）"),
    model: str = typer.Option(None, "--model", "-m", help="本次使用的模型（默认读 config 的 llm.model）"),
    llm_preset: str = typer.Option(
        None, "--llm-preset", help="本次使用的供应商 preset（如 opencode/deepseek）"
    ),
    glossary_mode: str = typer.Option(
        None,
        "--glossary-mode",
        help="术语表来源：off/title/subtitle/title+subtitle（默认读配置）",
    ),
    course_profile: str = typer.Option(
        "auto",
        "--profile",
        help="课程类型预设：auto/programming/math/language/general/none",
    ),
    all_pages: bool = typer.Option(False, "--all", help="处理整个合集（默认只处理链接里 ?p= 指定的那一集）"),
    jobs: int = typer.Option(1, "--jobs", "-j", help="并发分集数（ASR 为 GPU 密集任务，建议 1–2）"),
    timeout_s: float = typer.Option(
        0, "--timeout", help="单阶段超时秒数，0=自动按视频时长（防 hang，不是限制作业）"
    ),
    from_stage: str = typer.Option(
        None,
        "--from-stage",
        help="从指定阶段重跑（acquire/transcribe/normalize/segment/frames/outline/summarize/render），上游仍走缓存",
    ),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """抓取并生成文字稿。"""
    cfg = _load(config)
    if course_profile not in {"auto", "programming", "math", "language", "general", "none"}:
        console.print("[red]--profile 只能是 auto/programming/math/language/general/none[/red]")
        raise typer.Exit(2)
    if glossary_mode and glossary_mode not in {"off", "title", "subtitle", "title+subtitle"}:
        console.print("[red]--glossary-mode 只能是 off/title/subtitle/title+subtitle[/red]")
        raise typer.Exit(2)
    if llm_preset:
        try:
            cfg = cfg.with_llm_preset(llm_preset)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            raise typer.Exit(2) from e
    if quality or model or frames is not None or glossary_mode or factcheck is not None:
        data = cfg.model_dump()
        data["base_dir"] = str(cfg.base_dir)
        if quality:
            data["quality"] = {**data["quality"], "profile": quality}
        if model:
            data["llm"] = {**data["llm"], "model": model}
        if frames is not None:
            data["frames"] = {**data["frames"], "enabled": frames}
        if factcheck is not None:
            data["factcheck"] = {**data["factcheck"], "enabled": factcheck}
        if glossary_mode:
            data["asr"] = {**data["asr"], "glossary_mode": glossary_mode}
        cfg = Config(**data)
        _ = cfg.quality_spec

    only = None
    if p:
        try:
            only = parse_episode_spec(p) or None
        except EpisodeSpecError as e:
            console.print(f"[red]--p 参数格式错误：{e}[/red]")
            raise typer.Exit(2) from e

    from .pipeline.runner import run_course

    try:
        report = run_course(
            cfg,
            url,
            only=only,
            limit=limit,
            subtitle_file=subtitle_file,
            force=force,
            from_stage=from_stage,
            no_llm=no_llm,
            course_profile=course_profile,
            all_pages=all_pages,
            jobs=jobs,
            timeout_s=timeout_s,
            log=_log,
            progress=_progress,
        )
    except TransNoteError as e:
        console.print(f"\n[red]{e.user_text()}[/red]")
        raise typer.Exit(1) from e

    console.print()
    console.print(f"[bold]完成 {report.done}/{len(report.results)}[/bold]")
    if report.failed:
        t = Table(box=None, padding=(0, 2))
        t.add_column("P", style="cyan")
        t.add_column("标题")
        t.add_column("错误", style="red")
        for r in report.failed:
            t.add_row(str(r.idx), r.title[:30], (r.error or "")[:60])
        console.print(t)
        raise typer.Exit(1)


@app.command()
def models(
    config: Path = typer.Option(None, "--config", "-c"),
    llm_preset: str = typer.Option(None, "--llm-preset", help="查询哪套供应商（默认 active_preset）"),
) -> None:
    """列出当前 API Key 可用的模型。换模型用 grab --model，或改 config 的 llm.model。"""
    cfg = _load(config)
    if llm_preset:
        try:
            cfg = cfg.with_llm_preset(llm_preset)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            raise typer.Exit(2) from e
    key = cfg.llm.api_key
    if not key:
        console.print("[yellow]没有配置 API Key，无法查询模型列表[/yellow]")
        raise typer.Exit(1)
    import httpx

    try:
        r = httpx.get(
            f"{cfg.llm.base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=15,
        )
        r.raise_for_status()
        items = r.json().get("data") or []
    except Exception as e:
        console.print(f"[red]查询失败：{type(e).__name__}: {e}[/red]")
        raise typer.Exit(1) from e

    t = Table(box=None, padding=(0, 2))
    t.add_column("模型", style="cyan")
    t.add_column("说明")
    for it in items:
        mid = it.get("id", "")
        t.add_row(mid, "当前使用" if mid == cfg.llm.model else "")
    console.print(t)
    console.print("\n换模型：transnote grab <url> --model <模型名>，或改 config.yaml 的 llm.model")


@app.command()
def status(
    failed_only: bool = typer.Option(False, "--failed", "-f", help="只列失败项，带错误码"),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """列出合集进度。按时长加权，不按单集数。"""
    cfg = _load(config)
    from .pipeline.runner import status as get_status

    rows = get_status(cfg)
    if not rows:
        console.print("还没有处理过任何课程。")
        return

    if not failed_only:
        t = Table(box=None, padding=(0, 2))
        t.add_column("合集", style="cyan")
        t.add_column("进度（完成/总数）", justify="right")
        t.add_column("失败", justify="right")
        t.add_column("更新时间", style="dim")
        for r in rows:
            updated = (r.get("updated_at") or "")[5:16].replace("T", " ") or "-"
            t.add_row(
                r["title"][:30],
                f"{r['percent']:5.1f}%  {r['done']}/{r['total']}",
                str(len(r["failed"])) if r["failed"] else "-",
                updated,
            )
        console.print(t)

    bad = [(r, f) for r in rows for f in r["failed"]]
    if not bad:
        if failed_only:
            console.print("没有失败项。")
        return
    t2 = Table(box=None, padding=(0, 2))
    t2.add_column("合集", style="cyan")
    t2.add_column("单集", justify="right")
    t2.add_column("阶段", style="dim")
    t2.add_column("错误码", style="red")
    t2.add_column("说明", style="dim")
    for r, f in bad[:40]:
        t2.add_row(r["title"][:18], str(f["idx"]), f["stage"] or "-", f["code"] or "-", f["msg"][:50])
    console.print(t2)
    console.print("\n重试：transnote retry <课程ID前缀或标题片段>")


@app.command()
def retry(
    course: str = typer.Argument(..., help="课程 ID 前缀，或标题里的片段"),
    course_profile: str = typer.Option(
        "auto",
        "--profile",
        help="课程类型预设：auto/programming/math/language/general/none",
    ),
    glossary_mode: str = typer.Option(
        None,
        "--glossary-mode",
        help="术语表来源：off/title/subtitle/title+subtitle（默认读配置）",
    ),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """只重跑失败的单集，已完成的不动。"""
    if course_profile not in {"auto", "programming", "math", "language", "general", "none"}:
        console.print("[red]--profile 只能是 auto/programming/math/language/general/none[/red]")
        raise typer.Exit(2)
    if glossary_mode and glossary_mode not in {"off", "title", "subtitle", "title+subtitle"}:
        console.print("[red]--glossary-mode 只能是 off/title/subtitle/title+subtitle[/red]")
        raise typer.Exit(2)
    cfg = _load(config)
    if glossary_mode:
        data = cfg.model_dump()
        data["base_dir"] = str(cfg.base_dir)
        data["asr"] = {**data["asr"], "glossary_mode": glossary_mode}
        cfg = Config(**data)
    from .pipeline.runner import run_course
    from .pipeline.runner import status as get_status

    rows = get_status(cfg)
    hits = [r for r in rows if r["course_id"].startswith(course) or course in r["title"]]
    if len(hits) != 1:
        console.print(f"[red]匹配到 {len(hits)} 个课程，请给更精确的片段[/red]")
        raise typer.Exit(2)
    row = hits[0]
    if not row["failed"]:
        console.print("这个课程没有失败项。")
        return
    idxs = sorted(f["idx"] for f in row["failed"])
    console.print(f"重试 {row['title'][:30]} 的 {len(idxs)} 个失败分集：{idxs}")
    try:
        report = run_course(
            cfg,
            row["source_url"],
            only=idxs,
            course_profile=course_profile,
            log=_log,
            progress=_progress,
        )
    except TransNoteError as e:
        console.print(f"[red]{e.user_text()}[/red]")
        raise typer.Exit(1) from e
    console.print(f"\n完成 {report.done}/{len(report.results)}")
    if report.failed:
        raise typer.Exit(1)


@app.command()
def export(
    course: str = typer.Argument(..., help="课程 ID 前缀，或标题里的片段"),
    fmt: str = typer.Option("docx", "--format", "-f", help="导出格式：docx"),
    out: Path = typer.Option(None, "--out", "-o", help="输出文件路径"),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """把已生成的笔记合并导出（当前支持 docx）。"""
    cfg = _load(config)
    from .pipeline.runner import status as get_status
    from .render.markdown import course_folder_name

    rows = get_status(cfg)
    hits = [r for r in rows if r["course_id"].startswith(course) or course in r["title"]]
    if len(hits) != 1:
        console.print(f"[red]匹配到 {len(hits)} 个课程，请给更精确的片段[/red]")
        raise typer.Exit(2)
    row = hits[0]
    if fmt.lower() != "docx":
        console.print(f"[red]暂不支持格式：{fmt}（目前只有 docx）[/red]")
        raise typer.Exit(2)
    if not cfg.render.export_dir:
        console.print("[red]配置里没有 render.export_dir，无法定位 notes 目录[/red]")
        raise typer.Exit(2)
    folder = course_folder_name(row["title"], row["course_id"])
    base = Path(cfg.render.export_dir) / folder
    files = sorted(base.glob("[0-9][0-9][0-9]-*.md"))
    if not files:
        console.print(f"[red]还没有生成任何笔记：{base}[/red]")
        raise typer.Exit(1)
    items = [(f.stem.split("-", 1)[-1], f.read_text(encoding="utf-8"), f.parent) for f in files]
    target = out or (base / f"{folder}.docx")
    try:
        from .export.docx import merge_to_docx

        merge_to_docx(items, target, course_title=row["title"])
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    console.print(f"已导出 {len(items)} 讲：[bold]{target}[/bold]")


@app.command()
def plan(
    url: str = typer.Argument(..., help="B 站链接"),
    limit: int = typer.Option(20, "--limit", "-n", help="最多显示多少个分集"),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """只列单集清单，不下载不转写。大合集先跑这个再决定处理哪些。"""
    cfg = _load(config)
    from .source.bili_api import BiliClient
    from .source.resolve import build_course, parse_target

    client = BiliClient(cookie_file=cfg.source.cookie.file, timeout=10)
    try:
        course = build_course(client, url, parse_target(url))
    except TransNoteError as e:
        console.print(f"[red]{e.user_text()}[/red]")
        raise typer.Exit(1) from e

    total_ms = sum(p.duration_ms for p in course.pages)
    console.print(f"{course.title} ｜ {course.up_name}")
    console.print(
        f"结构：{course.structure} ｜ {len(course.pages)} 个分集 ｜ 总时长 {total_ms / 3_600_000:.1f} 小时\n"
    )

    t = Table(box=None, padding=(0, 2))
    t.add_column("P", style="cyan", justify="right")
    t.add_column("时长", justify="right")
    t.add_column("标题")
    for p in course.pages[:limit]:
        m, s = divmod(int(p.duration_ms // 1000), 60)
        t.add_row(str(p.page), f"{m}:{s:02d}", p.title[:46])
    console.print(t)
    if len(course.pages) > limit:
        console.print(f"… 还有 {len(course.pages) - limit} 个分集（用 -n 调整显示数量）")
    console.print(f'\n处理示例：\n  transnote grab "{url}" --p 1-3,5\n  transnote grab "{url}" --limit 5')


@app.command()
def estimate(
    url: str = typer.Argument(..., help="B 站链接"),
    quality: str = typer.Option("balanced", "--quality", "-q"),
    course_profile: str = typer.Option(
        "auto",
        "--profile",
        help="课程类型预设：auto/programming/math/language/general/none",
    ),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """开工前估算耗时：合集越大越该先跑这个。跑过一次后按本机实测速度修正。"""
    cfg = _load(config)
    from .quality import estimate_seconds, resolve_profile
    from .source.bili_api import BiliClient
    from .source.resolve import build_course, parse_target

    if course_profile not in {"auto", "programming", "math", "language", "general", "none"}:
        console.print("[red]--profile 只能是 auto/programming/math/language/general/none[/red]")
        raise typer.Exit(2)
    try:
        resolve_profile(quality)  # 提前校验档位名
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(2) from e

    client = BiliClient(cookie_file=cfg.source.cookie.file, timeout=10)
    try:
        course = build_course(client, url, parse_target(url))
    except TransNoteError as e:
        console.print(f"[red]{e.user_text()}[/red]")
        raise typer.Exit(1) from e

    # estimate 也要按"本次档位 + 课程类型预设"算；否则 185P 会按 small 估，
    # 实际 medium 慢一倍，开跑后 ETA 对不上。
    data = cfg.model_dump()
    data["base_dir"] = str(cfg.base_dir)
    data["quality"] = {**data["quality"], "profile": quality}
    cfg = Config(**data)
    if course_profile != "none":
        from .course_profile import apply_course_profile

        cfg, profile_info = apply_course_profile(cfg, course, course_profile)
        if profile_info is not None:
            console.print(f"课程类型：{profile_info.summary}")
    spec = cfg.quality_spec

    gpu_ok = False
    try:
        from .asr.faster_whisper import cuda_status

        gpu_ok, _msg = cuda_status()
    except Exception:
        pass

    measured = None
    try:
        from .store.db import Database

        db = Database(cfg.data_dir / "transnote.db")
        # 设备参与键：GPU 与 CPU 的实测速度不能混用
        device = cfg.asr.device
        if device == "auto":
            device = "cuda" if gpu_ok else "cpu"
        measured = db.get_metric(f"asr_speed:{cfg.asr.provider}:{spec.asr_model}:{device}")
        if measured is None and device == "cuda":
            # 旧版本只记了模型维度的指标，而当时几乎都是 GPU 跑出来的；
            # CPU 不能套用这个值，否则会把估算低估好几倍。
            measured = db.get_metric(f"asr_speed:{cfg.asr.provider}:{spec.asr_model}")
        db.close()
    except Exception:
        pass

    total_ms = sum(p.duration_ms for p in course.pages)
    est = estimate_seconds(
        total_ms, spec, episodes=len(course.pages), measured_speed=measured, has_gpu=gpu_ok
    )
    speed = float(est["speed"])
    src = {
        "measured": "本机实测",
        "gpu": "GPU 经验值",
        "cpu": "CPU 经验值",
    }.get(str(est["speed_source"]), "经验值")
    if est["speed_source"] != "measured":
        src += "，跑一次后按实测修正"

    console.print(
        f"课程：{course.title} ｜ {len(course.pages)} 个分集 ｜ 总时长 {total_ms / 3_600_000:.1f} 小时"
    )
    console.print(f"档位：{spec.label} — ASR {spec.asr_model}")
    console.print(f"速度：{speed:.1f}× 实时（{src}）")
    console.print(
        f"估算：采集 {_short(int(est['fetch']))} + 转写 {_short(int(est['asr']))} "
        f"≈ [bold]{_short(int(est['total']))}[/bold]"
    )
    console.print("[dim]注：视频自带字幕时不需要转写，实际会快很多。[/dim]")
    if len(course.pages) > 50:
        console.print("[yellow]提示：分集较多，建议先跑 --limit 3 验证效果，再全量。[/yellow]")


def _short(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分"
    h, m = divmod(minutes, 60)
    return f"{h} 小时 {m} 分"


@app.command()
def quality(
    course: str = typer.Argument(..., help="课程 ID 前缀，或标题里的片段"),
    as_json: bool = typer.Option(False, "--json", help="输出 JSON（便于改版前后 diff）"),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """查看每一集的笔记质检指标（覆盖率/重复度/篇幅比/事实核查）。

    用途是**对比**：改了提示词或分段策略后，对同样的几集重跑，再跑一次这个命令，
    看覆盖率有没有升、重复度有没有降。指标来自 `summary.json` 的 `usage.quality`。
    """
    import json as _json
    import re as _re

    from .pipeline.runner import status as get_status
    from .store.artifacts import ArtifactStore

    cfg = _load(config)
    rows = get_status(cfg)
    hits = [r for r in rows if r["course_id"].startswith(course) or course in r["title"]]
    if len(hits) != 1:
        console.print(f"[red]匹配到 {len(hits)} 个课程，请给更精确的片段[/red]")
        raise typer.Exit(2)
    row = hits[0]
    store = ArtifactStore(cfg.data_dir)
    base = store.course_dir(row["course_id"]) / "episodes"

    items: list[dict] = []
    for ep_dir in sorted(base.glob("p*")):
        m = _re.fullmatch(r"p(\d+)", ep_dir.name)
        if not m:
            continue
        data = store.read_json(row["course_id"], int(m.group(1)), "summary.json") or {}
        usage = data.get("usage") or {}
        q = usage.get("quality") or {}
        fc = usage.get("factcheck") or {}
        hard_warnings = list(q.get("hard_warnings") or [])
        draft = data.get("markdown")
        if isinstance(draft, str) and draft.strip():
            from .summarize.quality import hard_warnings_for_note

            hard_warnings = hard_warnings_for_note(
                draft,
                content_type=str(data.get("content_type") or ""),
                fallback=hard_warnings,
            )
        items.append(
            {
                "idx": int(m.group(1)),
                "title": data.get("note_title") or "",
                "mode": data.get("mode") or "",
                "chars": q.get("chars") or len(data.get("markdown") or ""),
                "sections": q.get("sections"),
                "coverage": q.get("coverage"),
                "dup": q.get("duplicate_ratio"),
                "emoji": q.get("emoji_headings"),
                "score": usage.get("quality_score"),
                "rounds": usage.get("review_rounds"),
                "factcheck_blocking": fc.get("blocking_count"),
                "factcheck_advisory": fc.get("advisory_count"),
                "warnings": q.get("warnings") or [],
                "hard_warnings": hard_warnings,
                "missing_plan_sections": q.get("missing_plan_sections") or [],
            }
        )

    if not items:
        console.print("这门课还没有生成过笔记。")
        raise typer.Exit(1)

    if as_json:
        console.print_json(_json.dumps({"course": row["title"], "episodes": items}, ensure_ascii=False))
        return

    # 列多、中文标题长：固定不换行 + 省略号，否则窄终端会把表格挤成碎片
    t = Table(box=None, padding=(0, 1), expand=False)
    t.add_column("P", style="cyan", justify="right", no_wrap=True)
    t.add_column("标题", no_wrap=True, max_width=14, overflow="ellipsis")
    t.add_column("字数", justify="right", no_wrap=True)
    t.add_column("节", justify="right", no_wrap=True)
    t.add_column("覆盖", justify="right", no_wrap=True)
    t.add_column("重复", justify="right", no_wrap=True)
    t.add_column("事实", justify="right", no_wrap=True)
    t.add_column("提示", style="dim", no_wrap=True, max_width=20, overflow="ellipsis")
    for it in items:
        cov = it["coverage"]
        dup = it["dup"]
        blocking = it.get("factcheck_blocking")
        t.add_row(
            str(it["idx"]),
            it["title"] or "-",
            str(it["chars"]),
            "-" if it["sections"] is None else str(it["sections"]),
            "-" if cov is None else f"{cov * 100:.0f}%",
            "-" if dup is None else f"{dup * 100:.0f}%",
            "-" if blocking is None else str(blocking),
            "；".join(it["hard_warnings"][:2]),
        )
    console.print(t)

    scanned = [i for i in items if i["coverage"] is not None]
    if scanned:
        avg_cov = sum(float(i["coverage"] or 0) for i in scanned) / len(scanned)
        avg_dup = sum(float(i["dup"] or 0) for i in scanned) / len(scanned)
        blocking_total = sum(int(i.get("factcheck_blocking") or 0) for i in items)
        parts = [f"覆盖 {avg_cov * 100:.0f}%", f"重复 {avg_dup * 100:.0f}%"]
        if any(i.get("factcheck_blocking") is not None for i in items):
            parts.append(f"事实阻塞 {blocking_total}")
        console.print(f"\n[bold]均值[/bold]：{' · '.join(parts)} · 样本 {len(scanned)} 集")
        console.print(
            "[dim]对比方法：改提示词前先 --json 存一份，重跑同样几集后再跑一次，diff 这两个文件。[/dim]"
        )
    else:
        console.print(
            "[dim]这些笔记是旧版本生成的（没有 quality 指标）；用 --from-stage summarize 重跑即可补齐。[/dim]"
        )


@app.command()
def eval_asr(
    url: str = typer.Argument(..., help="分集链接（要能取到视频流）"),
    p: int = typer.Option(1, "--p", help="第几集"),
    models: str = typer.Option("tiny,small", "--models", help="逗号分隔，如 tiny,small,medium"),
    glossary: str = typer.Option("", "--glossary", help="术语表，逗号分隔；会做一次对照实验"),
    terms: str = typer.Option("", "--terms", help="专名清单，逗号分隔；统计命中个数"),
    config: Path = typer.Option(None, "--config", "-c"),
) -> None:
    """对比转写模型/术语表：同一段音频，算 CER 与专名命中。

    参考答案取该集的字幕（需要先跑过一次）；没有字幕就只输出转写和专名命中。
    用于回答"该不该换更大模型/要不要加术语表"这类问题——有数字才有对比。
    """
    import re as _re
    import time as _time

    from .asr.faster_whisper import FasterWhisperEngine
    from .source.media import extract_audio
    from .source.resolve import parse_target
    from .source.ytdlp_adapter import get_streams
    from .store.artifacts import ArtifactStore
    from .store.db import Database

    cfg = _load(config)
    store = ArtifactStore(cfg.data_dir)
    out_dir = cfg.data_dir / "_eval"
    out_dir.mkdir(parents=True, exist_ok=True)
    wav = out_dir / f"eval_p{p}.wav"
    if not wav.exists():
        console.print("下载音频…")
        streams = get_streams(url, cfg.source.cookie.file)
        extract_audio(streams.audio_url, wav, expected_ms=0, timeout_s=600, proxy=cfg.source.proxy)

    ref = ""
    try:
        bvid = parse_target(url).bvid
    except Exception:
        bvid = ""
    db = Database(cfg.data_dir / "transnote.db")
    try:
        row = db.conn.execute(
            "SELECT course_id, idx FROM episodes WHERE bvid=? ORDER BY idx LIMIT 1", (bvid,)
        ).fetchone()
    finally:
        db.close()
    if row:
        man = store.read_json(row["course_id"], row["idx"], "acquire.json") or {}
        cues = (man.get("subtitle") or {}).get("cues") or []
        ref = "".join(c["text"] for c in cues)

    punct = _re.compile(r"[\s，。！？、；：\"'“”‘’（）()\[\]【】《》…—·,.!?;:/\\|*#`~$^&+=<>-]+")

    def norm(s: str) -> str:
        return punct.sub("", s).lower()

    def cer(a: str, b: str) -> float | None:
        a, b = norm(a), norm(b)
        if not a or not b:
            return None
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
            prev = cur
        return prev[-1] / len(a)

    term_list = [x.strip() for x in terms.split(",") if x.strip()]
    prompts = [("", None)]
    if glossary.strip():
        prompts.append(("术语表", glossary.strip()))

    table = Table(box=None, padding=(0, 2))
    for col in ("模型", "提示词", "耗时", "CER", "专名"):
        table.add_column(col)
    for model in [m.strip() for m in models.split(",") if m.strip()]:
        for label, prompt in prompts:
            eng = FasterWhisperEngine(
                model=model,
                device=cfg.asr.device if cfg.asr.device != "auto" else "cuda",
                compute_type="int8",
                language=cfg.asr.language,
                initial_prompt=prompt,
                vad_enabled=cfg.asr.vad.enabled,
            )
            t0 = _time.time()
            chunks = eng.transcribe(wav, 0)
            dt = _time.time() - t0
            text = "".join(c.text for c in chunks)
            score = cer(ref, text)
            hits = sum(1 for x in term_list if norm(x) in norm(text))
            table.add_row(
                model,
                label or "无",
                f"{dt:.1f}s",
                "—" if score is None else f"{score * 100:.1f}%",
                f"{hits}/{len(term_list)}" if term_list else "—",
            )
            (out_dir / f"eval_{model}_{label or 'base'}.txt").write_text(text, encoding="utf-8")
    console.print(table)
    console.print(f"[dim]转写已存到 {out_dir}；CER 以该集字幕为参考（字幕本身也有错，仅供横向对比）[/dim]")


if __name__ == "__main__":
    app()
