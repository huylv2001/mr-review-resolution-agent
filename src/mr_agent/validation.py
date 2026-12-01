"""Independent validation: Python re-runs the checks and inspects the diff itself (spec §5.13)."""
import os
import signal
import subprocess
from pathlib import Path

from mr_agent.config import Config, ProjectConfig
from mr_agent.guards.agent_guard import agent_env
from mr_agent.guards.diff_checks import reply_violations, scope_violations, test_weakening
from mr_agent.models import Plan, ValidationReport
from mr_agent.worktree import diff_since

_VERDICTS = ("resolves", "does_not_resolve", "unsure")


def _run(wt: Path, cmd: str | None, timeout_s: int) -> bool:
    if cmd is None:
        return True
    proc = subprocess.Popen(cmd, shell=True, cwd=wt, env=agent_env(), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    try:
        proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return False
    return proc.returncode == 0


def run_checks(wt: Path, project: ProjectConfig, timeout_s: int) -> tuple[bool, bool, bool, bool]:
    """Returns (build_ok, tests_ok, flaky, lint_only). A lint failure counts against build_ok."""
    lint_ok = _run(wt, project.lint_cmd, timeout_s)
    compile_ok = _run(wt, project.build_cmd, timeout_s)
    tests_ok = _run(wt, project.test_cmd, timeout_s)
    flaky = False
    if not tests_ok:
        flaky = _run(wt, project.test_cmd, timeout_s)
    lint_only = not lint_ok and compile_ok and tests_ok
    return lint_ok and compile_ok, tests_ok, flaky, lint_only


def build_report(wt: Path, base_sha: str, plan: Plan, reviewer: dict,
                 checks: tuple[bool, bool, bool, bool], cfg: Config) -> ValidationReport:
    diff, files, lines = diff_since(wt, base_sha)
    if not isinstance(reviewer, dict):
        reviewer = {}
    verdict = reviewer.get("reviewer_verdict")
    if verdict not in _VERDICTS:
        verdict = "unsure"
    build_ok, tests_ok, flaky, lint_only = checks
    return ValidationReport(
        build_ok=build_ok, tests_ok=tests_ok, flaky=flaky, lint_only=lint_only,
        reviewer_verdict=verdict, reviewer_notes=str(reviewer.get("reviewer_notes") or ""),
        diff=diff, lines_changed=lines, files_changed=files,
        violations=scope_violations(files, plan.files) + test_weakening(diff) + reply_violations(plan.draft_reply),
    )
