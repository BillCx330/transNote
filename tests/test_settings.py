"""网页设置：Cookie 输入归一化与密钥文件格式。

Cookie 有三种常见来源（请求头 / cookies.txt / 插件 JSON），
统一成一个 dict 再写成 BiliClient 认的 Netscape 格式——
这里锁住解析，避免"粘贴了却读不到 SESSDATA"。
"""

from __future__ import annotations

from transnote.web.app import parse_cookie_input, to_netscape


def test_parse_cookie_header() -> None:
    c = parse_cookie_input("SESSDATA=abc123def; bili_jct=xyz; buvid3=uuu")
    assert c["SESSDATA"] == "abc123def"
    assert c["bili_jct"] == "xyz"
    assert c["buvid3"] == "uuu"


def test_parse_cookie_header_with_newlines_and_spaces() -> None:
    c = parse_cookie_input("SESSDATA=a1b2c3d4\n  bili_jct = j1j2j3 ; DedeUserID=42")
    assert c["SESSDATA"] == "a1b2c3d4"
    assert c["bili_jct"] == "j1j2j3"
    assert c["DedeUserID"] == "42"


def test_parse_netscape_cookie_file() -> None:
    text = (
        "# Netscape HTTP Cookie File\n"
        ".bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\tabc\n"
        ".bilibili.com\tTRUE\t/\tTRUE\t1893456000\tbili_jct\tjjj\n"
    )
    c = parse_cookie_input(text)
    assert c == {"SESSDATA": "abc", "bili_jct": "jjj"}


def test_parse_json_export_filters_domains() -> None:
    text = (
        '[{"name":"SESSDATA","value":"abc","domain":".bilibili.com"},'
        '{"name":"other","value":"x","domain":".example.com"}]'
    )
    c = parse_cookie_input(text)
    assert c == {"SESSDATA": "abc"}


def test_to_netscape_roundtrip() -> None:
    text = to_netscape({"SESSDATA": "abc", "bili_jct": "jjj"})
    assert text.startswith("# Netscape HTTP Cookie File")
    rows = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert len(rows) == 2
    cols = rows[0].split("\t")
    assert len(cols) == 7
    assert cols[0] == ".bilibili.com"
    assert cols[5] == "SESSDATA" and cols[6] == "abc"
    # 再解析回来应完全一致
    assert parse_cookie_input(text) == {"SESSDATA": "abc", "bili_jct": "jjj"}


def test_browser_cookie_mode_is_rejected_with_clear_message() -> None:
    """未实现的 browser 模式必须报错，不能静默变成"没有 Cookie"。"""
    import pytest
    from pydantic import ValidationError

    from transnote.config import Config

    with pytest.raises(ValidationError) as exc:
        Config(source={"cookie": {"mode": "browser"}})
    assert "尚未实现" in str(exc.value)


def test_parse_cookie_header_with_prefix() -> None:
    c = parse_cookie_input("Cookie: SESSDATA=abc12345; bili_jct=jj")
    assert c["SESSDATA"] == "abc12345"
    assert c["bili_jct"] == "jj"


def test_course_id_is_rejected_when_it_could_escape_the_data_dir(tmp_path, monkeypatch) -> None:
    """course_id 会被拼进产物路径，必须挡住 ../ 这类输入。"""
    from fastapi.testclient import TestClient

    import transnote.web.app as web_app
    from transnote.config import Config

    cfg = Config(app={"data_dir": tmp_path})
    monkeypatch.setattr(web_app, "_cfg", lambda: cfg)
    with TestClient(web_app.app) as client:
        for path, params in [
            ("/api/note", {"course_id": "../../secrets", "idx": 1}),
            ("/api/frame", {"course_id": "..", "idx": 1, "name": "frame_01.jpg"}),
            ("/api/episodes", {"course_id": "a/../../b"}),
        ]:
            r = client.get(path, params=params)
            assert r.status_code == 400, (path, r.status_code)


