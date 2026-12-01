import subprocess
from pathlib import Path

from mr_agent.config import ProjectConfig
from mr_agent.models import MergeRequest
from mr_agent import worktree as wtm


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def mr():
    return MergeRequest(project_id=1, iid=7, title="t", source_branch="feature/x", target_branch="main",
                        state="opened", author_id=1, sha="", web_url="")


def setup(repos, home):
    remote, clone = repos
    project = ProjectConfig(local_path=str(clone))
    return remote, clone, project, wtm.ensure_worktree(project, mr(), home)


def test_worktree_isolated_from_clone(repos, home):
    _, clone, _, wt = setup(repos, home)
    (wt / "calc.py").write_text("changed\n")
    assert "changed" not in (clone / "calc.py").read_text()
    assert git(wt, "branch", "--show-current") == "mr-agent/1-7"
    assert wtm.ensure_worktree(ProjectConfig(local_path=str(clone)), mr(), home) == wt


def test_diff_since_includes_untracked_and_commit(repos, home):
    _, _, _, wt = setup(repos, home)
    base = git(wt, "rev-parse", "HEAD")
    (wt / "new.py").write_text("x = 1\n")
    (wt / "calc.py").write_text("def add(a, b):\n    return b + a\n")
    diff, files, lines = wtm.diff_since(wt, base)
    assert sorted(files) == ["calc.py", "new.py"]
    assert "+x = 1" in diff and lines == 3
    sha = wtm.commit(wt, "msg")
    assert sha == git(wt, "rev-parse", "HEAD")
    assert sorted(wtm.diff_since(wt, base)[1]) == ["calc.py", "new.py"]


def _commit_file(wt, name, content):
    (wt / name).write_text(content)
    return wtm.commit(wt, f"add {name}")


def test_drop_middle_commit(repos, home):
    _, _, _, wt = setup(repos, home)
    _commit_file(wt, "a.txt", "a\n")
    b = _commit_file(wt, "b.txt", "b\n")
    _commit_file(wt, "c.txt", "c\n")
    assert wtm.drop_commit(wt, b) is True
    assert not (wt / "b.txt").exists() and (wt / "a.txt").exists() and (wt / "c.txt").exists()


def test_drop_commit_conflict_returns_false(repos, home):
    _, _, _, wt = setup(repos, home)
    a = _commit_file(wt, "a.txt", "1\n")
    _commit_file(wt, "a.txt", "1\n2\n")
    head = git(wt, "rev-parse", "HEAD")
    assert wtm.drop_commit(wt, a) is False
    assert git(wt, "status", "--porcelain") == ""
    assert git(wt, "rev-parse", "HEAD") == head
    assert git(wt, "branch", "--show-current") == "mr-agent/1-7"


def test_is_reverted(repos, home):
    _, clone, project, wt = setup(repos, home)
    sha = _commit_file(wt, "a.txt", "a\n")
    git(wt, "push", "origin", "HEAD:feature/x")
    assert wtm.is_reverted(wt, sha, "feature/x") is False
    # someone else reverts it on the remote
    git(clone, "fetch", "origin")
    git(clone, "checkout", "-B", "feature/x", "origin/feature/x")
    git(clone, "revert", "--no-edit", sha)
    git(clone, "push", "origin", "feature/x")
    assert wtm.is_reverted(wt, sha, "feature/x") is True
    # or the history was rewritten so the sha is no longer an ancestor
    sha2 = _commit_file(wt, "b.txt", "b\n")
    git(wt, "push", "origin", "HEAD:feature/x", "--force")
    git(clone, "fetch", "origin")
    git(wt, "reset", "--hard", "origin/feature/x~1")
    git(wt, "push", "origin", "HEAD:feature/x", "--force")
    assert wtm.is_reverted(wt, sha2, "feature/x") is True


def test_remove_worktree(repos, home):
    _, clone, project, wt = setup(repos, home)
    wtm.remove_worktree(project, mr(), home)
    assert not wt.exists()
    assert "mr-agent/1-7" not in git(clone, "branch", "--list")
