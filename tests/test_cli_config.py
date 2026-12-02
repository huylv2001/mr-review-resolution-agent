"""`config show/apply` and `doctor`: the Setup tab of the Mac app edits the config only through these."""
import copy
import json
import os

import pytest
from test_cli import invoke

from mr_agent import cli_config, config
from mr_agent.config import Config, Limits, PlatformTarget, PolicyConfig, ProjectConfig, UiVerifyConfig


@pytest.fixture
def cfg(home, tmp_path):
    repo = tmp_path / "repo129"
    repo.mkdir()
    c = Config(gitlab_url="https://gitlab.example.com", poll_seconds=60, trusted_reviewers=["bob"],
               implement_model="claude-haiku-5-5", policy=PolicyConfig(max_lines=77))
    c.projects[129] = ProjectConfig(local_path=str(repo), lint_cmd="lint it", policy_overrides={"max_files": 3})
    c.limits = Limits(tokens_per_day=5_000_000)
    config.save(c)
    return c


def shown():
    r = invoke("config", "show", "--json")
    assert r.exit_code == 0, r.output
    return json.loads(r.stdout)


def apply(doc, raw=None):
    return invoke("config", "apply", input=raw if raw is not None else json.dumps(doc))


def test_show_has_the_editable_subset_and_no_secrets(cfg):
    d = shown()
    assert set(d) == {"gitlab_url", "poll_seconds", "only_own_mrs", "skip_notices", "auto_rebase", "limits", "projects"}
    assert d["gitlab_url"] == "https://gitlab.example.com" and d["limits"]["tokens_per_day"] == 5_000_000
    p = d["projects"]["129"]
    assert p["lint_cmd"] == "lint it" and p["build_cmd"] == "" and p["ci_required"] is True
    assert p["ui_verify"] == {"enabled": False, "auto": False, "ios": None, "android": None}
    assert "policy" not in d and "trusted_reviewers" not in d


def test_show_then_apply_changes_nothing_and_keeps_what_the_app_does_not_edit(cfg):
    before = config.load()
    r = apply(shown())
    assert r.exit_code == 0, r.output
    after = config.load()
    assert after == before and after.policy.max_lines == 77 and after.trusted_reviewers == ["bob"]
    assert after.projects[129].policy_overrides == {"max_files": 3} and after.implement_model == "claude-haiku-5-5"


def test_apply_edits_limits_and_adds_a_project_with_per_platform_ui_verify(cfg, tmp_path):
    new_repo = tmp_path / "repo130"
    new_repo.mkdir()
    d = shown()
    d["limits"]["tokens_per_day"] = 2_000_000
    d["projects"]["130"] = {"local_path": str(new_repo), "build_cmd": "make", "test_cmd": "", "lint_cmd": "", "ci_required": False,
                            "ui_verify": {"enabled": True, "auto": False,
                                          "ios": {"app_id": "a.b", "device": "iPhone 17", "build_cmd": "xb", "app_path": "x.app"},
                                          "android": None}}
    r = apply(d)
    assert r.exit_code == 0, r.output
    c = config.load()
    assert c.limits.tokens_per_day == 2_000_000 and c.projects[130].build_cmd == "make" and c.projects[130].test_cmd is None
    assert list(c.projects[130].ui_verify.targets) == ["ios"] and c.projects[130].ui_verify.enabled
    assert shown()["projects"]["130"]["ui_verify"]["ios"]["app_id"] == "a.b"


def test_a_flat_ui_verify_project_is_shown_per_platform_and_saved_without_mixing(cfg, tmp_path):
    c = config.load()
    c.projects[129].ui_verify = UiVerifyConfig(enabled=True, app_id="a.b", device="iPhone 17", build_cmd="xb",
                                               app_path="x.app", max_steps=12)
    config.save(c)
    d = shown()
    assert d["projects"]["129"]["ui_verify"]["ios"]["app_id"] == "a.b"
    assert apply(d).exit_code == 0
    uv = config.load().projects[129].ui_verify
    assert uv.targets["ios"].app_id == "a.b" and uv.app_id == "" and uv.max_steps == 12


@pytest.mark.parametrize("path,value,message", [
    (("projects",), {"0": {}}, "projects.0"),
    (("projects",), {"abc": {}}, "projects.abc"),
    (("gitlab_url",), "ftp://x", "gitlab_url"),
    (("gitlab_url",), 5, "gitlab_url"),
    (("poll_seconds",), 1, "poll_seconds"),
    (("poll_seconds",), True, "poll_seconds"),
    (("limits", "tokens_per_day"), -1, "limits.tokens_per_day"),
    (("limits", "reply_per_day"), "many", "limits.reply_per_day"),
    (("projects", "129", "local_path"), "/no/such/dir", "projects.129.local_path"),
    (("projects", "129", "local_path"), "relative/dir", "projects.129.local_path"),
    (("projects", "129", "build_cmd"), 5, "projects.129.build_cmd"),
    (("projects", "129", "ci_required"), "yes", "projects.129.ci_required"),
    (("surprise",), 1, "surprise"),
    (("projects", "129", "surprise"), 1, "projects.129.surprise"),
])
def test_invalid_documents_are_rejected_and_leave_the_file_untouched(cfg, path, value, message):
    before = (config.home() / "config.toml").read_bytes()
    d = shown()
    node = d
    for k in path[:-1]:
        node = node[k]
    node[path[-1]] = value
    r = apply(d)
    assert r.exit_code == 1 and message in r.stderr
    assert (config.home() / "config.toml").read_bytes() == before
    assert not list(config.home().glob("config.toml.bak-*"))


