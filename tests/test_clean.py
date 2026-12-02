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
