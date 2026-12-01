import shutil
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
    # or the history was rewritten and the patch is gone with the sha
    sha2 = _commit_file(wt, "b.txt", "b\n")
    git(wt, "push", "origin", "HEAD:feature/x", "--force")
    git(wt, "reset", "--hard", "origin/feature/x~1")
    git(wt, "push", "origin", "HEAD:feature/x", "--force")
    assert wtm.is_reverted(wt, sha2, "feature/x") is True


def test_rebased_commit_is_not_reverted(repos, home):
    _, clone, project, wt = setup(repos, home)
    sha = _commit_file(wt, "a.txt", "a\n")
    git(wt, "push", "origin", "HEAD:feature/x")
    # upstream rebases the branch onto a new commit: sha vanishes, its patch stays
    git(wt, "reset", "--hard", "HEAD~1")
    _commit_file(wt, "z.txt", "z\n")
    git(wt, "cherry-pick", sha)
    git(wt, "push", "origin", "HEAD:feature/x", "--force")
    assert wtm.is_ancestor(wt, sha, "origin/feature/x") is False
    assert wtm.is_reverted(wt, sha, "feature/x") is False


def test_unknown_sha_is_not_reverted(repos, home):
    _, _, _, wt = setup(repos, home)
    assert wtm.is_reverted(wt, "f" * 40, "feature/x") is False


def test_remove_worktree(repos, home):
    _, clone, project, wt = setup(repos, home)
    wtm.remove_worktree(project, mr(), home)
    assert not wt.exists()
    assert "mr-agent/1-7" not in git(clone, "branch", "--list")


def test_diff_since_rename_shows_both_paths(repos, home):
    from mr_agent.guards.diff_checks import test_weakening
    _, _, _, wt = setup(repos, home)
    base = git(wt, "rev-parse", "HEAD")
    (wt / "src").mkdir()
    git(wt, "mv", "tests/test_calc.py", "src/calc2.py")
    diff, files, _ = wtm.diff_since(wt, base)
    assert {"tests/test_calc.py", "src/calc2.py"} <= set(files)
    assert any("test file deleted" in v for v in test_weakening(diff))


def test_diff_since_line_counts(repos, home):
    _, _, _, wt = setup(repos, home)
    (wt / "dash.txt").write_text("--a\nkeep\n")
    (wt / "bin.dat").write_bytes(b"\x00\x01\x02\xff")
    base = _commit_file(wt, "plus.txt", "x\n")
    # removed line starting with "--", added line starting with "++"
    (wt / "dash.txt").write_text("keep\n++b\n")
    diff, files, lines = wtm.diff_since(wt, base)
    assert files == ["dash.txt"] and lines == 2 and "-" + "--a" in diff
    # binary add counts as >=1 and is visible in the diff
    (wt / "bin2.dat").write_bytes(b"\x00\x01\x02\xfe")
    diff, files, lines = wtm.diff_since(wt, base)
    assert "bin2.dat" in files and lines == 3 and "bin2.dat" in diff
    # mode-only change
    (wt / "calc.py").chmod(0o755)
    _, files, lines = wtm.diff_since(wt, base)
    assert "calc.py" in files and lines == 4


def test_ensure_fast_forwards_when_remote_advances(repos, home):
    _, clone, project, wt = setup(repos, home)
    git(clone, "commit", "--allow-empty", "-m", "more")
    git(clone, "push", "origin", "feature/x")
    again = wtm.ensure_worktree(project, mr(), home)
    assert git(again, "rev-parse", "HEAD") == git(clone, "rev-parse", "HEAD")


def test_ensure_diverged_keeps_head_for_reconciliation(repos, home):
    _, clone, project, wt = setup(repos, home)
    local = _commit_file(wt, "a.txt", "a\n")
    git(clone, "commit", "--allow-empty", "-m", "other")
    git(clone, "push", "origin", "feature/x")
    assert wtm.ensure_worktree(project, mr(), home) == wt  # no exception: stack.reconcile_stack decides
    assert git(wt, "rev-parse", "HEAD") == local
    assert git(wt, "rev-parse", "origin/feature/x") == git(clone, "rev-parse", "HEAD")


def test_ensure_cleans_dirty_tree(repos, home):
    _, _, project, wt = setup(repos, home)
    (wt / "calc.py").write_text("junk\n")
    (wt / "junk.txt").write_text("junk\n")
    wtm.ensure_worktree(project, mr(), home)
    assert git(wt, "status", "--porcelain") == ""


def test_ensure_keeps_unpushed_commit(repos, home):
    _, _, project, wt = setup(repos, home)
    sha = _commit_file(wt, "a.txt", "a\n")
    wtm.ensure_worktree(project, mr(), home)
    assert git(wt, "rev-parse", "HEAD") == sha


def test_ensure_missing_dir_with_unpushed_branch_recreates_at_origin(repos, home):
    import shutil
    _, clone, project, wt = setup(repos, home)
    _commit_file(wt, "a.txt", "a\n")
    shutil.rmtree(wt)
    assert wtm.ensure_worktree(project, mr(), home) == wt
    assert git(wt, "rev-parse", "HEAD") == git(clone, "rev-parse", "origin/feature/x")


