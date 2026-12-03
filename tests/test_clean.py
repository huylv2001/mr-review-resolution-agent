"""Finding and deleting finished worktrees (spec 2026-12-03-clean-worktrees-design.md): ask first, never lose work."""
import json
import subprocess

import pytest
from test_cli import invoke

from mr_agent import clean, config
from mr_agent.config import Config, ProjectConfig
from mr_agent.models import State
from mr_agent.store import Store


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def env(home, repos):
    remote, clone = repos
    cfg = Config(gitlab_url="https://gitlab.example.com")
    cfg.projects[129] = ProjectConfig(local_path=str(clone))
    config.save(cfg)
    return home, clone, Store(home / "state.db"), cfg


def make_wt(home, clone, project=129, iid=597):
    wt = home / "worktrees" / f"{project}-{iid}"
    wt.parent.mkdir(exist_ok=True)
    git(clone, "worktree", "add", "--track", "-B", f"mr-agent/{project}-{iid}", str(wt), "origin/feature/x")
    (wt / "big.bin").write_bytes(b"x" * 5000)   # untracked: only the 'dirty' tests care, so ignore it via .git/info/exclude
    (clone / ".git" / "info").mkdir(exist_ok=True)
    with open(clone / ".git" / "info" / "exclude", "a") as f:
        f.write("big.bin\n")
    return wt


def items(store, iid, *states, project=129):
    for n, s in enumerate(states):
        i = store.upsert_item(project, iid, f"d{iid}-{n}", 100 + n, base_sha="b" * 40)
        i.state = s
        store.save(i)


def cands(env):
    home, clone, store, cfg = env
    return {c.id: c for c in clean.candidates(store, cfg, home)}


def test_a_finished_mr_is_a_candidate_with_size_and_states(env):
    home, clone, store, cfg = env
    make_wt(home, clone)
    items(store, 597, State.DONE, State.DONE, State.REJECTED)
    c = cands(env)["129-597"]
    assert c.kind == "finished" and c.safe and c.reason == "" and c.bytes >= 5000
    assert c.states == {"DONE": 2, "REJECTED": 1} and (c.project_id, c.mr_iid) == (129, 597)


@pytest.mark.parametrize("active", [State.AWAITING_APPROVAL, State.DELIVERED, State.AWAITING_CI, State.NEW])
def test_an_mr_with_any_non_terminal_item_is_never_a_candidate(env, active):
    home, clone, store, cfg = env
    make_wt(home, clone)
    items(store, 597, State.DONE, active)
    assert cands(env) == {}


def test_an_orphan_is_listed_as_orphan(env):
    home, clone, store, cfg = env
    make_wt(home, clone, iid=601)
    assert cands(env)["129-601"].kind == "orphan"


def test_uncommitted_changes_and_unpushed_commits_make_it_unsafe(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    (wt / "new.txt").write_text("work")
    c = cands(env)["129-597"]
    assert not c.safe and "uncommitted" in c.reason
    git(wt, "add", "-A"); git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "local only")
    c = cands(env)["129-597"]
    assert not c.safe and "not on any remote" in c.reason


def test_an_unconfigured_project_is_listed_but_unsafe(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone, project=130, iid=5)
    items(store, 5, State.DONE, project=130)
    c = cands(env)["130-5"]
    assert not c.safe and "not configured" in c.reason


def test_odd_directories_and_symlinks_are_ignored(env, tmp_path):
    home, clone, store, cfg = env
    (home / "worktrees").mkdir()
    (home / "worktrees" / "notes").mkdir()
    (home / "worktrees" / "129-1").mkdir()          # not a worktree: no .git
    outside = tmp_path / "outside"; outside.mkdir()
    (home / "worktrees" / "129-2").symlink_to(outside)
    assert cands(env) == {}
    with pytest.raises(clean.CleanRefused):
        clean.delete(store, cfg, home, "129-2")
    assert outside.exists()


