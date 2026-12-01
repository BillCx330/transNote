"""笔记生成测试：验证三轮流程、审校循环的收敛与降级。不联网、不花钱。"""

from __future__ import annotations

from transnote.domain.models import Section, Segment
from transnote.llm.client import Usage
from transnote.summarize import summarize_extractive
from transnote.summarize.author import author_note, refine, review_once

PLAN_PROMPT_MARK = "你在为一段课堂录像设计笔记结构"

DRAFT = """## 1. 元组的定义

用小括号定义，元素之间用逗号分隔。

```python
t = (1, 2, 3)
```

### 单元素陷阱

写 (100) 得到的是 int。
"""

REVISED = """## 1. 元组的定义

用小括号定义，元素之间用逗号分隔。

```python
t = (1, 2, 3)
```

### 单元素陷阱

写 (100) 得到的是 int，必须写成 (100,)。

### 老师的补充

老师提到他在项目里用元组存配置项，避免被下游代码误改。
"""


class FakeClient:
    model = "fake-model"

    def __init__(
        self,
        plan: dict | None = None,
        draft: str = "",
        reviews: list[dict] | None = None,
        review_fail: bool = False,
        plan_fail: bool = False,
    ):
        self.plan = plan or {
            "content_type": "programming",
            "note_title": "元组 tuple",
            "learner_goal": "能定义、索引、切片元组",
            "sections": [
                {"title": "元组的定义", "role": "定义", "hint": "写法与单元素陷阱", "from": 1, "to": 2}
            ],
        }
        self.draft = draft
        self.reviews = list(reviews or [])
        self.review_fail = review_fail
        self.plan_fail = plan_fail
        self.usage = Usage()
        self.json_calls = 0
        self.md_calls = 0
        self.plan_user = ""
        self.review_users: list[str] = []
        self.md_users: list[str] = []
        self.md_tokens: list[int] = []

    def chat_json(
        self, system: str, user: str, *, max_tokens: int = 3000, reasoning_effort: str | None = None
    ) -> dict:
        self.usage.calls += 1
        self.json_calls += 1
        if PLAN_PROMPT_MARK in user:
            self.plan_user = user
            if self.plan_fail:
                raise RuntimeError("plan boom")
            return self.plan
        if "你在审校一份课程笔记" in user:
            self.review_users.append(user)
        if self.review_fail:
            raise RuntimeError("review boom")
        if self.reviews:
            return self.reviews.pop(0)
        return {"score": 90, "issues": [], "verdict": "pass", "revised": ""}

    def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
        self.usage.calls += 1
        self.md_calls += 1
        self.md_users.append(user)
        self.md_tokens.append(max_tokens)
        return self.draft


def _segs(n: int = 30, pad: int = 0) -> list[Segment]:
    return [
        Segment(
            id=f"seg_{i:06d}",
            start_ms=i * 5000,
            end_ms=i * 5000 + 4000,
            text="元组用小括号定义" + ("内容" * pad),
            source="asr",
        )
        for i in range(1, n + 1)
    ]


