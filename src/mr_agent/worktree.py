"""Per-MR git worktrees: isolated from the user's clone, hooks never run (spec §5.9)."""
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

from mr_agent.config import ProjectConfig
from mr_agent.models import MergeRequest

_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


def _git(cwd: Path | str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Every git call runs with hooks and fsmonitor disabled: the worktree content is untrusted."""
    return subprocess.run(["git", *_SAFE, *args], cwd=cwd, check=check, capture_output=True, text=True)


def _branch(mr: MergeRequest) -> str:
    return f"mr-agent/{mr.project_id}-{mr.iid}"


def _path(mr: MergeRequest, home: Path) -> Path:
    return home / "worktrees" / f"{mr.project_id}-{mr.iid}"


class WorktreeDiverged(Exception):
    """The MR's branch has local work that conflicts with origin; a human must resolve it."""


def is_ancestor(cwd: Path | str, a: str, b: str) -> bool:
    return _git(cwd, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def ensure_worktree(project: ProjectConfig, mr: MergeRequest, home: Path) -> Path:
    """Fetch the source branch and return a clean worktree for the MR, creating or syncing it.

    Unpushed agent commits are kept; uncommitted leftovers from a crashed run are discarded;
    a branch that diverged from origin raises WorktreeDiverged.
    """
    clone, branch, remote = project.local_path, _branch(mr), f"origin/{mr.source_branch}"
    wt = _path(mr, home)
    if wt.exists():
        _git(wt, "rebase", "--abort", check=False)
        if _git(wt, "status", "--porcelain").stdout.strip():
            _git(wt, "reset", "--hard", "HEAD")
            _git(wt, "clean", "-fd")
        _git(wt, "fetch", "origin", mr.source_branch)
        if is_ancestor(wt, "HEAD", remote):
            _git(wt, "merge", "--ff-only", remote)
        elif not is_ancestor(wt, remote, "HEAD"):
            raise WorktreeDiverged(f"{branch} diverged from {remote}")
        return wt
    _git(clone, "worktree", "prune")
    _git(clone, "fetch", "origin", mr.source_branch)
    if _git(clone, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode == 0:
        if _git(clone, "rev-list", "--count", f"{remote}..{branch}").stdout.strip() != "0":
            raise WorktreeDiverged(f"{branch} has unpushed commits and its worktree is missing")
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(clone, "worktree", "add", "--track", "-B", branch, str(wt), remote)
    return wt


def remove_worktree(project: ProjectConfig, mr: MergeRequest, home: Path) -> None:
    wt = _path(mr, home)
    if wt.exists():
        _git(project.local_path, "worktree", "remove", "--force", str(wt))
    _git(project.local_path, "worktree", "prune")
    _git(project.local_path, "branch", "-D", _branch(mr), check=False)


def diff_since(wt: Path, base_sha: str) -> tuple[str, list[str], int]:
    """Diff of the worktree (committed, staged, unstaged and untracked) against base_sha.

    Renames are reported as delete + add so both paths are checked. Binary and mode-only
    changes count as one line each.
    """
    _git(wt, "add", "-A", "-N")
    opts = ["-c", "core.quotepath=off", "diff", "--no-renames", "--no-ext-diff", "--no-textconv"]
    diff = _git(wt, *opts, "--binary", base_sha).stdout
    numstat = _git(wt, *opts, "--numstat", "-z", base_sha).stdout
    files, lines = [], 0
    for entry in filter(None, numstat.split("\0")):
        added, deleted, path = entry.split("\t", 2)
        files.append(path)
        lines += max(1, int(added) + int(deleted)) if added != "-" else 1
    return diff, files, lines


def diff_range(wt: Path, base: str, sha: str) -> str:
    """Commit-to-commit diff base..sha (never the working tree): what a push of `sha` adds on top of `base`."""
    opts = ["-c", "core.quotepath=off", "diff", "--binary", "--no-renames",
            "--no-ext-diff", "--no-textconv"]
    return _git(wt, *opts, base, sha).stdout


def commit(wt: Path, message: str) -> str:
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", message)
    return _git(wt, "rev-parse", "HEAD").stdout.strip()


def head(wt: Path) -> str:
    return _git(wt, "rev-parse", "HEAD").stdout.strip()


def reset_to(wt: Path, sha: str) -> None:
    """Move the branch to sha and drop every uncommitted or untracked change (a discarded agent attempt)."""
    _git(wt, "reset", "--hard", sha)
    _git(wt, "clean", "-fd")


def parents_and_message(wt: Path, sha: str) -> tuple[list[str], str]:
    out = _git(wt, "show", "-s", "--format=%P%n%B", sha).stdout
    parents, _, message = out.partition("\n")
    return parents.split(), message


def drop_commit(wt: Path, sha: str) -> bool:
    """Remove one commit from the branch history. Aborts and returns False on conflict."""
    r = _git(wt, "rebase", "--onto", f"{sha}^", sha, check=False)
    if r.returncode == 0:
        return True
    _git(wt, "rebase", "--abort", check=False)
    return False


def is_reverted(wt: Path, sha: str, branch: str) -> bool:
    """True if sha is gone from origin/<branch> or a later commit reverts it."""
    _git(wt, "fetch", "origin", branch)
    if _git(wt, "merge-base", "--is-ancestor", sha, f"origin/{branch}", check=False).returncode != 0:
        return True
    log = _git(wt, "log", f"origin/{branch}", "--grep", f"This reverts commit {sha}", "--format=%H")
    return bool(log.stdout.strip())


UNFINGERPRINTABLE = "unfingerprintable:"


def worktree_fingerprint(wt: Path) -> str:
    """Git tree sha of the whole worktree (tracked + untracked content and modes), via a temporary index.

    The real index is never touched. NOT covered: ignored files and committed nested repos' contents.
    Fails closed: if git cannot build the tree (e.g. a nested repo without a commit) it returns a sentinel
    starting with "unfingerprintable:" plus a random uuid, so two sentinels never compare equal.
    """
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
            for args in (("add", "-A"), ("write-tree",)):
                proc = subprocess.run(
                    ["git", *_SAFE, *args], cwd=wt, env=env, check=True,
                    capture_output=True, text=True)
        return proc.stdout.strip()
    except (subprocess.CalledProcessError, OSError) as e:
        reason = (getattr(e, "stderr", None) or str(e)).strip().splitlines()[:1]
        return f"{UNFINGERPRINTABLE} {''.join(reason)[:80]} {uuid.uuid4()}"
