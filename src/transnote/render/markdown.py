"""Markdown 渲染。

渲染是纯函数：同样的输入永远得到同样的输出。所以它永远不会"失败"，
也不该包含任何网络或模型调用。
"""

from __future__ import annotations

import json
import re
import hashlib
from typing import Callable
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from ..config import Config
from ..domain.models import Course, Episode, Section, Segment, SubtitleDoc
from ..summarize.schema import NoteSummary
from ..util.timefmt import human_duration, ms_to_ts
from .sanitize import sanitize

# 这两个函数曾经在本模块也有一份实现（而且不跳代码块，会在代码里乱改 LaTeX），
# 把 sanitize 的安全版本遮蔽了。现在只做 re-export：统一由卫生层提供，
# 老的 `from transnote.render.markdown import normalize_math` 仍然可用。
from .sanitize import _number_headings as _number_headings  # noqa: F401
from .sanitize import normalize_math as normalize_math  # noqa: F401

_TEMPLATE_DIR = Path(__file__).parent / "templates"

TYPE_LABEL = {
    "programming": "编程",
    "math": "数学",
    "language": "语言",
    "tool": "工具操作",
    "general": "通识",
}


def _yaml_scalar(value) -> str:
    """把任意文本输出成安全的 YAML 双引号标量。

    JSON 字符串是 YAML 1.2 的子集，且会把 `"`、`\\`、换行、控制字符
    全部转义；比手写 `"{{ value }}"` 安全，也比引入额外依赖便宜。
    """
    return json.dumps("" if value is None else str(value), ensure_ascii=False)


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        undefined=StrictUndefined,
        trim_blocks=False,
        lstrip_blocks=False,
        keep_trailing_newline=True,
        autoescape=False,
    )
    env.filters["yaml_scalar"] = _yaml_scalar
    return env


_BAD_FS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def note_basename(episode: Episode) -> str:
    """导出文件名。导出与目录必须用同一个函数，否则链接会指到不存在的文件。"""
    name = re.sub(r"^\d+[.、]\s*", "", episode.title.strip())
    name = _BAD_FS.sub("_", name).strip(" .")[:60] or f"p{episode.idx}"
    return f"{episode.idx:03d}-{name}.md"


def _course_folder_stem(course_title: str, fallback: str) -> str:
    head = re.split(r"[，,、：:；;|｜]", course_title)[0].strip()
    return _BAD_FS.sub("_", head).strip(" .")[:30] or fallback


def legacy_course_folder_name(course_title: str, fallback: str) -> str:
    """2026-11-22 之前的目录名；只用于迁移，不要再用于新产物。"""
    return _course_folder_stem(course_title, fallback)


def course_folder_name(course_title: str, fallback: str) -> str:
    """notes/ 下的课程目录名。导出、目录、docx 必须共用，否则会各写各的。

    末尾带 fallback 的短 hash：两门课标题前 30 字相同也不会共用目录。
    """
    stem = _course_folder_stem(course_title, fallback)[:30]
    suffix = hashlib.sha1((fallback or "").encode("utf-8")).hexdigest()[:8]
    return f"{stem}-{suffix}"


def migrate_note_folders(cfg: Config) -> list[str]:
    """把旧的无 hash notes/ 和 docx 目录迁移到新目录名；幂等。"""
    if not cfg.render.export_dir:
        return []
    from ..store.db import Database

    db = Database(cfg.data_dir / "transnote.db")
    try:
        courses = db.list_courses()
    finally:
        db.close()
    moved: list[str] = []
    base = Path(cfg.render.export_dir)
    exports = cfg.data_dir / "exports"
    for c in courses:
        old = legacy_course_folder_name(c["title"], c["id"])
        new = course_folder_name(c["title"], c["id"])
        if old == new:
            continue
        old_dir, new_dir = base / old, base / new
        if old_dir.is_dir() and not new_dir.exists():
            old_dir.rename(new_dir)
            moved.append(f"{old} -> {new}")
        old_docx, new_docx = exports / f"{old}.docx", exports / f"{new}.docx"
        if old_docx.is_file() and not new_docx.exists():
            old_docx.rename(new_docx)
            moved.append(f"{old}.docx -> {new}.docx")
    return moved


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
        # 只复制正文实际引用的图：关掉内联和附录时不要留下孤儿 assets。
        referenced = set(re.findall(r"!\[[^\]]*\]\(frames/([^)\s]+)\)", text))
        if referenced:
            assets = target.parent / "assets" / episode.id
            assets.mkdir(parents=True, exist_ok=True)
            for f in frames:
                rel = str(f.get("image") or "")
                if not rel:
                    continue
                src = Path(frames_root) / rel
                if not src.is_file() or src.name not in referenced:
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