def test_a_detached_head_with_unpushed_work_on_the_branch_is_unsafe(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    (wt / "n.txt").write_text("x")
    git(wt, "add", "-A"); git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "unpushed on the branch")
    git(wt, "checkout", "-q", "--detach", "origin/feature/x")     # HEAD looks pushed, the branch is not
    c = cands(env)["129-597"]
    assert not c.safe and "mr-agent/129-597" in c.reason


def test_untracked_files_are_seen_even_when_git_is_configured_to_hide_them(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    git(wt, "config", "status.showUntrackedFiles", "no")
    (wt / "precious.txt").write_text("only copy")
    assert not cands(env)["129-597"].safe


def test_unicode_digits_are_not_a_worktree_id(env):
    home, clone, store, cfg = env
    with pytest.raises(clean.CleanRefused):
        clean.delete(store, cfg, home, "１２９-５９７")


def test_commits_pushed_by_url_count_only_after_a_fetch(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    (wt / "n.txt").write_text("x")
    git(wt, "add", "-A"); git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pushed by url")
    git(wt, "push", "-q", git(clone, "remote", "get-url", "origin").strip(), "HEAD:feature/x")   # tracking ref not updated
    assert not cands(env)["129-597"].safe
    home_, clone_, store_, cfg_ = env
    c = {c.id: c for c in clean.candidates(store_, cfg_, home_, fetch=True)}["129-597"]
    assert c.safe


def test_delete_removes_the_worktree_and_its_branch(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    clean.delete(store, cfg, home, "129-597")
    assert not wt.exists() and "mr-agent/129-597" not in git(clone, "branch", "--list")
    assert "129-597" not in git(clone, "worktree", "list")


@pytest.mark.parametrize("cid", ["../x", "129-597/..", "abc", "129-999", ""])
def test_delete_refuses_bad_ids(env, cid):
    home, clone, store, cfg = env
    with pytest.raises(clean.CleanRefused):
        clean.delete(store, cfg, home, cid)


def test_delete_rechecks_state_and_safety_at_delete_time(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    assert "129-597" in cands(env)
    i = store.list()[0]
    i.state = State.AWAITING_APPROVAL            # became active again after the scan
    store.save(i)
    with pytest.raises(clean.CleanRefused):
        clean.delete(store, cfg, home, "129-597")
    i.state = State.DONE; store.save(i)
    (wt / "w.txt").write_text("x")
    with pytest.raises(clean.CleanRefused) as e:
        clean.delete(store, cfg, home, "129-597")
    assert "uncommitted" in str(e.value) and wt.exists()


# --- CLI ---

def test_clean_json_lists_and_never_deletes(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    d = json.loads(invoke("clean", "--json").stdout)
    assert [c["id"] for c in d["candidates"]] == ["129-597"] and d["candidates"][0]["safe"] is True
    assert set(d["candidates"][0]) == {"id", "project_id", "mr_iid", "kind", "bytes", "states", "safe", "reason", "path"}
    assert wt.exists()


def test_clean_asks_per_worktree_and_deletes_only_on_yes(env):
    home, clone, store, cfg = env
    a, b = make_wt(home, clone, iid=597), make_wt(home, clone, iid=601)
    items(store, 597, State.DONE); items(store, 601, State.SKIPPED)
    r = invoke("clean", input="y\nn\n")
    assert r.exit_code == 0, r.output
    assert not a.exists() and b.exists()


def test_clean_with_nothing_to_do(env):
    assert "Nothing to clean" in invoke("clean").output


def test_clean_yes_deletes_the_named_ids_and_refuses_unsafe_ones(env):
    home, clone, store, cfg = env
    a, b = make_wt(home, clone, iid=597), make_wt(home, clone, iid=601)
    items(store, 597, State.DONE); items(store, 601, State.DONE)
    (b / "w.txt").write_text("x")
    r = invoke("clean", "--yes", "129-597", "129-601")
    assert r.exit_code == 1 and not a.exists() and b.exists() and "uncommitted" in r.stderr
    assert invoke("clean", "--yes").exit_code == 1      # --yes never means "everything"


# --- announcing ---

def finished(orch, iid):
    wt = orch.home / "worktrees" / f"1-{iid}"
    wt.parent.mkdir(exist_ok=True)
    git(orch.clone, "worktree", "add", "--track", "-B", f"mr-agent/1-{iid}", str(wt), "origin/feature/x")
    items(orch.store, iid, State.DONE, project=1)
    return wt


def cleanup_notes(orch):
    return [n for n in orch.notes if "can be deleted" in n]


def test_announces_once_per_change(orch):
    from mr_agent.scheduler import announce_cleanup
    finished(orch, 597)
    announce_cleanup(orch.ctx, min_interval=0); announce_cleanup(orch.ctx, min_interval=0)
    assert len(cleanup_notes(orch)) == 1 and "1 finished" in cleanup_notes(orch)[0] and "mr-agent clean" in cleanup_notes(orch)[0]
    finished(orch, 601)
    announce_cleanup(orch.ctx, min_interval=0)
    assert len(cleanup_notes(orch)) == 2 and "2 finished" in cleanup_notes(orch)[1]


def test_a_shrinking_set_is_silent_and_an_empty_set_resets(orch):
    from mr_agent.scheduler import announce_cleanup
    finished(orch, 597); finished(orch, 601)
    announce_cleanup(orch.ctx, min_interval=0)
    clean.delete(orch.store, orch.cfg, orch.home, "1-597")
    announce_cleanup(orch.ctx, min_interval=0)
    assert len(cleanup_notes(orch)) == 1            # one fewer is not news
    clean.delete(orch.store, orch.cfg, orch.home, "1-601")
    announce_cleanup(orch.ctx)                       # empty: resets
    finished(orch, 597)
    announce_cleanup(orch.ctx, min_interval=0)
    assert len(cleanup_notes(orch)) == 2            # the same id is news again


def test_unsafe_candidates_are_not_announced(orch):
    from mr_agent.scheduler import announce_cleanup
    wt = finished(orch, 597)
    (wt / "w.txt").write_text("x")
    announce_cleanup(orch.ctx, min_interval=0)
    assert cleanup_notes(orch) == []


def test_a_failure_while_announcing_never_stops_the_pass(orch, monkeypatch):
    from mr_agent.scheduler import announce_cleanup
    monkeypatch.setattr(clean, "candidates", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    announce_cleanup(orch.ctx)
    assert any(e["kind"] == "error" for e in orch.store.audit_log())


def test_a_normal_pass_announces(orch):
    finished(orch, 597)
    orch.run_once()
    assert len(cleanup_notes(orch)) == 1


def test_json_with_yes_is_refused_and_deletes_nothing(env):
    home, clone, store, cfg = env
    wt = make_wt(home, clone)
    items(store, 597, State.DONE)
    r = invoke("clean", "--json", "--yes", "129-597")
    assert r.exit_code == 1 and wt.exists()


def test_a_git_failure_on_one_id_does_not_stop_the_others(env, monkeypatch):
    home, clone, store, cfg = env
    a, b = make_wt(home, clone, iid=597), make_wt(home, clone, iid=601)
    items(store, 597, State.DONE); items(store, 601, State.DONE)
    real = clean.delete

    def flaky(store_, cfg_, home_, cid, **kw):
        if cid == "129-597":
            raise subprocess.CalledProcessError(1, "git", stderr="locked")
        return real(store_, cfg_, home_, cid, **kw)
    monkeypatch.setattr(clean, "delete", flaky)
    r = invoke("clean", "--yes", "129-597", "129-601")
    assert r.exit_code == 1 and a.exists() and not b.exists() and "129-597" in r.stderr


def test_announcing_is_throttled_and_a_failed_notify_is_retried(orch):
    from mr_agent.scheduler import announce_cleanup
    finished(orch, 597)
    announce_cleanup(orch.ctx)                        # default interval: scanned now
    finished(orch, 601)
    announce_cleanup(orch.ctx)                        # too soon: not scanned again
    assert len(cleanup_notes(orch)) == 1
    announce_cleanup(orch.ctx, min_interval=0)
    assert len(cleanup_notes(orch)) == 2


def test_a_notify_that_raises_leaves_the_set_unannounced(orch):
    from mr_agent.scheduler import announce_cleanup
    finished(orch, 597)
    ok_notify = orch.ctx.notify
    orch.ctx.notify = lambda m: (_ for _ in ()).throw(RuntimeError("no banner"))
    announce_cleanup(orch.ctx, min_interval=0)
    orch.ctx.notify = ok_notify
    announce_cleanup(orch.ctx, min_interval=0)
    assert len(cleanup_notes(orch)) == 1


# --- the UI verifier's leftovers ---

SHA = "a" * 40


def test_a_leftover_build_copy_is_listed_and_removed_with_its_worktree_registration(env, monkeypatch):
    home, clone, store, cfg = env
    monkeypatch.setattr(clean, "_verifier_busy", lambda s: "")
    copy = home / "ui-build" / "129" / "ios" / SHA
    git(clone, "worktree", "add", "--detach", str(copy), "HEAD")
    c = next(c for c in clean.candidates(store, cfg, home) if c.kind == "build_copy")
    assert c.id == f"copy:129/ios/{SHA}" and c.safe
    clean.delete(store, cfg, home, c.id)
    assert not copy.exists() and str(copy) not in git(clone, "worktree", "list")


def test_the_build_cache_keeps_the_fetched_packages_and_drops_the_rest(env, monkeypatch):
    home, clone, store, cfg = env
    monkeypatch.setattr(clean, "_verifier_busy", lambda s: "")
    cache = home / "ui-build-cache" / "129"
    for sub in ("SourcePackages/checkouts/x", "Build/Products", "ModuleCache.noindex"):
        (cache / sub).mkdir(parents=True)
        (cache / sub / "f.bin").write_bytes(b"x" * 8192)
    c = next(c for c in clean.candidates(store, cfg, home) if c.kind == "build_cache")
    assert c.id == "cache:129" and c.safe and c.bytes >= 16384          # only the part that rebuilds is counted
    clean.delete(store, cfg, home, "cache:129")
    assert (cache / "SourcePackages/checkouts/x/f.bin").exists()
    assert not (cache / "Build").exists() and not (cache / "ModuleCache.noindex").exists()
    assert not any(c.kind == "build_cache" for c in clean.candidates(store, cfg, home))


def test_nothing_of_the_verifier_is_touched_while_it_runs(env, monkeypatch):
    home, clone, store, cfg = env
    (home / "ui-build-cache" / "129" / "Build").mkdir(parents=True)
    ((home / "ui-build-cache" / "129" / "Build") / "f").write_bytes(b"x" * 4096)
    monkeypatch.setattr(clean, "_verifier_busy", lambda s: "a UI verification is running")
    c = next(c for c in clean.candidates(store, cfg, home) if c.kind == "build_cache")
    assert not c.safe and "running" in c.reason
    with pytest.raises(clean.CleanRefused, match="running"):
        clean.delete(store, cfg, home, "cache:129")
    assert (home / "ui-build-cache" / "129" / "Build" / "f").exists()


def test_a_link_inside_the_cache_is_never_followed(env, monkeypatch, tmp_path):
    home, clone, store, cfg = env
    monkeypatch.setattr(clean, "_verifier_busy", lambda s: "")
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    cache = home / "ui-build-cache" / "129"
    (cache / "Build").mkdir(parents=True)
    (cache / "Build" / "f").write_bytes(b"x" * 4096)
    (cache / "Index.noindex").symlink_to(outside)
    clean.delete(store, cfg, home, "cache:129")
    assert (outside / "keep.txt").read_text() == "keep"