def test_invalid_ui_verify_is_rejected_with_the_field_path(cfg):
    d = shown()
    d["projects"]["129"]["ui_verify"] = {"enabled": True, "auto": False, "ios": None,
                                         "android": {"app_id": "a", "device": "pixel_6", "build_cmd": "g", "app_path": "a.apk", "image": "nope"}}
    r = apply(d)
    assert r.exit_code == 1 and "projects.129" in r.stderr and "image" in r.stderr
    d["projects"]["129"]["ui_verify"] = {"enabled": True, "auto": False, "ios": {"app_id": "a"}, "android": None}
    assert apply(d).exit_code == 1


def test_broken_or_oversized_input_is_refused(cfg):
    assert apply(None, raw="{not json").exit_code == 1
    assert apply(None, raw="[]").exit_code == 1
    assert apply(None, raw="x" * 300_000).exit_code == 1


def test_apply_backs_up_and_writes_atomically(cfg):
    d = shown()
    d["poll_seconds"] = 120
    r = apply(d)
    out = json.loads(r.stdout)
    assert out["saved"] is True and out["restart_needed"] is False
    assert os.path.exists(out["backup"]) and "poll_seconds = 60" in open(out["backup"]).read()
    assert config.load().poll_seconds == 120 and not list(config.home().glob("*.tmp"))


def test_apply_without_a_config_points_to_setup(home):
    r = apply({"gitlab_url": "https://x.example.com"})
    assert r.exit_code == 1 and "setup" in r.stderr


# --- doctor ---

class GL:
    def __init__(self, fail=None):
        self.fail = fail

    def current_user(self):
        if self.fail:
            raise RuntimeError(self.fail)
        from mr_agent.models import User
        return User(1, "huyle")


def names(checks):
    return {c["name"]: c for c in checks}


def test_doctor_all_ok(cfg, tmp_path):
    (tmp_path / "repo129" / ".git").mkdir()
    out = names(cli_config.doctor_checks(config.load(), lambda url: "tok", lambda url, tok: GL(), lambda: None))
    assert all(c["ok"] for c in out.values()), out
    assert "huyle" in out["gitlab"]["detail"]


def test_doctor_reports_each_failure(cfg):
    out = names(cli_config.doctor_checks(config.load(), lambda url: None, lambda url, tok: GL(), lambda: None))
    assert out["token"]["ok"] is False and "setup" in out["token"]["detail"] and out["gitlab"]["ok"] is False
    assert out["project 129"]["ok"] is False  # not a git repository
    out = names(cli_config.doctor_checks(config.load(), lambda url: "tok", lambda url, tok: GL("HTTP 503"), lambda: None))
    assert out["gitlab"]["ok"] is False and "503" in out["gitlab"]["detail"]

    def no_sandbox():
        raise cli_config.SandboxUnavailable("old sdk")
    out = names(cli_config.doctor_checks(config.load(), lambda url: "tok", lambda url, tok: GL(), no_sandbox))
    assert out["sandbox"]["ok"] is False and "old sdk" in out["sandbox"]["detail"]


def test_doctor_command_outputs_json(cfg, monkeypatch):
    monkeypatch.setattr(cli_config, "check_sandbox_support", lambda: None)
    monkeypatch.setattr(cli_config.credentials, "get_token", lambda url: None)
    r = invoke("doctor", "--json")
    assert r.exit_code == 0 and {c["name"] for c in json.loads(r.stdout)["checks"]} >= {"config", "token", "project 129"}


# --- review fixes ---

def test_show_does_not_redact_a_command_that_contains_a_secret(cfg, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value-123456")
    c = config.load()
    c.projects[129].test_cmd = "TOKEN=sk-ant-secret-value-123456 pytest"
    config.save(c)
    d = shown()
    assert d["projects"]["129"]["test_cmd"] == "TOKEN=sk-ant-secret-value-123456 pytest"   # the user's own setting, verbatim
    assert apply(d).exit_code == 0
    assert config.load().projects[129].test_cmd == "TOKEN=sk-ant-secret-value-123456 pytest"


def test_an_existing_value_below_the_minimum_can_be_saved_unchanged_but_not_newly_set(cfg):
    c = config.load()
    c.poll_seconds, c.limits.push_per_hour = 5, 0
    config.save(c)
    assert apply(shown()).exit_code == 0          # untouched values are never re-validated
    d = shown()
    d["poll_seconds"] = 3                          # a NEW bad value is refused
    assert apply(d).exit_code == 1


def test_a_utf8_multiline_command_round_trips(cfg):
    c = config.load()
    c.projects[129].lint_cmd = "echo 'đẹp'\nls"
    config.save(c)
    assert apply(shown()).exit_code == 0 and config.load().projects[129].lint_cmd == "echo 'đẹp'\nls"
