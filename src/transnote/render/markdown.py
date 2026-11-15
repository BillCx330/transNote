"""Markdown 渲染。

渲染是纯函数：同样的输入永远得到同样的输出。所以它永远不会"失败"，
也不该包含任何网络或模型调用。
"""

from __future__ import annotations

import re
from typing import Callable
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from ..config import Config
from ..domain.models import Course, Episode, Section, Segment, SubtitleDoc
from ..summarize.schema import NoteSummary
from ..util.timefmt import human_duration, ms_to_ts
from .sanitize import normalize_math, sanitize
from .sanitize import _number_headings as _number_headings  # noqa: F401  向后兼容

_TEMPLATE_DIR = Path(__file__).parent / "templates"

TYPE_LABEL = {
    "programming": "编程",
    "math": "数学",
    "language": "语言",
    "tool": "工具操作",
    "general": "通识",
}


def _is_list_line(s: str) -> bool:
    return bool(re.match(r"^([-*+] |\d+\. )", s))


def _is_table_line(s: str) -> bool:
    return s.startswith("|")


def _tidy(md: str) -> str:
    """收拾多余空行，但**不动代码块内部**。

    Markdown 对空行极其敏感：列表项之间有空行会变成"松散列表"，
    表格行之间有空行会直接把表拆成多个表。但代码块里的空行是有意义的，
    删了会把代码粘在一起。
    """
    lines = [ln.rstrip() for ln in md.split("\n")]
    out: list[str] = []
    in_fence = False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue
        if ln == "":
            nxt = next((x for x in lines[i + 1 :] if x != ""), "")
            prev = next((x for x in reversed(out) if x != ""), "")
            if _is_list_line(prev) and _is_list_line(nxt):
                continue
            if _is_table_line(prev) and _is_table_line(nxt):
                continue
            if out and out[-1] == "":
                continue
        out.append(ln)
    return "\n".join(out).strip() + "\n"


def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        undefined=StrictUndefined,
        trim_blocks=False,
        lstrip_blocks=False,
        keep_trailing_newline=True,
        autoescape=False,
    )


_NUMBERED = re.compile(r"^## \d+[.、]")

# LaTeX 定界符归一：模型有时写 \(...\) / \[...\]，有时写 $...$ / $$...$$。
# 各家渲染器对前者支持不一（Obsidian/Typora/KaTeX 行，GitHub 都不行），
# 统一成 $ / $$ 一套，别处贴出去也最不容易变成"乱码"。
_PAREN_INLINE = re.compile(r"\\\((.+?)\\\)", re.S)
_PAREN_BLOCK = re.compile(r"\\\[(.+?)\\\]", re.S)


def normalize_math(text: str) -> str:
    text = _PAREN_BLOCK.sub(r"$$\1$$", text)
    text = _PAREN_INLINE.sub(r"$\1$", text)
    return text


def _number_headings(md: str) -> str:
    """给二级标题加序号。模型经常忘记编号，交给代码做更稳。

    已经编过号的（如抽取式产出的 `## 1. 全文`）跳过，不重复加。
    """
    out: list[str] = []
    n = 0
    in_fence = False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.startswith("## ") and not _NUMBERED.match(line):
            n += 1
            out.append(f"## {n}. {line[3:].strip()}")
        else:
            out.append(line)
    return "\n".join(out)


_BAD_FS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def note_basename(episode: Episode) -> str:
    """导出文件名。导出与目录必须用同一个函数，否则链接会指到不存在的文件。"""
    name = re.sub(r"^\d+[.、]\s*", "", episode.title.strip())
    name = _BAD_FS.sub("_", name).strip(" .")[:60] or f"p{episode.idx}"
    return f"{episode.idx:03d}-{name}.md"


def course_folder_name(course_title: str, fallback: str) -> str:
    """notes/ 下的课程目录名。导出、目录、docx 必须共用，否则会各写各的。"""
    head = re.split(r"[，,、：:；;|｜]", course_title)[0].strip()
    return _BAD_FS.sub("_", head).strip(" .")[:30] or fallback


def export_note(
    md: str,
    cfg: Config,
    course: Course,
    episode: Episode,
    *,
    frames: list[dict] | None = None,
    frames_root: Path | None = None,
) -> Path | None:
    """把成品另存一份到 notes/<课程>/<序号>-<标题>.md。

    产物目录（data/）是给程序用的，深且带 bvid；人要找笔记时不该去那里翻。
    有截图时一并复制到 notes/<课程>/assets/<单集>/，并把正文里的 frames/ 路径改过去。
    """
    if not cfg.render.export_dir:
        return None
    base = Path(cfg.render.export_dir)
    folder = course_folder_name(course.title, course.id)
    target = base / folder / note_basename(episode)
    target.parent.mkdir(parents=True, exist_ok=True)

    text = md
    if frames and frames_root is not None:
        assets = target.parent / "assets" / episode.id
        assets.mkdir(parents=True, exist_ok=True)
        for f in frames:
            rel = str(f.get("image") or "")
            if not rel:
                continue
            src = Path(frames_root) / rel
            if not src.is_file():
                continue
            name = src.name
            (assets / name).write_bytes(src.read_bytes())
            text = text.replace(f"](frames/{name})", f"](assets/{episode.id}/{name})")

    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    return target


def _link_dest(name: str) -> str:
    """Markdown 链接目标转义。

    标题里带空格或括号时，`[001](001-第 1 讲(上).md)` 会被解析成断链：
    CommonMark 认为空格后的 `1` 是标题、括号会被当成 destination 的边界。
    `%` 也必须先转义，否则已有的百分号会被当成转义序列。
    """
    return (
        name.replace("%", "%25")
        .replace(" ", "%20")
        .replace("(", "%28")
        .replace(")", "%29")
    )


