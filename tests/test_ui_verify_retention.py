import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_ui_verify_runner import Env

from mr_agent import config
from mr_agent.models import State
from mr_agent.store import Store
from mr_agent.ui_verify.retention import forget_mr, purge_expired
from mr_agent.ui_verify.spawn import SPAWN_COOLDOWN_S, maybe_spawn_verify

DAY = 86400


@pytest.fixture
def store(home):
    return Store(home / "state.db")


def evidence_for(store, home, item, tip="a" * 40):
    d = home / "evidence" / str(item.id) / tip
    d.mkdir(parents=True)
    (d / "1.png").write_bytes(b"png")
    eid = store.evidence_start(item.id, tip, "ios", 1, 1.0)
    store.evidence_finish(eid, "ok", str(d), "s", [])
    return d


def make_item(store, mr=7, did="d", state=State.AWAITING_APPROVAL):
    it = store.upsert_item(1, mr, did, 1, base_sha="b")
    it.state = state
    store.save(it)
    return it


# --- retention ---

def test_forget_mr_removes_dirs_and_rows_of_that_mr_only(home, store):
    mine, other = make_item(store, 7, "a"), make_item(store, 8, "b")
    d_mine, d_other = evidence_for(store, home, mine), evidence_for(store, home, other)
    assert forget_mr(store, 1, 7) == 1
    assert not d_mine.exists() and store.evidence_for_item(mine.id) == []
    assert d_other.exists() and len(store.evidence_for_item(other.id)) == 1


def test_forget_mr_never_deletes_outside_the_evidence_root(home, store):
    it = make_item(store)
    outside = home / "precious"
    outside.mkdir()
    eid = store.evidence_start(it.id, "a" * 40, "ios", 1, 1.0)
    store.evidence_finish(eid, "ok", str(outside), "s", [])
    forget_mr(store, 1, 7)
    assert outside.exists() and store.evidence_for_item(it.id) == []


def test_purge_expired_removes_old_terminal_items_only(home, store):
    old = make_item(store, 1, "old", State.DONE)
    live = make_item(store, 2, "live", State.AWAITING_APPROVAL)
    dirs = {i.id: evidence_for(store, home, i) for i in (old, live)}
    store.audit("transition", {"item": old.id, "from": "DELIVERED", "to": "DONE", "reason": "delivered"})
    ts = store.audit_log()[-1]["ts"]
    assert purge_expired(store, home, now=ts + 15 * DAY, days=14) == 1
    assert not dirs[old.id].exists() and dirs[live.id].exists()
    assert store.evidence_for_item(old.id) == [] and len(store.evidence_for_item(live.id)) == 1


def test_purge_expired_keeps_recent_terminal_items(home, store):
    it = make_item(store, 1, "x", State.DONE)
    d = evidence_for(store, home, it)
    store.audit("transition", {"item": it.id, "from": "DELIVERED", "to": "DONE", "reason": "delivered"})
    ts = store.audit_log()[-1]["ts"]
    assert purge_expired(store, home, now=ts + 13 * DAY, days=14) == 0 and d.exists()
    assert purge_expired(store, home, now=ts + 15 * DAY, days=14) == 1 and not d.exists()
    assert store.evidence_for_item(it.id) == []


# --- auto spawn ---

class Popen:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return object()


def spawn(env, popen, now=2000.0, **cfg):
    for k, v in cfg.items():
        setattr(env.cfg.projects[1].ui_verify, k, v)
    return maybe_spawn_verify(env.store, env.cfg, 1, 7, popen=popen, now=now, home=env.home)


def test_spawn_only_when_enabled_and_auto(tmp_path):
    env, p = Env(tmp_path, auto=False), Popen()
    assert spawn(env, p) is False and p.calls == []
    assert spawn(env, p, auto=True, enabled=False) is False and p.calls == []
    assert spawn(env, p, auto=True, enabled=True) is True and len(p.calls) == 1


def test_spawn_command_line_and_detachment(tmp_path):
    env, p = Env(tmp_path, auto=True), Popen()
    assert spawn(env, p)
    argv, kw = p.calls[0]
    assert argv == [sys.executable, "-m", "mr_agent", "ui-verify", "7", "--project", "1"]
    assert kw["start_new_session"] is True and kw["stdin"] == subprocess.DEVNULL
    assert Path(kw["stdout"].name) == env.home / "logs" / "ui-verify.log"
    assert [e["kind"] for e in env.store.audit_log()].count("ui_verify_spawned") == 1


def test_spawn_not_while_one_is_running_or_when_paused(tmp_path):
    env, p = Env(tmp_path, auto=True), Popen()
    env.store.set_flag("paused", "user")
    assert spawn(env, p) is False
    env.store.set_flag("paused", "")
    row = env.store.evidence_start(env.items[0].id, env.c1, "ios", __import__("os").getpid(), 1.0)
    assert spawn(env, p) is False and row
    assert p.calls == []


def test_a_dead_running_row_does_not_block_the_spawn(tmp_path):
    env, p = Env(tmp_path, auto=True), Popen()
    env.store.evidence_start(env.items[0].id, env.c1, "ios", 2 ** 22 + 7, 1.0)  # no such pid
    assert spawn(env, p) is True
    assert env.store.evidence_running() == []


def test_spawn_is_rate_limited_per_mr(tmp_path):
    env, p = Env(tmp_path, auto=True), Popen()
    assert spawn(env, p, now=time.time()) is True
    ts = [e["ts"] for e in env.store.audit_log() if e["kind"] == "ui_verify_spawned"][0]
    assert spawn(env, p, now=ts + SPAWN_COOLDOWN_S - 5) is False
    assert spawn(env, p, now=ts + SPAWN_COOLDOWN_S + 5) is True
    assert len(p.calls) == 2


def test_nothing_pending_means_no_spawn(tmp_path):
    env, p = Env(tmp_path, auto=True), Popen()
    for it in env.items:
        eid = env.store.evidence_start(it.id, env.c2, "ios", 1, 1.0)
        env.store.evidence_finish(eid, "ok", "", "s", [])
    assert spawn(env, p) is False and p.calls == []


def test_forget_mr_also_removes_screenshots_that_no_row_names(home, store):
    it = make_item(store)
    d = home / "evidence" / str(it.id) / ("d" * 40)  # an interrupted run: files on disk, row has dir ""
    d.mkdir(parents=True)
    (d / "1.png").write_bytes(b"png")
    eid = store.evidence_start(it.id, "d" * 40, "ios", 1, 1.0)
    store.evidence_finish(eid, "error", "", "timed out", [])
    forget_mr(store, 1, 7)
    assert not d.exists() and not (home / "evidence" / str(it.id)).exists()