def read_course_index(
    cfg: Config,
    course: Course,
    *,
    before_idx: int | None = None,
    limit: int = 40,
    max_chars: int = 4000,
) -> str:
    """读回 `00-目录.md`，拼成规划提示词里的“前情提要”。

    只在目录存在时生效；第一次全量跑时目录还没有生成，规划就按无前情处理。
    目录的 `#` 列可能是 `[001](...)`、`[[001-标题|001]]` 或纯 `001`，所以
    不能简单按 `|` 切；标题/一句话取最后两列，避免被 wiki 链接里的 `|` 干扰。
    """
    if not cfg.render.export_dir:
        return ""
    folder = course_folder_name(course.title, course.id)
    path = Path(cfg.render.export_dir) / folder / "00-目录.md"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    rows: list[str] = []
    for line in text.splitlines():
        if not line.startswith("|") or not line.rstrip().endswith("|"):
            continue
        first = line.split("|", 2)[1] if line.startswith("|") else ""
        m_idx = re.search(r"\d{1,4}", first)
        idx = int(m_idx.group()) if m_idx else None
        if before_idx is not None and idx is not None and idx >= before_idx:
            continue
        # 贪婪的 `.*` 吃掉前两列；最后两列才是标题和一句话。
        m = re.match(r"^\|.*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*$", line)
        if not m:
            continue
        title = m.group(1).strip()
        goal = m.group(2).strip()
        if not title or title in {"标题", "---"} or set(title) <= set("-: "):
            continue
        prefix = f"P{idx:03d} " if idx is not None else ""
        rows.append(f"- {prefix}{title}：{goal}" if goal else f"- {prefix}{title}")

    if not rows:
        return ""
    return "\n".join(rows[-max(1, limit):])[:max_chars]


def make_ts_link(page_url: str, ms: int) -> str:
    """B 站支持 ?t=秒 跳转；URL 里已有参数时要用 &。"""
    sep = "&" if "?" in page_url else "?"
    return f"{page_url}{sep}t={max(0, int(ms) // 1000)}"


def _demote_frame_text(text: str) -> str:
    """把画面 OCR 文本里的标题降级为四级标题。

    视觉模型读图时会自己写 `## 代码`、`## 画面要点` 这类小标题。原样拼到
    文末的「画面摘录」下，它们会变成笔记的顶层小节，污染目录和阅读结构。
    代码块里的 `# 注释` 不能被误伤。
    """
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        m = re.match(r"^#{1,6}\s+(.*)$", line) if not in_fence else None
        if m:
            out.append("#### " + m.group(1).strip())
        else:
            out.append(line)
    return "\n".join(out)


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
    body = summary.markdown if summary else ""
    if structured and not cfg.render.inline_frames:
        # 用户关闭“正文内联截图”：旧摘要里已经写进去的 frames/ 图片也一并去掉。
        body = re.sub(r"!\[[^\]]*\]\(frames/[^)]+\)\s*", "", body).strip()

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
        body=body,
        type_label=TYPE_LABEL.get(summary.content_type, "") if summary else "",
        total_bullets=summary.heading_count if summary else 0,
        duration_h=human_duration(episode.duration_ms),
        generated_at=datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
        issues=issues,
        include_raw=cfg.render.include_raw_subtitle,
        emoji_headings=cfg.render.emoji_headings,
        raw_segments=visible,
        ts=ms_to_ts,
        ts_link=lambda ms: make_ts_link(episode.page_url, ms),
    )
    # 画面摘录：只放截图 + 视觉转文字；已在正文内联引用的帧不重复出现。
    if structured and frames and cfg.render.frame_appendix:
        inline = set(re.findall(r"!\[[^\]]*\]\(frames/([^)\s]+)\)", body))
        frames = [
            f for f in frames
            if Path(str(f.get("image") or "")).name not in inline
        ]
    if structured and frames and cfg.render.frame_appendix:
        head = "## 🖼 画面摘录" if cfg.render.emoji_headings else "## 画面摘录"
        fl = ["", head, ""]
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
                fl.append(_demote_frame_text(text))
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

    # 统一走卫生层：格式类问题集中修，修不了的警告也会记下来。
    # 原始转写模板的逐段时间戳是兜底笔记唯一的时间锚点，不受“正文标时间戳”
    # 开关影响；该开关只控制结构化笔记正文/时间轴。
    report = sanitize(md, timestamps=cfg.render.timestamps or not structured)
    if report.fixes and log:
        log("  排版自动修复：" + "；".join(report.fixes[:4]))
    if report.warnings and log:
        log("  ⚠ 排版警告：" + "；".join(report.warnings[:4]))
    return report.text