def test_loop_revises_then_passes():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 70,
                "issues": [{"type": "压缩", "detail": "延伸讲解被压成一句"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {"score": 88, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    summary = author_note(client, "Python 课", "46. 元组", _segs())

    assert summary.mode == "llm"
    assert summary.note_title == "元组 tuple"
    assert summary.content_type == "programming"
    assert "老师的补充" in summary.markdown  # 采纳了第一轮修改
    assert summary.usage["quality_score"] == 88
    assert summary.usage["review_rounds"] == 2
    assert client.md_calls == 1  # 正文只写一次


def test_pass_on_first_round_keeps_draft():
    client = FakeClient(draft=DRAFT, reviews=[{"score": 92, "issues": [], "verdict": "pass", "revised": ""}])
    summary = author_note(client, "c", "e", _segs())
    assert summary.markdown == DRAFT.strip()
    assert summary.usage["review_rounds"] == 1


def test_verdict_pass_can_converge_below_numeric_threshold():
    """审校明确 pass 且没有硬问题时，不被机械阈值强行多审一轮。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[{"score": 78, "issues": [], "verdict": "pass", "revised": ""}],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=2, quality_threshold=90)
    assert summary.usage["review_rounds"] == 1
    assert summary.markdown == DRAFT.strip()


def test_rejects_revision_that_looks_truncated():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 60,
                "issues": [{"type": "结构", "detail": "x"}],
                "verdict": "revise",
                "revised": "## 1. 元组\n\n短。",
            }
        ],
    )
    summary = author_note(client, "c", "e", _segs())
    assert summary.markdown == DRAFT.strip()  # 不肯用被截断的稿
    assert summary.usage["review_rounds"] == 1


def test_review_failure_keeps_draft():
    client = FakeClient(draft=DRAFT, review_fail=True)
    summary = author_note(client, "c", "e", _segs())
    assert "## 1. 元组的定义" in summary.markdown
    assert summary.usage["review_rounds"] == 1


def test_review_can_be_disabled():
    client = FakeClient(draft=DRAFT)
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=0)
    assert summary.markdown == DRAFT.strip()
    assert summary.usage["review_rounds"] == 0
    assert client.json_calls == 1  # 只有规划


def test_loop_stops_at_max_rounds():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 50,
                "issues": [{"type": "遗漏", "detail": "x"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {
                "score": 55,
                "issues": [{"type": "遗漏", "detail": "y"}],
                "verdict": "revise",
                "revised": REVISED + "\n\n再补一段。",
            },
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=2)
    assert summary.usage["review_rounds"] == 2
    assert summary.usage["quality_score"] == 55


def test_high_score_with_fabrication_issue_keeps_looping():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 90,
                "issues": [{"type": "编造", "detail": "编了一个 API"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {"score": 95, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    summary = author_note(client, "c", "e", _segs())
    assert summary.usage["review_rounds"] == 2  # 有编造不能直接放行


def test_refine_returns_draft_when_no_rounds():
    client = FakeClient(draft=DRAFT)
    final, score, rounds = refine(client, DRAFT, _segs(), max_rounds=0)
    assert final == DRAFT and rounds == 0 and score == 0


def test_strips_h1_from_model_output():
    client = FakeClient(draft="# 元组\n\n" + DRAFT)
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=0)
    assert summary.markdown.startswith("## 1.")


def test_plan_fallback_when_empty():
    client = FakeClient(
        plan={"content_type": "unknown", "note_title": "", "sections": []},
        draft=DRAFT,
    )
    summary = author_note(client, "c", "episode-x", _segs(), max_review_rounds=0)
    assert summary.note_title == "episode-x"
    assert summary.content_type == "general"
    assert summary.plan is not None and summary.plan.sections


def test_long_transcript_uses_parts_and_merge():
    segs = _segs(n=60, pad=400)
    client = FakeClient(draft=DRAFT)
    summary = author_note(client, "c", "e", segs, max_review_rounds=0, max_chars=3000)
    assert client.md_calls >= 3  # 多段撰写 + 合并
    assert "## 1." in summary.markdown


def test_plan_gets_content_when_segments_are_few_but_long():
    """段数少、每段极长时，len//4 会等于 0——规划不能收到空转写。"""
    segs = [
        Segment(
            id=f"seg_{i:06d}",
            start_ms=i * 600_000,
            end_ms=i * 600_000 + 300_000,
            text="这一讲讲的是元组的不可变性" * 200,
            source="asr",
        )
        for i in (1, 2)
    ]
    client = FakeClient(draft=DRAFT)
    author_note(client, "c", "e", segs, max_review_rounds=0, max_chars=3000)
    assert "元组的不可变性" in client.plan_user


def test_extractive_fallback_builds_markdown():
    segs = [
        Segment(
            id="seg_000001", start_ms=0, end_ms=9000, text="元组是不可变序列，用小括号定义。", source="asr"
        ),
        Segment(
            id="seg_000002", start_ms=9000, end_ms=18000, text="元组支持索引访问和切片操作。", source="asr"
        ),
    ]
    section = Section(
        id="sec_01",
        idx=1,
        title="元组基础",
        start_ms=0,
        end_ms=18000,
        seg_ids=["seg_000001", "seg_000002"],
        source="view_point",
    )
    summary = summarize_extractive("元组", [section], segs)
    assert summary.mode == "extractive"
    assert summary.markdown.startswith("## 1. 元组基础")
    assert summary.heading_count == 1


def test_extractive_ignores_noise():
    segs = [
        Segment(id="seg_000001", start_ms=0, end_ms=1000, text="嗯", source="asr", flags=["noise"]),
        Segment(id="seg_000002", start_ms=1000, end_ms=9000, text="这是一句有效的内容描述。", source="asr"),
    ]
    section = Section(
        id="sec_01",
        idx=1,
        title="第 1 节",
        start_ms=0,
        end_ms=9000,
        seg_ids=["seg_000001", "seg_000002"],
        source="fixed",
    )
    summary = summarize_extractive("t", [section], segs)
    assert "嗯" not in summary.markdown


def test_score_describes_the_kept_draft():
    """停止迭代时不采纳新稿，但分数必须描述手上这份稿，不能回退一轮。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 70,
                "issues": [{"type": "压缩", "detail": "x"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {
                "score": 71,
                "issues": [{"type": "压缩", "detail": "y"}],
                "verdict": "revise",
                "revised": REVISED + "\n补一句。",
            },
        ],
    )
    final, score, rounds = refine(client, DRAFT, _segs(), max_rounds=2, threshold=80)
    assert final == REVISED.strip()  # 保留上一轮修改稿
    assert score == 71  # 71 描述的就是这份稿
    assert rounds == 2


class _FakeLlmClient:
    model = "fake"

    def close(self):
        pass


def _summarize_inputs():
    from transnote.domain.models import Course, Episode

    course = Course(
        id="BVx", source_url="u", bvid="BVx", title="课", up_name="up", cover_url="", structure="pages"
    )
    ep = Episode(
        id="e", course_id="BVx", idx=1, bvid="BVx", cid=1, title="第一讲", duration_ms=60_000, page_url="u"
    )
    sec = Section(id="sec_01", idx=1, title="第一章", start_ms=0, end_ms=60_000, seg_ids=["seg_000001"])
    segs = [
        Segment(
            id="seg_000001", start_ms=0, end_ms=60_000, text="元组是不可变序列，用小括号定义。", source="asr"
        )
    ]
    return course, ep, [sec], segs


def test_auth_error_is_not_swallowed(monkeypatch):
    """登录失效必须上抛（触发熔断），不能伪装成"这集降级成抽取式"。"""
    import pytest

    import transnote.summarize as summarize_mod
    from transnote.config import Config
    from transnote.errors import ErrorCode, FatalError
    from transnote.summarize import summarize as summarize_fn

    monkeypatch.setattr(summarize_mod, "build_client", lambda _cfg, **_k: _FakeLlmClient())

    def boom(*_a, **_k):
        raise FatalError(ErrorCode.AUTH_REQUIRED, "cookie expired")

    monkeypatch.setattr(summarize_mod, "author_note", boom)

    with pytest.raises(FatalError):
        summarize_fn(Config(), *_summarize_inputs())


def test_summarize_passes_glossary_and_course_map_to_author(tmp_path, monkeypatch):
    """术语表和 00-目录.md 前情要真正接线到 author_note，而不是只存在配置里。"""
    from dataclasses import replace

    import transnote.summarize as summarize_mod
    from transnote.config import Config
    from transnote.render.markdown import course_folder_name
    from transnote.summarize import summarize as summarize_fn
    from transnote.summarize.schema import NoteSummary

    monkeypatch.setattr(summarize_mod, "build_client", lambda _cfg, **_k: _FakeLlmClient())

    course, ep, sections, segs = _summarize_inputs()
    ep = replace(ep, idx=2)
    cfg = Config(
        app={"data_dir": tmp_path / "data"},
        base_dir=tmp_path,
        render={"export_dir": tmp_path / "notes"},
        asr={"initial_prompt": "Copilot、PyTorch"},
    )
    index = tmp_path / "notes" / course_folder_name(course.title, course.id) / "00-目录.md"
    index.parent.mkdir(parents=True)
    index.write_text(
        "| # | 标题 | 一句话 |\n|---|---|---|\n"
        "| 001 | 元组定义 | 能定义元组 |\n"
        "| 002 | 当前讲 | 不应进入前情 |\n",
        encoding="utf-8",
    )

    captured: dict = {}

    def fake_author(*_args, **kwargs):
        captured.update(kwargs)
        return NoteSummary(mode="llm", model="fake", markdown="## 1. 内容\n\n正文。\n")

    monkeypatch.setattr(summarize_mod, "author_note", fake_author)
    out = summarize_fn(cfg, course, ep, sections, segs)

    assert out.mode == "llm"
    assert captured["glossary"] == "Copilot、PyTorch"
    assert "P001 元组定义：能定义元组" in captured["course_map"]
    assert "当前讲" not in captured["course_map"]


def test_other_llm_failures_still_degrade(monkeypatch):
    import transnote.summarize as summarize_mod
    from transnote.config import Config
    from transnote.errors import ErrorCode, FatalError
    from transnote.summarize import summarize as summarize_fn

    monkeypatch.setattr(summarize_mod, "build_client", lambda _cfg, **_k: _FakeLlmClient())

    def boom(*_a, **_k):
        raise FatalError(ErrorCode.LLM_FAILED, "500")

    monkeypatch.setattr(summarize_mod, "author_note", boom)
    out = summarize_fn(Config(), *_summarize_inputs())
    assert out.mode == "extractive"
    assert "元组是不可变序列" in out.markdown


def test_mechanical_hints_only_feed_the_first_review_round():
    """机械质检的"疑似漏写"只该喂第一轮：改过之后是否还缺，由评审自己判断。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 60,
                "issues": [{"type": "遗漏", "detail": "x"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {
                "score": 70,
                "issues": [{"type": "遗漏", "detail": "y"}],
                "verdict": "revise",
                "revised": REVISED + "\n再补。",
            },
        ],
    )
    refine(client, DRAFT, _segs(), max_rounds=2, threshold=95, hints=["特征值与对角化"])

    assert len(client.review_users) == 2
    assert "特征值与对角化" in client.review_users[0]
    assert "特征值与对角化" not in client.review_users[1]


def test_part_writing_is_told_what_is_already_written():
    """分段撰写时后一段要知道前一段写过什么，否则合并阶段会出现重复小节。"""
    segs = _segs(n=60, pad=400)
    client = FakeClient(draft=DRAFT)
    author_note(client, "c", "e", segs, max_review_rounds=0, max_chars=3000)

    part_prompts = [u for u in client.md_users if "第" in u and "部分" in u]
    assert part_prompts, client.md_users[:1]
    assert any("已经写过的小节" in u for u in part_prompts)


def test_author_note_records_quality_metrics():
    """质检结果要落进 summary.usage，否则 quality 命令和跨版本对比都无从谈起。"""
    client = FakeClient(draft=DRAFT)
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=0)
    q = summary.usage.get("quality")
    assert isinstance(q, dict)
    assert q["sections"] >= 1
    assert "coverage" in q and "duplicate_ratio" in q


def test_visual_context_reaches_the_writer():
    """画面文字要进写作提示词：转写把 Copilot 听成 CELINE 时，只有画面能校准。"""
    client = FakeClient(draft=DRAFT)
    author_note(
        client,
        "c",
        "e",
        _segs(),
        max_review_rounds=0,
        visual="[00:06] 画面显示 Copilot、GPT-4 Turbo、DALL·E 3；未见 GB14top",
    )
    writes = [u for u in client.md_users if "结构：" in u]
    assert writes
    assert "画面信息" in writes[0]
    assert "GPT-4 Turbo" in writes[0]
    assert "以画面为准" in writes[0]


def test_no_visual_block_when_frames_disabled():
    client = FakeClient(draft=DRAFT)
    author_note(client, "c", "e", _segs(), max_review_rounds=0)
    writes = [u for u in client.md_users if "结构：" in u]
    assert writes and "画面信息（从视频截图提取" not in writes[0]


def test_refine_collects_all_issues():
    """审校的结构化问题要能拿到：以前只打印第一条，其余丢掉。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 60,
                "issues": [{"type": "遗漏", "detail": "a"}, {"type": "编造", "detail": "b"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {
                "score": 70,
                "issues": [{"type": "重复", "detail": "c"}],
                "verdict": "revise",
                "revised": REVISED,
            },
        ],
    )
    sink: list[dict] = []
    refine(client, DRAFT, _segs(), max_rounds=2, threshold=95, issues_out=sink)
    assert [x["type"] for x in sink] == ["遗漏", "编造", "重复"]


def test_author_note_stores_review_issues():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 60,
                "issues": [{"type": "遗漏", "detail": "少了一节"}],
                "verdict": "revise",
                "revised": REVISED,
            }
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=1, quality_threshold=95)
    issues = summary.usage["review"]["issues"]
    assert issues and issues[0]["type"] == "遗漏"


def test_short_merge_falls_back_to_concatenated_parts():
    """合并调用可能把内容压掉：明显变短（<80%）就改用各段拼接，而不是照样落盘。"""

    class ShortMerge(FakeClient):
        def chat_markdown(self, system, user, *, max_tokens=4000):
            self.usage.calls += 1
            self.md_calls += 1
            self.md_users.append(user)
            if "合并" in user or "片段1" in user:
                return "## 1. 极简\n\n太短了。"
            return self.draft

    client = ShortMerge(draft=DRAFT)
    summary = author_note(client, "c", "e", _segs(n=60, pad=400), max_review_rounds=0, max_chars=3000)
    assert summary.markdown.count("## ") >= 2  # 拼接稿保留了各段小节，不是那条极简合并
    assert "太短了" not in summary.markdown


def test_second_review_carries_previous_issues():
    """第二轮要带上第一轮的问题，否则每轮从零开始、同样的问题反复发现。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 60,
                "issues": [{"type": "遗漏", "detail": "没写代码解释器"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {"score": 62, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    refine(client, DRAFT, _segs(), max_rounds=2, threshold=80)
    assert len(client.review_users) == 2
    assert "上一轮已经指出的问题" in client.review_users[1]
    assert "没写代码解释器" in client.review_users[1]
    assert "上一轮已经指出的问题" not in client.review_users[0]


def test_issue_count_dropping_keeps_iterating():
    """分数没涨但问题从 3 条降到 1 条，说明在收敛，不该停。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 70,
                "issues": [
                    {"type": "a", "detail": "1"},
                    {"type": "b", "detail": "2"},
                    {"type": "c", "detail": "3"},
                ],
                "verdict": "revise",
                "revised": REVISED,
            },
            {
                "score": 70,
                "issues": [{"type": "a", "detail": "1"}],
                "verdict": "revise",
                "revised": REVISED + "\n再改。",
            },
            {"score": 72, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    _, _, rounds = refine(client, DRAFT, _segs(), max_rounds=3, threshold=95)
    assert rounds == 3  # 没有在第二轮停掉


def test_issue_count_and_score_stalled_stops():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {"score": 70, "issues": [{"type": "a", "detail": "1"}], "verdict": "revise", "revised": REVISED},
            {"score": 70, "issues": [{"type": "a", "detail": "1"}], "verdict": "revise", "revised": REVISED},
        ],
    )
    _, _, rounds = refine(client, DRAFT, _segs(), max_rounds=3, threshold=95)
    assert rounds == 2


def test_issue_round_is_recorded():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 60,
                "issues": [{"type": "遗漏", "detail": "a"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {
                "score": 61,
                "issues": [{"type": "重复", "detail": "b"}],
                "verdict": "revise",
                "revised": REVISED,
            },
        ],
    )
    sink: list[dict] = []
    refine(client, DRAFT, _segs(), max_rounds=2, threshold=95, issues_out=sink)
    assert [x["round"] for x in sink] == [1, 2]


def test_worse_revision_rolls_back_to_best_draft():
    """实跑遇到 79 分 → 改完 62 分还照样落盘：越改越差比不改更糟。"""
    longer = REVISED + "\n" + "补充内容。" * 60
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 79,
                "issues": [{"type": "遗漏", "detail": "少了单元素陷阱"}],
                "verdict": "revise",
                "revised": longer,
            },
            {
                "score": 62,
                "issues": [{"type": "压缩", "detail": "删太多"}],
                "verdict": "revise",
                "revised": longer,
            },
        ],
    )
    draft, score, rounds = refine(client, DRAFT, _segs(), max_rounds=2, threshold=80)
    assert score == 79
    assert draft == DRAFT  # 回到第一稿，而不是被改坏的那版
    assert rounds == 2


def test_emoji_can_be_turned_off():
    """emoji 应当是可选项：关掉后提示词不要求、质检也不告警。"""
    client = FakeClient(draft=DRAFT)
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=0, emoji=False)

    write_prompt = next(u for u in client.md_users if "结构：" in u)
    assert "不要使用 emoji" in write_prompt
    assert "每个 `##` 标题前加" not in write_prompt
    assert not any("emoji" in w for w in summary.usage["quality"]["warnings"])


def test_emoji_on_is_optional():
    client = FakeClient(draft=DRAFT)
    author_note(client, "c", "e", _segs(), max_review_rounds=0)
    write_prompt = next(u for u in client.md_users if "结构：" in u)
    assert "标题可以带一个" in write_prompt
    assert "每个 `##` 标题前加" not in write_prompt


def test_plan_sample_covers_tail_and_spreads_across_course():
    """长课规划不能只取最后一句；最后一个采样窗口必须贴住全文末尾。"""
    from transnote.summarize.author import _sample_for_plan

    segs = [
        Segment(
            id=f"s{i}",
            start_ms=i * 10_000,
            end_ms=i * 10_000 + 9_000,
            text="课程内容" * 125,
            source="asr",
        )
        for i in range(200)
    ]
    out = _sample_for_plan(segs, 20_000)
    assert out[0].id == "s0"
    assert out[-1].id == "s199"
    assert len(out) < len(segs)
    assert len({s.start_ms // 60_000 for s in out}) >= 5


def test_merge_by_headings_keeps_code_blocks_and_blank_lines():
    from transnote.summarize.author import merge_by_headings

    a = "## 代码\n\n```python\ndef f():\n    return 1\n\ndef g():\n    return 1\n```\n"
    b = "## 代码\n\n```python\ndef f():\n    return 1\n\ndef g():\n    return 1\n```\n"
    out = merge_by_headings([a, b])
    assert out.count("## 代码") == 1
    assert out.count("```") == 2  # 闭合围栏不能被去重删掉
    assert out.count("return 1") == 2  # 代码块内部重复行必须保留
    assert "\n\n" in out


def test_long_note_writes_by_plan_groups_without_global_merge():
    from transnote.summarize.schema import NotePlan, PlanSection

    class GroupClient(FakeClient):
        def __init__(self, plan):
            super().__init__(plan=plan)
            self.group_users: list[str] = []
            self.merge_calls = 0

        def chat_markdown(self, system, user, *, max_tokens=4000):
            if "本组规划小节" in user:
                self.group_users.append(user)
                return f"## 组{len(self.group_users)}\n\n这是第 {len(self.group_users)} 组的内容。\n"
            if "合并成一份完整笔记" in user:
                self.merge_calls += 1
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    segs = [
        Segment(
            id=f"L{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text="长课内容" * 125, source="asr"
        )
        for i in range(200)
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title=f"知识点{i + 1}", from_line=i * 50 + 1, to_line=(i + 1) * 50) for i in range(4)
        ]
    )
    client = GroupClient(plan)
    summary = author_note(
        client,
        "c",
        "e",
        segs,
        plan=plan,
        max_chars=1,
        max_review_rounds=0,
    )
    assert len(client.group_users) >= 2
    assert client.merge_calls == 0
    assert "组1" in summary.markdown and "组20" in summary.markdown


def test_overlapping_section_ranges_do_not_duplicate_source():
    from transnote.summarize.author import _group_plan_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    segs = [
        Segment(
            id=f"ov{i}",
            start_ms=i * 10_000,
            end_ms=i * 10_000 + 9_000,
            text="重叠内容" * 100,
            source="asr",
        )
        for i in range(6)
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="甲", from_line=1, to_line=4),
            PlanSection(title="乙", from_line=3, to_line=6),
        ]
    )
    groups = _group_plan_sections(plan, segs, segs, 20_000)
    ids = [s.id for group in groups for _i, _t, part in group for s in part]
    assert len(ids) == len(set(ids)) == len(segs)


def test_plan_groups_do_not_drop_missing_from_to_sections():
    from transnote.summarize.author import _group_plan_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    segs = [
        Segment(id=f"m{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text="内容" * 200, source="asr")
        for i in range(6)
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="有范围", from_line=1, to_line=2),
            PlanSection(title="缺范围"),
            PlanSection(title="有范围2", from_line=5, to_line=6),
        ]
    )
    groups = _group_plan_sections(plan, segs, segs, 20_000)
    titles = [item[1].title for group in groups for item in group]
    assert titles.count("缺范围") == 1
    covered = {s.id for group in groups for _i, _t, part in group for s in part}
    assert covered == {s.id for s in segs}


def test_plan_groups_split_oversized_single_section():
    from transnote.summarize.author import _group_plan_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    segs = [
        Segment(id=f"o{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text="长内容" * 500, source="asr")
        for i in range(4)
    ]
    plan = NotePlan(sections=[PlanSection(title="超长", from_line=1, to_line=4)])
    groups = _group_plan_sections(plan, segs, segs, 5_000)
    assert len(groups) > 1
    assert all(sum(len(s.text) for _i, _t, part in g for s in part) >= 1 for g in groups)


def test_plan_groups_split_by_knowledge_sections():
    from transnote.summarize.author import _group_plan_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    segs = [
        Segment(id=f"g{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text="内容" * 500, source="asr")
        for i in range(4)
    ]
    plan = NotePlan(
        sections=[PlanSection(title=f"知识点{i + 1}", from_line=i + 1, to_line=i + 1) for i in range(4)]
    )
    groups = _group_plan_sections(plan, segs, segs, 2500)
    assert len(groups) == 2
    assert [g[0][1].title for g in groups] == ["知识点1", "知识点3"]
    assert all(len(group) == 2 for group in groups)


def test_group_writer_resumes_completed_groups(tmp_path):
    from transnote.summarize.author import _write_by_plan_groups
    from transnote.summarize.schema import NotePlan, PlanSection

    class GroupClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                self.calls += 1
                title = "甲" if self.calls == 1 else "乙"
                return f"## {title}\n\n这是第 {self.calls} 节。\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    class NoCallClient(GroupClient):
        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            raise AssertionError("已完成组不应再调模型")

    segs = [
        Segment(id=f"c{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text=f"第{i}段内容", source="asr")
        for i in range(2)
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="甲", from_line=1, to_line=1),
            PlanSection(title="乙", from_line=2, to_line=2),
        ]
    )
    groups = [
        [(0, plan.sections[0], [segs[0]])],
        [(1, plan.sections[1], [segs[1]])],
    ]
    kwargs = dict(
        visual="",
        glossary="",
        grab=None,
        grab_many=None,
        inline_frames=False,
        write_tools=False,
        emoji_rule="",
        group_limit=15000,
        partial_dir=tmp_path,
        partial_salt="v1",
        on_progress=None,
        log=None,
    )
    first = GroupClient()
    out1, failures, _used = _write_by_plan_groups(first, "c", "e", plan, groups, segs, **kwargs)
    assert first.calls == 2 and failures == 0
    out2, failures2, used2 = _write_by_plan_groups(NoCallClient(), "c", "e", plan, groups, segs, **kwargs)
    assert failures2 == 0
    assert out2 == out1
    assert used2 == set()


def test_group_cache_restores_extra_frames(tmp_path):
    from transnote.summarize.author import _write_by_plan_groups
    from transnote.summarize.schema import NotePlan, PlanSection

    class OneClient(FakeClient):
        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                return "## 甲\n\n![画面 01:00](frames/a.jpg)\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    frames = []
    snaps = {"n": 0}

    def snapshot():
        snaps["n"] += 1
        return [] if snaps["n"] == 1 else [{"image": "frames/a.jpg", "text": "图", "origin": "summary"}]

    def restore(items):
        frames.extend(items)

    seg = Segment(id="a", start_ms=0, end_ms=1000, text="甲", source="asr")
    plan = NotePlan(sections=[PlanSection(title="甲", from_line=1, to_line=1)])
    groups = [[(0, plan.sections[0], [seg])]]
    common = dict(
        visual="",
        glossary="",
        grab=None,
        grab_many=None,
        inline_frames=False,
        write_tools=False,
        emoji_rule="",
        group_limit=10000,
        partial_dir=tmp_path,
        partial_salt="v1",
        frame_snapshot=snapshot,
        frame_restore=restore,
        on_progress=None,
        log=None,
    )
    _write_by_plan_groups(OneClient(), "c", "e", plan, groups, [seg], **common)

    class NoCall(FakeClient):
        def chat_markdown(self, *a, **kw) -> str:
            raise AssertionError("应命中组缓存")

    frames.clear()
    out, failures, _used = _write_by_plan_groups(NoCall(), "c", "e", plan, groups, [seg], **common)
    assert failures == 0
    assert "frames/a.jpg" in out
    assert frames and frames[0]["image"] == "frames/a.jpg"


def test_group_writer_retries_sections_skipped_by_a_group():
    from transnote.summarize.author import _write_by_plan_groups
    from transnote.summarize.schema import NotePlan, PlanSection

    class SkipOne(FakeClient):
        def __init__(self):
            super().__init__()
            self.group_prompts: list[str] = []

        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                self.group_prompts.append(user)
                if len(self.group_prompts) == 1:
                    return "## 甲\n\n甲的内容。\n"
                if len(self.group_prompts) == 2:
                    return "## 别的内容\n\n这一组写跑题了。\n"
                return "## 乙\n\n乙的内容。\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    segs = [
        Segment(id=f"r{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text=f"第{i}段内容", source="asr")
        for i in range(2)
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="甲", from_line=1, to_line=1),
            PlanSection(title="乙", from_line=2, to_line=2),
        ]
    )
    groups = [
        [(0, plan.sections[0], [segs[0]])],
        [(1, plan.sections[1], [segs[1]])],
    ]
    client = SkipOne()
    out, failures, used = _write_by_plan_groups(
        client,
        "c",
        "e",
        plan,
        groups,
        segs,
        visual="",
        glossary="",
        grab=None,
        grab_many=None,
        inline_frames=False,
        write_tools=False,
        emoji_rule="",
        group_limit=15000,
        on_progress=None,
        log=None,
    )
    assert failures == 0
    assert used == set()
    assert "## 乙" in out
    assert len(client.group_prompts) == 3


def test_repair_plan_coverage_inserts_missing_section_in_plan_order():
    from transnote.summarize.author import _repair_plan_coverage
    from transnote.summarize.schema import NotePlan, PlanSection

    class RepairClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.prompts: list[str] = []

        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                self.prompts.append(user)
                return "## 乙\n\n橙子柠檬橙子柠檬。\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    segs = [
        Segment(id="a", start_ms=0, end_ms=10_000, text="苹果香蕉苹果香蕉苹果香蕉", source="asr"),
        Segment(id="b", start_ms=10_000, end_ms=20_000, text="橙子柠檬橙子柠檬橙子柠檬", source="asr"),
        Segment(id="c", start_ms=20_000, end_ms=30_000, text="葡萄西瓜葡萄西瓜葡萄西瓜", source="asr"),
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="甲", from_line=1, to_line=1),
            PlanSection(title="乙", from_line=2, to_line=2),
            PlanSection(title="丙", from_line=3, to_line=3),
        ]
    )
    draft = "## 甲\n\n苹果香蕉苹果香蕉。\n\n## 丙\n\n葡萄西瓜葡萄西瓜。\n"
    client = RepairClient()
    out = _repair_plan_coverage(
        client,
        "c",
        "e",
        plan,
        segs,
        segs,
        draft,
        visual="",
        glossary="",
        emoji_rule="",
        log=None,
    )
    assert out.index("## 甲") < out.index("## 乙") < out.index("## 丙")
    assert "橙子柠檬" in out
    assert len(client.prompts) == 1


def test_final_review_does_not_enable_thinking_by_default():
    class CaptureClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.efforts: list[str | None] = []

        def chat_json(
            self, system: str, user: str, *, max_tokens: int = 3000, reasoning_effort: str | None = None
        ) -> dict:
            self.efforts.append(reasoning_effort)
            return {"score": 90, "issues": [], "verdict": "pass", "revised": ""}

    client = CaptureClient()
    review_once(client, DRAFT, _segs(), revise=False)
    assert client.efforts == [None]


def test_headings_and_revision_usability_ignore_code_fences():
    from transnote.summarize.author import _headings
    from transnote.summarize.reviewer import _usable_revision

    md = "## 真标题\n\n```python\n## Step 1\n```\n"
    assert _headings(md) == ["真标题"]
    assert _usable_revision(md, md) is True
    assert _usable_revision(md, "```python\n## Step 1\n```\n" + "长" * 200) is False


def test_h2_block_split_and_merge_ignore_code_fences():
    from transnote.summarize.author import _split_h2_blocks, merge_by_headings

    md = "## 甲\n\n```python\n## Step 1\nprint(1)\n```\n\n## 乙\n\n正文。\n"
    _prelude, blocks = _split_h2_blocks(md)
    assert [key for key, _body in blocks] == ["甲", "乙"]
    assert "## Step 1" in blocks[0][1]

    out = merge_by_headings([md])
    assert "## Step 1" in out
    assert out.count("## 甲") == 1 and out.count("## 乙") == 1


def test_thin_repair_rejects_shorter_replacement_and_keeps_images():
    from transnote.summarize.author import _repair_thin_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    class ShortClient(FakeClient):
        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                return "## 长节\n\n短稿。\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    seg = Segment(
        id="s1",
        start_ms=0,
        end_ms=60_000,
        text="老师展开的原文内容。" * 200,
        source="asr",
    )
    plan = NotePlan(sections=[PlanSection(title="长节", from_line=1, to_line=1)])
    draft = "## 长节\n\n旧稿保留。\n\n![画面 01:00](frames/a.jpg)\n"
    out = _repair_thin_sections(
        ShortClient(),
        "c",
        "e",
        plan,
        [seg],
        [seg],
        draft,
        visual="",
        glossary="",
        emoji_rule="",
        log=None,
    )
    assert "旧稿保留" in out
    assert "![画面 01:00](frames/a.jpg)" in out


def test_replace_h2_section_keeps_drifted_target_and_filters_neighbours():
    from transnote.summarize.author import _replace_h2_section

    draft = "## 内存模型详解\n\n旧正文。\n\n## 垃圾回收\n\n已有邻节正文。\n"
    extra = "## 内存模型详解\n\n扩写后的内存模型正文。\n\n## 垃圾回收\n\n不该重复插入。\n"
    out = _replace_h2_section(draft, extra, "内存模型")
    assert "扩写后的内存模型正文" in out
    assert "旧正文" not in out
    assert "已有邻节正文" in out
    assert "不该重复插入" not in out
    assert out.count("## 垃圾回收") == 1


def test_replace_h2_section_never_writes_empty_on_missing_target():
    from transnote.summarize.author import _replace_h2_section

    draft = "## 甲\n\n甲正文。\n"
    out = _replace_h2_section(draft, "## 乙\n\n乙正文。\n", "不存在的节")
    assert out == draft


def test_retry_groups_success_clears_all_failed_sections(tmp_path):
    from transnote.summarize.author import _write_by_plan_groups
    from transnote.summarize.schema import NotePlan, PlanSection

    class FlakyClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.group_calls = 0

        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                self.group_calls += 1
                if self.group_calls == 1:
                    return "## 甲\n\n甲正常内容。\n"
                if self.group_calls <= 3:
                    raise RuntimeError("upstream timeout")
                return "## 乙\n\n乙补写内容。\n\n## 丙\n\n丙补写内容。\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    segs = [
        Segment(id=f"f{i}", start_ms=i * 10_000, end_ms=i * 10_000 + 9_000, text=f"第{i}段内容", source="asr")
        for i in range(3)
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="甲", from_line=1, to_line=1),
            PlanSection(title="乙", from_line=2, to_line=2),
            PlanSection(title="丙", from_line=3, to_line=3),
        ]
    )
    groups = [
        [(0, plan.sections[0], [segs[0]])],
        [(1, plan.sections[1], [segs[1]])],
        [(2, plan.sections[2], [segs[2]])],
    ]
    client = FlakyClient()
    out, failures, _used = _write_by_plan_groups(
        client,
        "c",
        "e",
        plan,
        groups,
        segs,
        visual="",
        glossary="",
        grab=None,
        grab_many=None,
        inline_frames=False,
        write_tools=False,
        emoji_rule="",
        group_limit=15000,
        partial_dir=tmp_path,
        partial_salt="v1",
        on_progress=None,
        log=None,
    )
    # 两个失败组在补写阶段合并成一组；成功后 part_failures 必须归零。
    assert client.group_calls == 4
    assert failures == 0
    assert "甲正常内容" in out
    assert "乙补写内容" in out and "丙补写内容" in out


def test_visual_slice_handles_long_video_timestamps():
    from transnote.summarize.author import _visual_slice
    from transnote.util.timefmt import ts_prefix_ms

    assert ts_prefix_ms("[01:02] x") == 62_000
    assert ts_prefix_ms("[100:00] x") == 6_000_000
    assert ts_prefix_ms("[181:54] x") == 10_914_000
    assert ts_prefix_ms("[3:01:54] x") == 10_914_000
    assert ts_prefix_ms("没有时间戳") is None

    visual = "[59:59] 快到一小时\n[1:00:05] 一小时后\n[100:00] 一百分钟\n[3:01:54] 三小时末\n"
    target = ts_prefix_ms("[3:01:54] x")
    assert target is not None
    out = _visual_slice(visual, target, target + 60_000)
    assert "三小时末" in out
    assert "一百分钟" not in out
    assert "一小时后" not in out


def test_group_plan_sections_resplits_after_gap_fill():
    from transnote.summarize.long_writer import _group_plan_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    covered = Segment(id="s0", start_ms=0, end_ms=1_000, text="a" * 50, source="asr")
    gap = [
        Segment(
            id=f"g{i}",
            start_ms=10_000 + i * 1_000,
            end_ms=10_500 + i * 1_000,
            text="b" * 50,
            source="asr",
        )
        for i in range(5)
    ]
    segs = [covered, *gap]
    plan = NotePlan(sections=[PlanSection(title="甲", from_line=1, to_line=1)])
    groups = _group_plan_sections(plan, segs, segs, 100)
    assert groups
    for group in groups:
        for _idx, _sec, seg_list in group:
            assert sum(len(s.text) for s in seg_list) <= 100


def test_non_monotonic_outline_interpolation_never_reverses():
    from transnote.summarize.author import _section_time_ranges
    from transnote.summarize.schema import NotePlan, PlanSection

    segs = [
        Segment(id="a", start_ms=0, end_ms=500, text="后讲", source="asr"),
        Segment(id="b", start_ms=1_000, end_ms=2_000, text="先讲", source="asr"),
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="先", from_line=2, to_line=2),
            PlanSection(title="中间"),
            PlanSection(title="后", from_line=1, to_line=1),
        ]
    )
    ranges = _section_time_ranges(plan, segs)
    assert len(ranges) == 3
    assert all(lo < hi for lo, hi in ranges)


def test_missing_tail_section_range_reaches_video_end():
    from transnote.summarize.author import _section_time_ranges
    from transnote.summarize.schema import NotePlan, PlanSection

    segs = [
        Segment(id="a", start_ms=0, end_ms=10_000, text="前", source="asr"),
        Segment(id="b", start_ms=10_000, end_ms=90_000, text="后", source="asr"),
    ]
    plan = NotePlan(
        sections=[
            PlanSection(title="前", from_line=1, to_line=1),
            PlanSection(title="尾节"),
        ]
    )
    ranges = _section_time_ranges(plan, segs)
    assert ranges[-1][1] == 90_000


def test_thin_source_section_is_expanded_and_replaced():
    from transnote.summarize.author import _repair_thin_sections
    from transnote.summarize.schema import NotePlan, PlanSection

    class ExpandClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.prompts: list[str] = []

        def chat_markdown(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
            if "本组规划小节" in user:
                self.prompts.append(user)
                return "## 长节\n\n" + "补足后的老师延伸内容。" * 120 + "\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    seg = Segment(
        id="s1",
        start_ms=0,
        end_ms=60_000,
        text="老师展开的原文内容。" * 200,
        source="asr",
    )
    plan = NotePlan(sections=[PlanSection(title="长节", from_line=1, to_line=1)])
    draft = "## 长节\n\n旧的一小段。\n"
    client = ExpandClient()
    out = _repair_thin_sections(
        client,
        "c",
        "e",
        plan,
        [seg],
        [seg],
        draft,
        visual="",
        glossary="",
        emoji_rule="",
        log=None,
    )
    assert "旧的一小段" not in out
    assert "补足后的老师延伸内容" in out
    assert len(client.prompts) == 1
    assert "已有草稿" in client.prompts[0]


def test_title_coverage_accepts_explanatory_suffix():
    from transnote.summarize.author import _title_is_covered

    assert _title_is_covered("内存模型", ["内存模型详解"])
    assert _title_is_covered("矩阵", ["矩阵运算"])
    assert not _title_is_covered("函数", ["函数极限"])


def test_group_continuation_keeps_its_own_section_writable():
    from transnote.summarize.author import write_section_group
    from transnote.summarize.schema import NotePlan, PlanSection

    client = FakeClient()
    seg = Segment(id="s1", start_ms=0, end_ms=1000, text="长节内容", source="asr")
    plan = NotePlan(sections=[PlanSection(title="长节", from_line=1, to_line=1)])
    write_section_group(
        client,
        "c",
        "e",
        plan,
        [(0, plan.sections[0], [seg])],
        1,
        2,
        already=["长节"],
        visual="",
        glossary="",
        emoji_rule="",
    )
    prompt = client.md_users[-1]
    assert "本组是同一知识点的续写块" in prompt
    assert "- 长节" not in prompt


def test_merge_by_headings_keeps_unnumbered_title():
    from transnote.summarize.author import merge_by_headings

    out = merge_by_headings(["## 代码\n\nx\n"])
    assert out.startswith("## 代码\n")
    assert "## ##" not in out


def test_merge_by_headings_unions_same_section():
    from transnote.summarize.author import merge_by_headings

    a = "## 1. 元组\n\n定义 A\n\n定义 B\n"
    b = "## 1. 元组\n\n定义 B\n\n定义 C\n\n## 2. 列表\n\n定义 L\n"
    out = merge_by_headings([a, b])

    assert out.count("## 元组") == 1  # 同名小节不再重复（编号由渲染统一加）
    assert "定义 A" in out and "定义 C" in out
    assert out.count("定义 B") == 1  # 重复正文去重
    assert "## 列表" in out


def test_profile_hint_is_passed_to_plan_prompt():
    client = FakeClient(draft=DRAFT)
    author_note(client, "线性代数", "矩阵", _segs(), max_review_rounds=0, course_profile="数学")
    assert "课程级类型预设" in client.plan_user
    assert "数学" in client.plan_user


def test_strict_issue_revision_is_reviewed_in_last_round():
    """事实/归属问题仍会阻塞；但最后一轮只复核上一版，不再多写一版。"""
    revised = DRAFT + "\n\n## 2. 修正后\n\n这是第一轮修正，已对照原文。\n"
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 84,
                "issues": [{"type": "编造", "detail": "第二个需求写错"}],
                "verdict": "revise",
                "revised": revised,
            },
            {"score": 90, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    summary = author_note(client, "Python 课", "49. 元组案例", _segs(), max_review_rounds=2)
    assert "已对照原文" in summary.markdown
    assert summary.usage["review_rounds"] == 2
    assert summary.usage["quality_score"] == 90
    assert not [
        x for x in summary.usage["review"]["final_issues"] if x.get("type") in {"事实错误", "编造", "归属"}
    ]


def test_accuracy_wording_issue_does_not_trigger_rewrite():
    """「把推测写成定论」是口径问题，不应为它反复重写整篇。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 87,
                "issues": [{"type": "准确性", "detail": "把作者推测写成了定论"}],
                "verdict": "revise",
                "revised": REVISED,
            },
            {"score": 95, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=2)
    assert summary.usage["review_rounds"] == 1
    assert summary.markdown == DRAFT.strip()
    assert [x["type"] for x in summary.usage["review"]["final_issues"]] == ["准确性"]


def test_last_review_round_is_verify_only():
    """最后一轮只复核：即使模型返回了正文，也不能覆盖已经审过的稿。"""
    revised = DRAFT + "\n\n## 2. 修正后\n\n第一轮修正。\n"
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 84,
                "issues": [{"type": "事实错误", "detail": "API 写错"}],
                "verdict": "revise",
                "revised": revised,
            },
            {
                "score": 96,
                "issues": [],
                "verdict": "pass",
                "revised": "## 2. 复核时偷写的正文\n\nFINAL-EXTRA",
            },
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=2)
    assert summary.usage["review_rounds"] == 2
    assert summary.usage["quality_score"] == 96
    assert "第一轮修正" in summary.markdown
    assert "FINAL-EXTRA" not in summary.markdown
    assert "本轮是最后一轮复核" in client.review_users[-1]


def test_factcheck_replaces_legacy_review_loop():
    """开启 factcheck 后不再走自评分审校循环，事实核查独立决定阻塞。"""
    draft = DRAFT + "\n\n运行结果写成了 50W。\n"

    class FactClient(FakeClient):
        def chat_json(self, system, user, *, max_tokens=3000, reasoning_effort=None):
            if "事实声明抽取器" in system:
                return {
                    "claims": [
                        {
                            "quote": "运行结果写成了 50W。",
                            "kind": "number",
                            "scope": "video",
                            "relation": "video_specific",
                        }
                    ]
                }
            if "事实核查员" in system:
                return {
                    "checks": [
                        {
                            "claim_id": "c1",
                            "status": "unsupported_video_specific",
                            "confidence": "high",
                            "detail": "原文和画面没有 50W 这个结果",
                        }
                    ]
                }
            return super().chat_json(system, user, max_tokens=max_tokens, reasoning_effort=reasoning_effort)

    client = FactClient(draft=draft)
    segs = [
        Segment(
            id="t1",
            start_ms=0,
            end_ms=1000,
            text="画面显示输出 44.67W。",
            source="asr",
        )
    ]
    summary = author_note(
        client,
        "c",
        "e",
        segs,
        max_review_rounds=2,
        factcheck=True,
    )
    assert summary.usage["review_rounds"] == 0
    assert client.review_users == []
    assert summary.usage["factcheck"]["blocking_count"] == 1
    # 事实核查后允许 sanitize 调整空行；内容不能被旧审校重写。
    assert "\n".join(line for line in summary.markdown.splitlines() if line.strip()) == "\n".join(
        line for line in draft.splitlines() if line.strip()
    )


def test_last_unreviewed_revision_is_not_returned():
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 70,
                "issues": [{"type": "压缩", "detail": "太短"}],
                "verdict": "revise",
                "revised": REVISED,
            }
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=1)
    assert "老师的补充" not in summary.markdown
    assert summary.usage["quality_score"] == 70


