import sys
from dataclasses import replace
from pathlib import Path

from mr_agent import cli_config
from mr_agent.config import Config, PlatformTarget, ProjectConfig, UiVerifyConfig
from mr_agent.ui_verify.build import run_prepare


def test_run_prepare_runs_in_the_copy_with_the_build_variables_and_reports_failure(tmp_path):
    ok, tail = run_prepare(tmp_path, 'echo "$MR_AGENT_SHA|$MR_AGENT_BUILD_DIR|$PWD" > seen.txt', tmp_path / "cache", "abc", "dev", 20)
    assert ok and (tmp_path / "seen.txt").read_text().strip().startswith(f"abc|{tmp_path / 'cache'}|")
    ok, tail = run_prepare(tmp_path, "echo boom >&2; exit 3", tmp_path, "abc", "dev", 20)
    assert not ok and "boom" in tail
    ok, tail = run_prepare(tmp_path, "sleep 5", tmp_path, "abc", "dev", 1)
    assert not ok and "timed out" in tail


def test_run_prepare_does_not_pass_model_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    ok, _ = run_prepare(tmp_path, 'test -z "$ANTHROPIC_API_KEY"', tmp_path, "abc", "dev", 20)
    assert ok


def test_saving_the_settings_from_the_app_keeps_prepare_cmd(tmp_path):
    t = PlatformTarget(app_id="a.b", device="iPhone", build_cmd="make", app_path="out/x.app", prepare_cmd="resolve-deps")
    uv = UiVerifyConfig(enabled=True, targets={"ios": t})
    cfg = Config(gitlab_url="https://g.example", projects={1: ProjectConfig(local_path=str(tmp_path), ui_verify=uv)})
    doc = cli_config.editable(cfg)
    assert "prepare_cmd" not in doc["projects"]["1"]["ui_verify"]["ios"]          # not editable in the app
    doc["projects"]["1"]["ui_verify"]["ios"]["build_cmd"] = "make all"
    new = cli_config.apply(cfg, doc)
    saved = new.projects[1].ui_verify.targets["ios"]
    assert saved.build_cmd == "make all" and saved.prepare_cmd == "resolve-deps"
