"""Per-MR git worktrees: isolated from the user's clone, hooks never run (spec §5.9)."""
import subprocess
from pathlib import Path

from mr_agent.config import ProjectConfig
from mr_agent.models import MergeRequest

_NO_HOOKS = ["-c", "core.hooksPath=/dev/null"]


def _git(cwd: Path | str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def _branch(mr: MergeRequest) -> str:
    return f"mr-agent/{mr.project_id}-{mr.iid}"


def _path(mr: MergeRequest, home: Path) -> Path:
    return home / "worktrees" / f"{mr.project_id}-{mr.iid}"


def ensure_worktree(project: ProjectConfig, mr: MergeRequest, home: Path) -> Path:
    """Fetch the source branch and return the MR's worktree, creating it if needed.

    An existing worktree is kept as is, so the agent's earlier commits survive.
    """
    _git(project.local_path, "fetch", "origin", mr.source_branch)
    wt = _path(mr, home)
    if wt.exists():
        return wt
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(project.local_path, "worktree", "add", "--track", "-B", _branch(mr), str(wt),
         f"origin/{mr.source_branch}")
    return wt


def remove_worktree(project: ProjectConfig, mr: MergeRequest, home: Path) -> None:
    wt = _path(mr, home)
    if wt.exists():
        _git(project.local_path, "worktree", "remove", "--force", str(wt))
    _git(project.local_path, "worktree", "prune")
    _git(project.local_path, "branch", "-D", _branch(mr), check=False)


def diff_since(wt: Path, base_sha: str) -> tuple[str, list[str], int]:
    """Diff of the worktree (committed, staged, unstaged and untracked) against base_sha."""
    _git(wt, "add", "-A", "-N")
    diff = _git(wt, "-c", "core.quotepath=off", "diff", base_sha).stdout
    names = _git(wt, "-c", "core.quotepath=off", "diff", "--name-only", "-z", base_sha).stdout
    files = [f for f in names.split("\0") if f]
    lines = sum(1 for l in diff.splitlines()
                if (l.startswith("+") and not l.startswith("+++")) or (l.startswith("-") and not l.startswith("---")))
    return diff, files, lines


def commit(wt: Path, message: str) -> str:
    _git(wt, "add", "-A")
    _git(wt, *_NO_HOOKS, "commit", "-m", message)
    return _git(wt, "rev-parse", "HEAD").stdout.strip()


def drop_commit(wt: Path, sha: str) -> bool:
    """Remove one commit from the branch history. Aborts and returns False on conflict."""
    r = _git(wt, *_NO_HOOKS, "rebase", "--onto", f"{sha}^", sha, check=False)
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