def test_60k_transcript_takes_parts_without_crashing():
    segs = _segs(n=150, pad=400)
    client = FakeClient(draft=DRAFT)
    summary = author_note(client, "c", "e", segs, max_review_rounds=0, max_chars=8000)
    assert client.md_calls >= 8
    assert summary.mode == "llm"
    assert "## 1." in summary.markdown


def _review_client(payload: dict) -> FakeClient:
    return FakeClient(draft=DRAFT, reviews=[payload])


def test_review_normalizes_score_text_and_missing_issue_types():
    """模型给 “85分”、问题条目缺 type 时，review 出口必须给出可用结构。"""
    res = review_once(
        _review_client(
            {
                "score": "85分",
                "issues": [
                    {"detail": "缺少单元素陷阱"},
                    "整段重复",
                    {"type": "编造", "detail": "API 写错"},
                    None,
                ],
                "verdict": "revise",
                "revised": REVISED,
            }
        ),
        DRAFT,
        _segs(),
    )
    assert res["score"] == 85
    assert all(set(x) == {"type", "detail"} for x in res["issues"])
    assert [x["type"] for x in res["issues"]] == ["问题", "问题", "编造"]
    assert res["issues"][0]["detail"] == "缺少单元素陷阱"


def test_review_score_is_clamped_and_never_raises():
    for raw, expected in (
        ("150分", 100),
        (-5, 0),
        ("not a number", 0),
        (None, 0),
        (85.9, 85),
        (float("nan"), 0),
    ):
        res = review_once(_review_client({"score": raw}), DRAFT, _segs())
        assert res["score"] == expected


