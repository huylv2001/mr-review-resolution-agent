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