def test_cfg_is_cached_until_config_file_changes(tmp_path, monkeypatch):
    """轮询接口每 1.5s 读一次 YAML 是纯浪费；文件变了必须生效。"""
    import transnote.config as config_mod
    import transnote.web.app as web_app

    p = tmp_path / "config.yaml"
    p.write_text("app: {port: 1111}\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "config_path", lambda _p=None: p)

    first = web_app._cfg()
    assert web_app._cfg() is first          # 命中缓存

    p.write_text("app: {port: 22222}\n", encoding="utf-8")
    second = web_app._cfg()
    assert second is not first
    assert second.app.port == 22222


def test_event_updates_ui_state():
    """事件是界面状态的主通道：收到事件就该更新，不用等日志正则。"""
    import transnote.web.app as web_app

    web_app._event("course", {"title": "线性代数", "total": 5, "course_id": "BVx"})
    web_app._event("episode_start", {"index": 2, "total": 5, "idx": 7, "title": "行列式"})
    web_app._event("stage_done", {"stage": "transcribe"})

    state = web_app.running()
    assert state["course_title"] == "线性代数"
    assert state["episode"]["index"] == 2 and state["episode"]["idx"] == 7
    assert state["stages"]["transcribe"] == "done"


def test_frontend_progress_ids_exist():
    """前端用 $('#id') 取节点，拼错一个 id 就是运行期 null 崩溃。"""
    import re
    from pathlib import Path

    html = Path("src/transnote/web/static/index.html").read_text(encoding="utf-8")
    declared = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
    used = set(re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", html))
    missing = sorted(used - declared)
    assert missing == [], missing


def test_frontend_protects_math_from_markdown_escaping():
    """marked 会把公式里的 \\ 当转义；矩阵换行符必须原样交给 KaTeX。"""
    from pathlib import Path

    base = Path("src/transnote/web/static")
    reader = (base / "js" / "pages" / "reader.js").read_text(encoding="utf-8")
    css = (base / "css" / "pages.css").read_text(encoding="utf-8")
    assert "function protectMath" in reader
    assert ".katex-display" in css


def test_new_task_frontend_covers_the_grab_contract():
    """新建任务必须把 GrabReq 的每个选项都发给后端，避免高级选项只做了一半。"""
    from pathlib import Path

    from transnote.web.app import GrabReq

    base = Path("src/transnote/web/static/js/pages")
    js = (base / "new-task.js").read_text(encoding="utf-8")
    missing = [name for name in GrabReq.model_fields if f"{name}:" not in js]
    assert missing == [], missing
    assert "/api/subtitle" in js
    assert "parseEpisodes" in js
    # 输入框允许键入任意数字；提交前必须钳制，不能把 5 路并发发给后端。
    assert "clampedInt(state.visionConcurrency, 1, 4)" in js
    assert "clampedInt(state.framesMax, 1, 60)" in js
    assert "clampedInt(state.framesSteps, 1, 24)" in js

    settings = (base / "settings.js").read_text(encoding="utf-8")
    assert "/api/tiers/custom" in settings
    assert "/api/settings/processing" in settings
    assert "doctor-run" in settings
    assert "proc-glossary" in settings
    assert "tier-save" in settings


def test_frontend_progress_payload_fields_match_backend():
    """/api/running 的 progress 字段是前端直接读的契约，缺一个就显示 undefined。"""
    import transnote.web.app as web_app

    payload = web_app.running()
    assert {"progress", "stages", "stage_times", "stage_labels", "last_error"} <= set(payload)
    for key in (
        "stage", "stage_index", "stage_total", "stage_percent", "stage_elapsed_s",
        "stage_expected_s", "episode_percent", "course_percent", "elapsed_s",
        "episodes_done", "episodes_total", "remaining_episodes", "eta_s",
    ):
        assert key in payload["progress"], key


def test_vision_concurrency_override_is_clamped(tmp_path):
    """网页高级选项里的视觉并发要落到 frames 配置，并限制在 1–4。"""
    from transnote.config import Config
    from transnote.web.app import GrabReq, _cfg_with_overrides

    cfg = Config(base_dir=tmp_path)
    assert _cfg_with_overrides(
        cfg, GrabReq(url="x", vision_concurrency=3)
    ).frames.vision_concurrency == 3
    assert _cfg_with_overrides(
        cfg, GrabReq(url="x", vision_concurrency=99)
    ).frames.vision_concurrency == 4
    assert _cfg_with_overrides(
        cfg, GrabReq(url="x", vision_concurrency=0)
    ).frames.vision_concurrency == 1
    assert _cfg_with_overrides(
        cfg, GrabReq(url="x", frames_max=99)
    ).frames.max_per_episode == 60
    assert _cfg_with_overrides(
        cfg, GrabReq(url="x", frames_steps=99)
    ).frames.agent_max_steps == 24


def test_llm_preset_then_explicit_override_wins(tmp_path):
    """换供应商 preset 后，用户手填的模型仍然必须赢。"""
    from transnote.config import Config
    from transnote.web.app import GrabReq, _cfg_with_overrides

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
llm:
  active_preset: opencode
  presets:
    opencode:
      base_url: https://opencode.example/v1
      model: deepseek-v4.1-flash
      vision_model: deepseek-v4.1-flash
      api_key_file: ./secrets/opencode.txt
      timeout_s: 300
    deepseek:
      base_url: https://api.deepseek.com/v1
      model: deepseek-flash
      vision_model: deepseek-flash
      api_key_file: ./secrets/deepseek.txt
      timeout_s: 120
""",
        encoding="utf-8",
    )
    cfg = Config.load(cfg_path)
    switched = _cfg_with_overrides(
        cfg, GrabReq(url="x", llm_preset="deepseek", model="deepseek-chat")
    )
    assert switched.llm.active_preset == "deepseek"
    assert switched.llm.base_url == "https://api.deepseek.com/v1"
    assert switched.llm.model == "deepseek-chat"
    assert switched.llm.api_key_file == (tmp_path / "secrets" / "deepseek.txt").resolve()