def test_part_failure_keeps_successful_parts():
    """单段网络失败只损失该段，不能把整集降级成抽取式。"""

    class PartTwoFails(FakeClient):
        def __init__(self):
            super().__init__(draft=DRAFT)
            self.part_calls = 0

        def chat_markdown(self, system, user, *, max_tokens=4000):
            if "这是同一讲课程的第" in user:
                self.part_calls += 1
                if self.part_calls == 2:
                    raise RuntimeError("part 2 network down")
                return f"## 第{self.part_calls}节\n\n这是第 {self.part_calls} 段的内容，足够长。\n"
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    client = PartTwoFails()
    summary = author_note(client, "c", "e", _segs(n=60, pad=400), max_review_rounds=0, max_chars=3000)
    assert summary.mode == "llm"
    assert summary.usage["part_failures"] == 1
    assert "第1节" in summary.markdown or "第3节" in summary.markdown
    assert "第2段的内容" not in summary.markdown


def test_merge_failure_falls_back_to_deterministic_merge():
    """合并调用网络失败时，用已成功 parts 做标题合并，而不是整集丢弃。"""

    class MergeFails(FakeClient):
        def __init__(self):
            super().__init__(draft=DRAFT)
            self.part_calls = 0

        def chat_markdown(self, system, user, *, max_tokens=4000):
            if "这是同一讲课程的第" in user:
                self.part_calls += 1
                return f"## 第{self.part_calls}节\n\n这是第 {self.part_calls} 段的内容。\n"
            if "合并成一份完整笔记" in user:
                raise RuntimeError("merge network down")
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    client = MergeFails()
    summary = author_note(client, "c", "e", _segs(n=60, pad=400), max_review_rounds=0, max_chars=3000)
    assert summary.mode == "llm"
    assert summary.usage["merge_fallback"] is True
    assert "第1节" in summary.markdown
    assert summary.markdown.count("## ") >= 2