def test_ensure_missing_dir_recreates_when_nothing_to_lose(repos, home):
    import shutil
    _, _, project, wt = setup(repos, home)
    shutil.rmtree(wt)
    assert wtm.ensure_worktree(project, mr(), home) == wt and (wt / "calc.py").exists()


def test_worktree_fingerprint_tracks_changes(repos, home):
    _, _, _, wt = setup(repos, home)
    a = wtm.worktree_fingerprint(wt)
    assert a == wtm.worktree_fingerprint(wt)
    (wt / "new.py").write_text("x\n")
    b = wtm.worktree_fingerprint(wt)
    assert b != a
    (wt / "calc.py").write_text("changed\n")
    c = wtm.worktree_fingerprint(wt)
    assert c != b
    (wt / "calc.py").write_text("changed again\n")
    assert wtm.worktree_fingerprint(wt) != c


def test_worktree_fingerprint_covers_untracked_content_and_leaves_index(repos, home):
    _, _, _, wt = setup(repos, home)
    (wt / "new.py").write_text("one\n")
    before_status = git(wt, "status", "--porcelain=v1")
    a = wtm.worktree_fingerprint(wt)
    (wt / "new.py").write_text("two\n")
    assert wtm.worktree_fingerprint(wt) != a
    assert git(wt, "status", "--porcelain=v1") == before_status == "?? new.py"


def test_worktree_fingerprint_fails_closed_on_nested_repo(repos, home):
    _, _, _, wt = setup(repos, home)
    subprocess.run(["git", "init", "-q", "sub"], cwd=wt, check=True)
    (wt / "sub" / "f.txt").write_text("x\n")
    a, b = wtm.worktree_fingerprint(wt), wtm.worktree_fingerprint(wt)
    assert a.startswith("unfingerprintable:") and b.startswith("unfingerprintable:") and a != b


def test_diff_range_is_commit_to_commit(repos, home):
    _, _, _, wt = setup(repos, home)
    base = git(wt, "rev-parse", "HEAD")
    _commit_file(wt, "a.txt", "a\n")
    sha = _commit_file(wt, "b.txt", "b\n")
    (wt / "c.txt").write_text("uncommitted\n")
    _commit_file(wt, "d.txt", "d\n")
    diff = wtm.diff_range(wt, base, sha)
    assert "+a" in diff and "+b" in diff and "uncommitted" not in diff and "+d" not in diff


def test_git_never_runs_hooks_or_fsmonitor(repos, home, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(argv, *a, **kw):
        seen.append(argv)
        return real(argv, *a, **kw)

    _, _, project, wt = setup(repos, home)
    base = git(wt, "rev-parse", "HEAD")
    monkeypatch.setattr(wtm.subprocess, "run", spy)
    shutil.rmtree(wt)
    wt = wtm.ensure_worktree(project, mr(), home)
    _commit_file(wt, "a.txt", "a\n")
    wtm.ensure_worktree(project, mr(), home)
    wtm.diff_since(wt, base)
    wtm.reset_to(wt, base)
    git_calls = [a for a in seen if a[0] == "git"]
    assert git_calls
    for argv in git_calls:
        assert argv[1:5] == ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"], argv


def test_hooks_in_worktree_do_not_run(repos, home):
    _, _, _, wt = setup(repos, home)
    hooks = Path(git(wt, "rev-parse", "--git-common-dir")).resolve() / "hooks"
    if not hooks.is_absolute():
        hooks = wt / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    marker = wt.parent / "hook-ran"
    for name in ("pre-commit", "post-commit", "post-checkout", "post-merge"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {marker}\n")
        (hooks / name).chmod(0o755)
    _commit_file(wt, "a.txt", "a\n")
    assert not marker.exists()


def test_commit_squashes_onto_base(repos, home):
    _, _, _, wt = setup(repos, home)
    base = git(wt, "rev-parse", "HEAD")
    _commit_file(wt, "a.txt", "a\n")  # e.g. a commit the agent made itself
    (wt / "b.txt").write_text("b\n")
    sha = wtm.commit(wt, "item", base)
    assert git(wt, "rev-parse", f"{sha}^") == base
    assert sorted(git(wt, "diff", "--name-only", base, sha).split()) == ["a.txt", "b.txt"]
    assert git(wt, "status", "--porcelain") == ""


def test_commit_with_nothing_to_commit_raises(repos, home):
    import pytest
    _, _, _, wt = setup(repos, home)
    base = git(wt, "rev-parse", "HEAD")
    with pytest.raises(wtm.NothingToCommit):
        wtm.commit(wt, "item", base)
    assert git(wt, "rev-parse", "HEAD") == base


def test_drop_commit_is_gone():
    assert not hasattr(wtm, "drop_commit") and not hasattr(wtm, "WorktreeDiverged")
