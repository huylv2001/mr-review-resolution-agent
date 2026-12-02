from mr_agent.config import Config, ProjectConfig
import subprocess

from mr_agent.models import MergeRequest, Plan
from mr_agent import validation as v


def mr():
    return MergeRequest(project_id=1, iid=7, title="t", source_branch="feature/x", target_branch="main",
                        state="opened", author_id=1, sha="", web_url="")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def plan(files=("calc.py",), reply="done"):
    return Plan(kind="code_change", category="logic", ui_signal=False, summary="s", steps=[],
                files=list(files), draft_reply=reply)


def test_flaky_detected(tmp_path):
    marker = tmp_path / "marker"
    cmd = f"test -f {marker} || (touch {marker}; exit 1)"
    wt = tmp_path / "wt"
    wt.mkdir()
    project = ProjectConfig(local_path=str(tmp_path), test_cmd=cmd)
    build_ok, tests_ok, flaky, lint_only = v.run_checks(wt, project, 30)
    assert (build_ok, tests_ok, flaky, lint_only) == (True, False, True, False)


def test_none_commands_ok_and_lint_only_and_timeout(tmp_path):
    p = ProjectConfig(local_path=str(tmp_path))
    assert v.run_checks(tmp_path, p, 5) == (True, True, False, False)
    p = ProjectConfig(local_path=str(tmp_path), lint_cmd="false", test_cmd="true")
    assert v.run_checks(tmp_path, p, 5) == (False, True, False, True)
    p = ProjectConfig(local_path=str(tmp_path), test_cmd="sleep 5")
    assert v.run_checks(tmp_path, p, 1) == (True, False, False, False)


def test_report_collects_violations(repos, home):
    from mr_agent import worktree as wtm
    remote, clone = repos
    project = ProjectConfig(local_path=str(clone))
    wt = wtm.ensure_worktree(project, mr(), home)
    base = git(wt, "rev-parse", "HEAD")
    (wt / "tests" / "test_calc.py").unlink()
    (wt / "other.py").write_text("x = 1\n")
    report = v.build_report(wt, base, plan(reply="ping @bob tomorrow"),
                            {"reviewer_verdict": "resolves", "reviewer_notes": "ok"},
                            (True, True, False, False), Config(gitlab_url="x"))
    text = "\n".join(report.violations)
    assert "other.py" in text and "test file deleted" in text and "@mention" in text
    assert report.reviewer_verdict == "resolves" and report.reviewer_notes == "ok"
    assert sorted(report.files_changed) == ["other.py", "tests/test_calc.py"]
    assert report.build_ok and report.tests_ok and report.lines_changed == 6
    bad = v.build_report(wt, base, plan(), {"reviewer_verdict": "bogus"}, (True, True, False, False),
                         Config(gitlab_url="x"))
    assert bad.reviewer_verdict == "unsure" and bad.reviewer_notes == ""


def test_timeout_kills_process_group(tmp_path):
    import time
    p = ProjectConfig(local_path=str(tmp_path), test_cmd="sh -c 'sleep 30 & wait'")
    t = time.monotonic()
    assert v.run_checks(tmp_path, p, 1) == (True, False, False, False)
    assert time.monotonic() - t < 8


def test_non_dict_reviewer_is_unsure(repos, home):
    from mr_agent import worktree as wtm
    remote, clone = repos
    wt = wtm.ensure_worktree(ProjectConfig(local_path=str(clone)), mr(), home)
    base = git(wt, "rev-parse", "HEAD")
    r = v.build_report(wt, base, plan(), "resolves", (True, True, False, False), Config(gitlab_url="x"))
    assert r.reviewer_verdict == "unsure" and r.reviewer_notes == ""


# --- C1: checks run under sandbox-exec ---

import os
import shlex
import sys
import uuid
from pathlib import Path

import pytest

from mr_agent import orchestrator

PY = shlex.quote(sys.executable)