def test_all_parts_failing_raises_for_extractive_fallback():
    """一段都没写成时明确失败，让 summarize 走既有抽取式降级。"""
    import pytest

    class AllPartsFail(FakeClient):
        def chat_markdown(self, system, user, *, max_tokens=4000):
            if "这是同一讲课程的第" in user:
                raise RuntimeError("all parts down")
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    with pytest.raises(RuntimeError, match="所有分段撰写均失败"):
        author_note(
            AllPartsFail(draft=DRAFT),
            "c",
            "e",
            _segs(n=60, pad=400),
            max_review_rounds=0,
            max_chars=3000,
        )


def test_merge_by_headings_does_not_strip_decimal_from_title():
    from transnote.summarize.author import merge_by_headings

    out = merge_by_headings(["## 3.14 与圆周率\n\n圆周长公式。\n"])
    assert "## 3.14 与圆周率" in out
    assert "## 14" not in out


def test_oversized_section_is_split_to_budget():
    """单个章节超过分段上限时必须继续按字数切，不能产出超长 unit。"""
    from transnote.summarize.author import _units_by_sections

    segs = [
        Segment(
            id=f"seg_{i:06d}", start_ms=i * 1000, end_ms=(i + 1) * 1000, text="长内容" * 200, source="asr"
        )
        for i in range(8)
    ]
    sec = Section(
        id="sec_01",
        idx=1,
        title="超长章节",
        start_ms=0,
        end_ms=8000,
        seg_ids=[s.id for s in segs],
    )
    units = _units_by_sections(segs, [sec], limit=2000)

    assert len(units) > 1
    assert all(sum(len(s.text) for s in unit) <= 2000 for unit in units)
    assert sum(len(unit) for unit in units) == len(segs)


