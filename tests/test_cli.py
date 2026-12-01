"""CLI 参数校验：坏参数在联网/下载前就退出，不浪费一次任务。"""

from __future__ import annotations

from typer.testing import CliRunner

from transnote.cli import app


def _config(tmp_path) -> str:
    p = tmp_path / "config.yaml"
    p.write_text(
        f"""
app: {{data_dir: "{tmp_path.as_posix()}/data"}}
llm:
  active_preset: opencode
  presets:
    opencode:
      base_url: https://example.com/v1
      model: test-model
      vision_model: test-model
      api_key_file: "{(tmp_path / "key.txt").as_posix()}"
""",
        encoding="utf-8",
    )
    return str(p)


def test_grab_rejects_bad_profile_before_network(tmp_path):
    r = CliRunner().invoke(
        app,
        ["grab", "https://example.com/BVx", "--profile", "bad", "--config", _config(tmp_path)],
    )
    assert r.exit_code == 2
    assert "--profile" in r.output


def test_grab_rejects_bad_p_before_network(tmp_path):
    r = CliRunner().invoke(
        app,
        ["grab", "https://example.com/BVx", "--p", "abc", "--config", _config(tmp_path)],
    )
    assert r.exit_code == 2
    assert "--p" in r.output or "格式错误" in r.output


def test_grab_rejects_unknown_llm_preset(tmp_path):
    r = CliRunner().invoke(
        app,
        ["grab", "https://example.com/BVx", "--llm-preset", "nope", "--config", _config(tmp_path)],
    )
    assert r.exit_code == 2
    assert "nope" in r.output


def test_grab_rejects_bad_glossary_mode(tmp_path):
    r = CliRunner().invoke(
        app,
        ["grab", "https://example.com/BVx", "--glossary-mode", "bad", "--config", _config(tmp_path)],
    )
    assert r.exit_code == 2
    assert "glossary-mode" in r.output


def test_retry_rejects_bad_profile_before_db(tmp_path):
    r = CliRunner().invoke(
        app,
        ["retry", "BVx", "--profile", "bad", "--config", _config(tmp_path)],
    )
    assert r.exit_code == 2
    assert "--profile" in r.output


def test_quality_reports_no_match_without_traceback(tmp_path):
    from typer.testing import CliRunner

    from transnote.cli import app

    r = CliRunner().invoke(app, ["quality", "不存在的课程", "--config", _config(tmp_path)])
    assert r.exit_code == 2
    assert "匹配到 0 个课程" in r.output