def test_sandbox_profile_content(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    prof = v.sandbox_profile(wt)
    assert prof.startswith("(version 1)") and "(allow default)" in prof
    assert "(deny network-outbound)" in prof and '(allow network-outbound (remote ip "localhost:*"))' in prof
    assert '(global-name "com.apple.SecurityServer")' in prof and '(global-name "com.apple.securityd")' in prof
    assert "(deny file-write*)" in prof
    for p in (os.path.realpath(wt), "/private/tmp", "/private/var/folders"):
        assert f'(subpath "{p}")' in prof
    assert '(literal "/dev/null")' in prof and '(literal "/dev/tty")' in prof
    assert prof.index("(deny file-write*)") < prof.index("(allow file-write*")
    assert prof.index("(deny network-outbound)") < prof.index("(allow network-outbound")


def test_sandbox_profile_quotes_paths(tmp_path):
    wt = tmp_path / 'we"ird\\dir'
    wt.mkdir()
    assert '\\"ird\\\\dir' in v.sandbox_profile(wt)


def test_check_cannot_reach_network(tmp_path):
    p = ProjectConfig(local_path=str(tmp_path), test_cmd="curl -sS -m 10 -o /dev/null https://example.com")
    assert v.run_checks(tmp_path, p, 30)[1] is False
    # denied by the sandbox (EPERM), not merely unreachable
    script = ("import socket, sys\ns = socket.socket(); s.settimeout(5)\n"
              "try:\n    s.connect(('1.1.1.1', 443))\nexcept PermissionError:\n    sys.exit(1)\nexcept OSError:\n    pass\n")
    (tmp_path / "net.py").write_text(script)
    p = ProjectConfig(local_path=str(tmp_path), test_cmd=f"{PY} -B net.py")
    assert v.run_checks(tmp_path, p, 30)[1] is False


def test_check_cannot_write_outside_worktree(tmp_path):
    target = Path.home() / f".mr-agent-sandbox-probe-{uuid.uuid4().hex}"
    p = ProjectConfig(local_path=str(tmp_path), test_cmd=f"echo x > {shlex.quote(str(target))}")
    try:
        assert v.run_checks(tmp_path, p, 30)[1] is False
        assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_check_can_write_inside_worktree(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    p = ProjectConfig(local_path=str(tmp_path), test_cmd=f"{PY} -B -c \"open('out.txt','w').write('ok')\"")
    assert v.run_checks(wt, p, 30)[1] is True
    assert (wt / "out.txt").read_text() == "ok"


def test_check_env_has_no_credentials(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "SSH_AUTH_SOCK", "GPG_AGENT_INFO", "SSH_AGENT_PID"):
        monkeypatch.setenv(k, "leak-me")
    p = ProjectConfig(local_path=str(tmp_path), test_cmd="env > env.txt")
    assert v.run_checks(tmp_path, p, 30)[1] is True
    env = (tmp_path / "env.txt").read_text()
    assert "leak-me" not in env


def test_missing_sandbox_exec_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(v, "SANDBOX_EXEC", str(tmp_path / "no-such-sandbox-exec"))
    p = ProjectConfig(local_path=str(tmp_path), test_cmd="true")
    with pytest.raises(v.ValidationSandboxUnavailable):
        v.run_checks(tmp_path, p, 30)


def test_failing_sandbox_probe_raises(tmp_path, monkeypatch):
    fake = tmp_path / "sandbox-exec"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(v, "SANDBOX_EXEC", str(fake))
    p = ProjectConfig(local_path=str(tmp_path), test_cmd="true")
    with pytest.raises(v.ValidationSandboxUnavailable):
        v.run_checks(tmp_path, p, 30)


def test_orchestrator_escalates_when_validation_sandbox_unavailable(orch, monkeypatch):
    def unavailable(*a, **kw):
        raise v.ValidationSandboxUnavailable("no sandbox-exec")

    monkeypatch.setattr(orchestrator, "run_checks", unavailable)
    orch.run_once()
    item = orch.item("d1")
    assert item.state.value == "ESCALATED"
    assert orch.reasons(item.id)[-1].startswith("validation sandbox unavailable")
    assert orch.wt_head() == orch.base


# --- which checks are configured ---

def test_configured_checks_lists_only_the_configured_commands_in_order():
    from mr_agent.config import ProjectConfig
    assert v.configured_checks(ProjectConfig(local_path="/x")) == []
    assert v.configured_checks(ProjectConfig(local_path="/x", test_cmd="t")) == ["test"]
    assert v.configured_checks(ProjectConfig(local_path="/x", test_cmd="t", build_cmd="b", lint_cmd="l")) == [
        "lint", "build", "test"]