def test_author_note_splits_oversized_section_before_writing():
    """端到端：超长章节会产生多个 part，而不是一个超长 write_part。"""
    segs = [
        Segment(
            id=f"seg_{i:06d}", start_ms=i * 1000, end_ms=(i + 1) * 1000, text="长内容" * 200, source="asr"
        )
        for i in range(8)
    ]
    sec = Section(
        id="sec_01",
        idx=1,
        title="超长章节",
        start_ms=0,
        end_ms=8000,
        seg_ids=[s.id for s in segs],
    )
    client = FakeClient(draft=DRAFT)
    summary = author_note(
        client,
        "c",
        "e",
        segs,
        sections=[sec],
        max_review_rounds=0,
        max_chars=4000,
    )

    assert summary.mode == "llm"
    assert client.md_calls >= 4  # 3 个 part + 1 次合并；旧逻辑只有 2 次


def test_author_note_review_gets_plan_and_visual_context():
    """审校要看到规划（核对覆盖度）和画面（校准专名），否则两边信息不对称。"""
    client = FakeClient(draft=DRAFT)
    author_note(
        client,
        "c",
        "e",
        _segs(),
        max_review_rounds=1,
        visual="[00:06] 画面显示 Copilot、GPT-4 Turbo",
    )

    prompt = client.review_users[0]
    assert "笔记规划" in prompt
    assert "元组的定义［定义］" in prompt
    assert "Copilot" in prompt
    assert "转写与画面冲突时以画面为准" in prompt
    assert "写作者依据画面做出的纠正，不要判为编造" in prompt


