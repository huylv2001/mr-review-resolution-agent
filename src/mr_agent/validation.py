"""Independent validation: Python re-runs the checks and inspects the diff itself (spec §5.13).

Every check runs under macOS `sandbox-exec` (see `sandbox_profile`): no outbound network except localhost, no
Keychain (SecurityServer) lookups, and writes only to the worktree, temp dirs and common build caches. The checks
get the agent environment minus model credentials and SSH/GPG agent sockets.
"""
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from mr_agent.config import Config, ProjectConfig
from mr_agent.guards.agent_guard import agent_env
from mr_agent.guards.diff_checks import new_test_files, reply_violations, scope_violations, test_weakening
from mr_agent.models import Plan, ValidationReport
from mr_agent import worktree as wtm
from mr_agent.worktree import diff_since

_VERDICTS = ("resolves", "does_not_resolve", "unsure")
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_CACHE_DIRS = ("~/.gradle", "~/.m2", "~/.npm", "~/.cache", "~/Library/Caches", "~/.cargo", "~/go")
_DROPPED_ENV = {"CLAUDE_CODE_OAUTH_TOKEN", "SSH_AUTH_SOCK", "GPG_AGENT_INFO", "SSH_AGENT_PID"}


class ValidationSandboxUnavailable(RuntimeError):
    """sandbox-exec is missing or does not work: checks must not run unsandboxed."""


def _sbpl(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_profile(wt: Path, extra_writable: "tuple[Path, ...] | list[Path]" = ()) -> str:
    """SBPL profile for the validation checks of worktree `wt` (`extra_writable`: more directories to allow writes in)."""
    writable = [os.path.realpath(wt), os.path.realpath(tempfile.gettempdir()), "/private/tmp", "/private/var/folders"]
    writable += [os.path.realpath(p) for p in extra_writable]
    writable += [os.path.realpath(p) for p in map(os.path.expanduser, _CACHE_DIRS) if os.path.exists(p)]
    subpaths = " ".join(f"(subpath {_sbpl(p)})" for p in dict.fromkeys(writable))
    return ("(version 1)\n(allow default)\n"
            "(deny network-outbound)\n(allow network-outbound (remote ip \"localhost:*\"))\n"
            "(deny mach-lookup (global-name \"com.apple.SecurityServer\") (global-name \"com.apple.securityd\"))\n"
            "(deny file-write*)\n"
            f"(allow file-write* {subpaths} (literal \"/dev/null\") (literal \"/dev/tty\"))\n")


def validation_env() -> dict[str, str]:
    """agent_env() without model credentials or SSH/GPG agent access."""
    return {k: v for k, v in agent_env().items()
            if not (k.upper().startswith("ANTHROPIC_") or k.upper() in _DROPPED_ENV)}


def _check_sandbox(profile: str) -> None:
    try:
        ok = subprocess.run([SANDBOX_EXEC, "-p", profile, "/usr/bin/true"], capture_output=True,
                            timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        raise ValidationSandboxUnavailable(f"{SANDBOX_EXEC}: {e}") from e
    if not ok:
        raise ValidationSandboxUnavailable(f"{SANDBOX_EXEC} probe failed")


def _run(wt: Path, cmd: str | None, timeout_s: int, profile: str) -> bool:
    if cmd is None:
        return True
    proc = subprocess.Popen([SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c", cmd], cwd=wt, env=validation_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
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


def configured_checks(project: ProjectConfig) -> list[str]:
    """The checks `run_checks` really runs for this project, in order. Empty: nothing verifies a change."""
    return [name for name, cmd in (("lint", project.lint_cmd), ("build", project.build_cmd), ("test", project.test_cmd))
            if cmd is not None]


def run_checks(wt: Path, project: ProjectConfig, timeout_s: int) -> tuple[bool, bool, bool, bool]:
    """Returns (build_ok, tests_ok, flaky, lint_only). A lint failure counts against build_ok.

    Raises ValidationSandboxUnavailable if a check is configured and sandbox-exec is missing or broken."""
    profile = sandbox_profile(wt)
    if any(c is not None for c in (project.lint_cmd, project.build_cmd, project.test_cmd)):
        _check_sandbox(profile)
    lint_ok = _run(wt, project.lint_cmd, timeout_s, profile)
    compile_ok = _run(wt, project.build_cmd, timeout_s, profile)
    tests_ok = _run(wt, project.test_cmd, timeout_s, profile)
    flaky = False
    if not tests_ok:
        flaky = _run(wt, project.test_cmd, timeout_s, profile)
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
        # a regression test the agent adds for the comment is expected; it need not be listed in the plan
        violations=scope_violations([f for f in files if f not in set(new_test_files(diff))], plan.files)
        + test_weakening(diff) + reply_violations(plan.draft_reply),
    )


_REGRESSION_STATUS = ("added", "not_possible", "not_needed")


def regression_report(wt: Path, base_sha: str, project: ProjectConfig, declared, diff: str,
                      timeout_s: int) -> tuple[dict, list[str]]:
    """What is known about the regression test, and the violations it adds.

    The agent's claim is never taken as proof. When it says it added a test, the test files are located in the diff
    itself, and (with a test command configured) the test is run against the ORIGINAL code: a test that passes there
    does not reproduce the comment. Without a test command the test is reported as unverified, never as proven."""
    d = declared if isinstance(declared, dict) else {}
    status = d.get("status") if d.get("status") in _REGRESSION_STATUS else "undeclared"
    note = str(d.get("note") or "")[:500]
    files = new_test_files(diff)
    out = {"status": status, "files": files, "note": note, "proof": None}
    if status != "added":
        return out, []
    if not files:
        out["proof"] = "missing"
        return out, ["a regression test was declared but the diff adds no test file"]
    if project.test_cmd is None:
        out["proof"] = "unverified"
        return out, []
    proof = _fails_on_old_code(wt, base_sha, files, project.test_cmd, timeout_s)
    out["proof"] = proof
    if proof == "not_reproducing":
        return out, ["the new test also passes on the original code, so it does not reproduce the comment"]
    return out, []


def _fails_on_old_code(wt: Path, base_sha: str, files: list[str], test_cmd: str, timeout_s: int) -> str:
    """"verified" when the test command FAILS on base_sha plus only the new test files, else "not_reproducing"
    (it passed) or "unverified" (the check itself could not run)."""
    tmp = Path(tempfile.mkdtemp(prefix="mr-agent-regress-"))
    copy = tmp / "old"
    try:
        wtm._git(wt, "worktree", "add", "--detach", str(copy), base_sha)
        for f in files:
            dst = copy / f
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes((Path(wt) / f).read_bytes())
        profile = sandbox_profile(copy)
        _check_sandbox(profile)
        passed_on_old = _run(copy, test_cmd, timeout_s, profile)
        return "not_reproducing" if passed_on_old else "verified"
    except Exception:
        return "unverified"
    finally:
        wtm._git(wt, "worktree", "remove", "--force", str(copy), check=False)
        wtm._git(wt, "worktree", "prune", check=False)
        shutil.rmtree(tmp, ignore_errors=True)