def export_course_index(cfg: Config, course: Course, rows: list[dict]) -> Path | None:
    """生成课程目录：200P 跑完后，没有目录等于没有索引。"""
    if not cfg.render.export_dir or not rows:
        return None
    base = Path(cfg.render.export_dir)
    folder = course_folder_name(course.title, course.id)
    done = [r for r in rows if r.get("done")]
    lines = [
        f"# {course.title}",
        "",
        f"> {course.up_name} ｜ 共 {len(rows)} 讲 ｜ 已生成 {len(done)} 讲",
        "",
        "| # | 标题 | 一句话 |",
        "|---|---|---|",
    ]
    for r in rows:
        title = (r.get("note_title") or r.get("title") or "").replace("|", "／")
        goal = (r.get("learner_goal") or "").replace("|", "／")
        name = r.get("filename") or f"{r['idx']:03d}.md"
        if r.get("done") and cfg.render.link_style == "wiki":
            # Obsidian 双链按文件名解析：[[001-标题|001]]，不用 URL 转义
            cell = f"[[{Path(name).stem}|{r['idx']:03d}]]"
        elif r.get("done"):
            cell = f"[{r['idx']:03d}]({_link_dest(name)})"
        else:
            cell = f"{r['idx']:03d}"
        lines.append(f"| {cell} | {title} | {goal} |")

    target = base / folder / "00-目录.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def make_ts_link(page_url: str, ms: int) -> str:
    """B 站支持 ?t=秒 跳转；URL 里已有参数时要用 &。"""
    sep = "&" if "?" in page_url else "?"
    return f"{page_url}{sep}t={max(0, int(ms) // 1000)}"


def render_note(
    course: Course,
    episode: Episode,
    doc: SubtitleDoc,
    segments: list[Segment],
    sections: list[Section],
    cfg: Config,
    summary: NoteSummary | None = None,
    frames: list[dict] | None = None,
    log: Callable[[str], None] | None = None,
) -> str:
    visible = [s for s in segments if "noise" not in s.flags] if cfg.normalize.drop_noise else segments
    idx = {s.id: s for s in segments}
    by_section: dict[str, list[Segment]] = {}
    for sec in sections:
        by_section[sec.id] = [idx[i] for i in sec.seg_ids if i in idx]

    section_source = sections[0].source if sections else "none"
    issues = [i for i in doc.issues if not i.startswith("coverage")]

    structured = summary is not None and bool(summary.markdown.strip())
    template_name = cfg.render.template if structured else "note.raw.md.j2"

    tmpl = _env().get_template(template_name)
    md = tmpl.render(
        course=course,
        episode=episode,
        doc=doc,
        segments=segments,
        visible_segments=visible,
        sections=sections,
        by_section=by_section,
        section_source=section_source,
        summary=summary,
        body=summary.markdown if summary else "",
        type_label=TYPE_LABEL.get(summary.content_type, "") if summary else "",
        total_bullets=summary.heading_count if summary else 0,
        duration_h=human_duration(episode.duration_ms),
        generated_at=datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
        issues=issues,
        include_raw=cfg.render.include_raw_subtitle,
        raw_segments=visible,
        ts=ms_to_ts,
        ts_link=lambda ms: make_ts_link(episode.page_url, ms),
    )
    # 画面摘录：只放截图 + 视觉转文字；没有截图时完全不出现
    if structured and frames:
        fl = ["", "## 🖼 画面摘录", ""]
        for f in frames:
            at = int(f.get("at_ms") or 0)
            ts = ms_to_ts(at)
            title = str(f.get("section_title") or "").strip()
            # 链接文字里带“画面”二字：卫生层的时间戳清洗不会把它当噪声删掉
            head = f"### [画面 {ts}]({make_ts_link(episode.page_url, at)})"
            fl.append(f"{head} {title}".rstrip())
            fl.append("")
            fl.append(f"![画面 {ts}](frames/{Path(str(f.get('image') or '')).name})")
            text = str(f.get("text") or "").strip()
            if text and "无有效画面信息" not in text:
                fl.append("")
                fl.append(text)
            fl.append("")
        md = md.rstrip() + "\n" + "\n".join(fl)

    # 开启「标时间戳」时，在文末追加可跳转的时间轴（正文仍保持干净，
    # 避免时间标记打断阅读；默认关闭）。
    # 只有 1 个章节时时间轴等于"全文 → 0:00"，没有导航价值，直接不加。
    if structured and cfg.render.timestamps and len(sections) >= 2:
        tl = ["", "## ⏱ 时间轴", ""]
        for sec in sections:
            tl.append(
                f"- [{ms_to_ts(sec.start_ms)}]({make_ts_link(episode.page_url, sec.start_ms)}) "
                f"{sec.title}"
            )
        md = md.rstrip() + "\n" + "\n".join(tl) + "\n"

    if structured and cfg.render.link_style == "wiki":
        md = md.rstrip() + "\n\n---\n\n返回目录：[[00-目录]]\n"

    # 统一走卫生层：格式类问题集中修，修不了的警告也会记下来
    report = sanitize(md, timestamps=cfg.render.timestamps)
    if report.fixes and log:
        log("  排版自动修复：" + "；".join(report.fixes[:4]))
    if report.warnings and log:
        log("  ⚠ 排版警告：" + "；".join(report.warnings[:4]))
    return report.text