def test_prompts_allow_author_supplements_but_forbid_false_attribution():
    from transnote.summarize.author import REVIEW_PROMPT, WRITE_PROMPT

    assert "学习建议" in WRITE_PROMPT
    assert "不要写成“老师说" in WRITE_PROMPT
    assert "老师原例优先" in WRITE_PROMPT
    assert "错误归属" in REVIEW_PROMPT
    assert "不要报「编造」" in REVIEW_PROMPT
    assert "紧凑的结论清单" in REVIEW_PROMPT


def test_review_prompt_orders_transcript_before_draft():
    """稳定内容（原始转写）在前、每轮变化的初稿在后，便于前缀缓存。"""
    draft = DRAFT + "\n\nDRAFT-ONLY-MARKER\n"
    client = FakeClient(draft=draft)
    review_once(client, draft, _segs(), plan_lines="1. 元组的定义［定义］")

    prompt = client.review_users[0]
    assert prompt.index("原始转写") < prompt.index("初稿")
    assert prompt.index("[1]") < prompt.index("DRAFT-ONLY-MARKER")
    assert prompt.index("判定规则") < prompt.index("初稿")


def test_high_score_with_substantive_issue_keeps_reviewing():
    """88 分但审校自己指出遗漏：不能因为分数过线就停止。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 88,
                "issues": [{"type": "遗漏", "detail": "count/index 与列表同类方法"}],
                "verdict": "pass",
                "revised": REVISED,
            },
            {"score": 92, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=2)
    assert summary.usage["review_rounds"] == 2
    assert "老师的补充" in summary.markdown


def test_high_score_with_only_style_issue_stops():
    """纯风格类「重复」交给重复度指标，不单独触发第二轮。"""
    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {
                "score": 88,
                "issues": [{"type": "重复", "detail": "小结可以更短"}],
                "verdict": "pass",
                "revised": REVISED,
            },
        ],
    )
    summary = author_note(client, "c", "e", _segs(), max_review_rounds=2)
    assert summary.usage["review_rounds"] == 1
    assert summary.markdown == DRAFT.strip()


def test_high_score_with_hard_mechanical_warning_keeps_reviewing(monkeypatch):
    """分数够了但机械硬告警还在时不能收敛：代码能证明的问题优先于模型自评。"""
    from transnote.summarize import reviewer as reviewer_mod
    from transnote.summarize.quality import QualityReport

    reports = [
        QualityReport(hard_warnings=["疑似复述"], warnings=["疑似复述"]),
        QualityReport(),
    ]
    calls = {"n": 0}

    def fake_analyze(*_args, **_kwargs):
        report = reports[min(calls["n"], len(reports) - 1)]
        calls["n"] += 1
        return report

    monkeypatch.setattr(reviewer_mod, "analyze", fake_analyze)

    client = FakeClient(
        draft=DRAFT,
        reviews=[
            {"score": 90, "issues": [], "verdict": "pass", "revised": REVISED},
            {"score": 92, "issues": [], "verdict": "pass", "revised": ""},
        ],
    )
    final, score, rounds = refine(client, DRAFT, _segs(), max_rounds=2, threshold=80)

    assert len(client.review_users) == 2
    assert rounds == 2
    assert score == 92
    assert "老师的补充" in final


def test_plan_sampling_uses_wider_budget_than_writing():
    """长课的规划取样不能被写作阈值卡住：中段知识点要能进规划。"""
    segs = _segs(n=60, pad=400)
    marker = "独特标记：拉格朗日乘子法与对偶问题。" * 20
    segs[20] = Segment(
        id=segs[20].id,
        start_ms=segs[20].start_ms,
        end_ms=segs[20].end_ms,
        text=marker,
        source="asr",
    )
    client = FakeClient(draft=DRAFT)
    author_note(client, "c", "e", segs, max_review_rounds=0, max_chars=3000)

    assert "拉格朗日乘子法" in client.plan_user


def test_glossary_and_course_map_reach_plan_and_write_prompts():
    client = FakeClient(draft=DRAFT)
    author_note(
        client,
        "c",
        "e",
        _segs(),
        max_review_rounds=0,
        glossary="NumPy、ndarray",
        course_map="上一讲：数组的创建与索引",
    )

    assert "NumPy、ndarray" in client.plan_user
    assert "上一讲：数组的创建与索引" in client.plan_user
    assert "不要另造译名" in client.plan_user

    writes = [u for u in client.md_users if "结构：" in u]
    assert writes
    assert "NumPy、ndarray" in writes[0]
    assert "上一讲：数组的创建与索引" not in writes[0]


def test_glossary_reaches_part_prompts():
    client = FakeClient(draft=DRAFT)
    author_note(
        client,
        "c",
        "e",
        _segs(n=60, pad=400),
        max_review_rounds=0,
        max_chars=3000,
        glossary="NumPy、ndarray",
    )

    part_prompts = [u for u in client.md_users if "这是同一讲课程的第" in u]
    assert part_prompts
    assert all("NumPy、ndarray" in u for u in part_prompts)


def test_merge_max_tokens_grows_with_joined_length():
    from transnote.summarize.author import merge_parts
    from transnote.summarize.schema import NotePlan, PlanSection

    plan = NotePlan(content_type="programming", sections=[PlanSection(title="x")])

    small_client = FakeClient(draft=DRAFT)
    merge_parts(small_client, "c", "e", plan, ["## 小\n\n短。"])
    big_parts = [f"## 第{i}节\n\n" + "内容。" * 1500 for i in range(6)]
    big_client = FakeClient(draft=DRAFT)
    merge_parts(big_client, "c", "e", plan, big_parts)

    assert small_client.md_tokens == [16000]
    assert big_client.md_tokens[-1] == 32000
    assert big_client.md_tokens[-1] > small_client.md_tokens[-1]


def test_three_quarter_merge_is_rejected():
    """0.75 倍长度仍可能丢内容：合并稿必须接近确定性拼接稿的 80%。"""
    from transnote.summarize.author import merge_by_headings

    class ThreeQuarterMerge(FakeClient):
        def __init__(self):
            super().__init__(draft=DRAFT)
            self.parts: list[str] = []

        def chat_markdown(self, system, user, *, max_tokens=4000):
            if "这是同一讲课程的第" in user:
                self.usage.calls += 1
                self.md_calls += 1
                self.md_users.append(user)
                self.md_tokens.append(max_tokens)
                idx = len(self.parts) + 1
                part = f"## 第{idx}节\n\n这是第 {idx} 段的内容。" + "补充内容。" * 120
                self.parts.append(part)
                return part
            if "合并成一份完整笔记" in user:
                self.usage.calls += 1
                self.md_calls += 1
                self.md_users.append(user)
                self.md_tokens.append(max_tokens)
                joined = merge_by_headings(self.parts)
                target = int(len(joined) * 0.75)
                head = "## 合并稿\n\nTOO-SHORT-MERGE\n\n"
                return head + "字" * max(0, target - len(head))
            return super().chat_markdown(system, user, max_tokens=max_tokens)

    client = ThreeQuarterMerge()
    summary = author_note(
        client,
        "c",
        "e",
        _segs(n=60, pad=400),
        max_review_rounds=0,
        max_chars=3000,
    )

    assert summary.usage["merge_fallback"] is True
    assert "TOO-SHORT-MERGE" not in summary.markdown
    assert "第1节" in summary.markdown
