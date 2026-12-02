import pytest

from mr_agent.models import Category, Plan, State, ValidationReport
from mr_agent.store import InvalidTransition, Store


@pytest.fixture
def store(home):
    return Store(home / "state.db")


def new_item(store):
    return store.upsert_item(project_id=1, mr_iid=2, discussion_id="d1", last_note_id=10, base_sha="abc")


def test_transition_records_audit(store):
    item = store.transition(new_item(store), State.TRIAGED, "triaged ok")
    assert item.state == State.TRIAGED
    entry = store.audit_log()[-1]
    assert entry["kind"] == "transition"
    assert entry["from"] == "NEW" and entry["to"] == "TRIAGED"
    assert entry["reason"] == "triaged ok"


def test_invalid_transition_raises(store):
    with pytest.raises(InvalidTransition):
        store.transition(new_item(store), State.DELIVERED, "nope")


def test_item_roundtrip_with_plan_and_report(store):
    item = new_item(store)
    item.plan = Plan("code_change", Category.null_check, False, "s", ["a"], ["f.py"], "reply")
    item.report = ValidationReport(True, True, False, False, "resolves", "n", "diff", 3, ["f.py"], [])
    item.category = Category.null_check
    store.save(item)
    again = store.get(item.id)
    assert again == item
    assert store.find(1, 2, "d1") == item


def test_cost_today_sums(store):
    store.add_cost(1.5)
    store.add_cost(2.0)
    assert store.cost_today() == 3.5


def test_flags_and_count_events(store):
    assert store.get_flag("x") is None
    store.set_flag("x", "1")
    assert store.get_flag("x") == "1"
    store.audit("push", {})
    assert store.count_events("push", 3600) == 1
    assert store.count_events("reply", 3600) == 0


def test_list_filters_by_state(store):
    item = new_item(store)
    store.transition(item, State.TRIAGED, "r")
    assert store.list({State.NEW}) == []
    assert len(store.list({State.TRIAGED})) == 1
    assert len(store.list()) == 1


def test_transition_is_atomic(store, monkeypatch):
    item = new_item(store)

    def boom(*a, **k):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(store, "_audit_sql", boom)
    with pytest.raises(RuntimeError):
        store.transition(item, State.TRIAGED, "r")
    assert item.state == State.NEW
    assert store.get(item.id).state == State.NEW
    assert store.audit_log() == []


def test_audit_is_append_only(store):
    import sqlite3
    store.audit("x", {})
    with pytest.raises(sqlite3.DatabaseError):
        store.conn.execute("UPDATE audit SET kind='y'")
    with pytest.raises(sqlite3.DatabaseError):
        store.conn.execute("DELETE FROM audit")


def test_upsert_idempotent_vs_new_round(store):
    a = new_item(store)
    assert store.upsert_item(1, 2, "d1", 10, "abc").id == a.id
    b = store.upsert_item(1, 2, "d1", 11, "def")
    assert b.id != a.id and b.state == State.NEW and b.base_sha == "def"
    assert store.find(1, 2, "d1").id == b.id


def test_terminal_state_has_no_exits(store):
    item = store.transition(new_item(store), State.SKIPPED, "r")
    for s in State:
        with pytest.raises(InvalidTransition):
            store.transition(item, s, "r")


def test_count_events_respects_since(store):
    store.audit("push", {})
    store.conn.execute("DROP TRIGGER audit_no_update")
    store.conn.execute("UPDATE audit SET ts = ts - 7200")
    assert store.count_events("push", 3600) == 0
    assert store.count_events("push", 10800) == 1


def test_approved_sha_roundtrip(store):
    item = new_item(store)
    item.approved_sha = "deadbeef"
    store.save(item)
    assert store.get(item.id).approved_sha == "deadbeef"


def test_migrates_old_schema_without_approved_sha(home):
    import sqlite3
    path = home / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,"
              " mr_iid INTEGER NOT NULL, discussion_id TEXT NOT NULL, last_note_id INTEGER NOT NULL,"
              " state TEXT NOT NULL, plan TEXT, report TEXT, decision TEXT, attempts INTEGER NOT NULL DEFAULT 0,"
              " commit_sha TEXT, diff_hash TEXT, reply_hash TEXT, reply_text TEXT, guidance TEXT,"
              " base_sha TEXT NOT NULL DEFAULT '', category TEXT)")
    c.execute("INSERT INTO items (project_id, mr_iid, discussion_id, last_note_id, state) VALUES (1,2,'d',3,'NEW')")
    c.commit()
    c.close()
    assert Store(path).get(1).approved_sha is None


# --- evidence (UI verifier) ---

SHA = "a" * 40


def test_evidence_start_finish_roundtrip(store):
    eid = store.evidence_start(item_id=3, tip_sha=SHA, platform="ios", pid=4242, now=1000.0)
    [row] = store.evidence_for_item(3)
    assert (row.id, row.status, row.pid, row.tip_sha, row.platform, row.started_at) == (eid, "running", 4242, SHA, "ios", 1000.0)
    store.evidence_finish(eid, "ok", "/tmp/ev/3", "reached the badge", ["inspect_screen", "run"])
    [row] = store.evidence_for_item(3)
    assert (row.status, row.dir, row.summary, row.steps) == ("ok", "/tmp/ev/3", "reached the badge", ["inspect_screen", "run"])


def test_evidence_for_item_is_newest_first_and_scoped(store):
    a = store.evidence_start(1, SHA, "ios", 1, 1.0)
    b = store.evidence_start(1, "b" * 40, "ios", 1, 2.0)
    store.evidence_start(2, SHA, "ios", 1, 3.0)
    assert [e.id for e in store.evidence_for_item(1)] == [b, a]


def test_evidence_running_lists_only_running_rows(store):
    a = store.evidence_start(1, SHA, "ios", 11, 1.0)
    b = store.evidence_start(2, SHA, "ios", 12, 2.0)
    store.evidence_finish(b, "ok", "", "", [])
    assert [e.id for e in store.evidence_running()] == [a]


def test_evidence_reap_marks_dead_running_rows_only(store):
    dead = store.evidence_start(1, SHA, "ios", 111, 1.0)
    alive = store.evidence_start(2, SHA, "ios", 222, 2.0)
    assert store.evidence_reap(lambda pid: pid == 222) == [dead]
    [row] = store.evidence_for_item(1)
    assert (row.status, row.summary) == ("error", "interrupted")
    assert store.evidence_for_item(2)[0].status == "running" and alive


def test_evidence_dirs_and_forget(store):
    a = store.evidence_start(1, SHA, "ios", 1, 1.0)
    store.evidence_finish(a, "ok", "/tmp/ev/1", "", [])
    b = store.evidence_start(2, SHA, "ios", 1, 2.0)
    store.evidence_finish(b, "ok", "/tmp/ev/2", "", [])
    assert store.evidence_dirs_for_items([1]) == ["/tmp/ev/1"]
    store.evidence_forget([1])
    assert store.evidence_for_item(1) == [] and len(store.evidence_for_item(2)) == 1


def test_evidence_item_ids_lists_every_item_with_evidence(store):
    store.evidence_start(5, SHA, "ios", 1, 1.0)
    store.evidence_start(5, "b" * 40, "ios", 1, 2.0)
    store.evidence_start(9, SHA, "ios", 1, 3.0)
    assert sorted(store.evidence_item_ids()) == [5, 9]


def test_evidence_reap_also_reaps_rows_older_than_max_age(store):
    old = store.evidence_start(1, SHA, "ios", 111, 1000.0)
    fresh = store.evidence_start(2, SHA, "ios", 222, 4000.0)
    # both pids look alive (a recycled pid after a reboot), but one row is far older than any run can last
    assert store.evidence_reap(lambda pid: True, now=5000.0, max_age_s=2000.0) == [old]
    assert store.evidence_for_item(2)[0].status == "running" and fresh


def test_evidence_claim_reaps_the_dead_and_claims_for_every_item(store):
    store.evidence_start(9, SHA, "ios", 111, 1.0)
    ids = store.evidence_claim([1, 2], SHA, "ios", 4242, 10.0, is_alive=lambda pid: False)
    assert ids is not None and len(ids) == 2
    assert [store.evidence_for_item(i)[0].status for i in (1, 2)] == ["running", "running"]
    assert store.evidence_for_item(9)[0].status == "error"


def test_evidence_claim_refuses_while_a_live_one_runs(store):
    assert store.evidence_claim([1], SHA, "ios", 1, 10.0, is_alive=lambda pid: True) is not None
    assert store.evidence_claim([2], SHA, "ios", 2, 11.0, is_alive=lambda pid: True) is None
    assert store.evidence_for_item(2) == []


def test_evidence_claim_is_exclusive_across_connections(home):
    import threading
    path = home / "race.db"
    Store(path)  # create the schema once
    results, barrier = [], threading.Barrier(4)

    def worker(n):
        s = Store(path)  # one connection per thread
        barrier.wait()
        results.append(s.evidence_claim([n], SHA, "ios", n, 10.0, is_alive=lambda pid: True))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(1, 5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(r is not None for r in results) == 1


# --- agent call log ---

def test_record_call_and_read_back(store):
    store.record_call(item_id=4, project_id=1, mr_iid=7, role="plan", model="m", usd=0.5, ok=True, now=100.0)
    store.record_call(item_id=None, project_id=None, mr_iid=None, role="implement", model="h", usd=5.0, ok=False, now=200.0)
    rows = store.calls_since(0)
    assert [(r["role"], r["model"], r["usd"], r["ok"], r["item_id"]) for r in rows] == [
        ("plan", "m", 0.5, True, 4), ("implement", "h", 5.0, False, None)]


def test_calls_since_filters_by_time(store):
    store.record_call(1, 1, 7, "plan", "m", 0.1, True, now=100.0)
    store.record_call(1, 1, 7, "plan", "m", 0.2, True, now=500.0)
    assert [r["usd"] for r in store.calls_since(300.0)] == [0.2]


# --- tokens ---

def test_add_usage_accumulates_per_day(store):
    store.add_usage(100)
    store.add_usage(50)
    assert store.tokens_today() == 150


def test_tokens_today_is_zero_without_rows(store):
    assert store.tokens_today() == 0


def test_add_usage_with_a_negative_amount_refunds(store):
    store.add_usage(1000)
    store.add_usage(-400)
    assert store.tokens_today() == 600


def test_add_usage_for_an_explicit_day_does_not_touch_today(store):
    store.add_usage(-300, day="2020-01-01")
    store.add_usage(7)
    assert store.tokens_today() == 7
    assert store.conn.execute("SELECT tokens FROM usage WHERE day='2020-01-01'").fetchone()[0] == -300


def test_today_is_the_iso_date(store):
    from datetime import date
    assert store.today() == date.today().isoformat()


def test_record_call_stores_tokens_and_defaults_to_zero(store):
    store.record_call(1, 1, 7, "plan", "m", 0.1, True, now=10.0, tokens=1234)
    store.record_call(1, 1, 7, "plan", "m", 0.1, True, now=11.0)
    assert [c["tokens"] for c in store.calls_since(0)] == [1234, 0]


def test_an_old_database_without_the_tokens_column_is_migrated(tmp_path):
    import sqlite3

    from mr_agent.store import Store
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE agent_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, item_id INTEGER, "
                 "project_id INTEGER, mr_iid INTEGER, role TEXT NOT NULL, model TEXT NOT NULL, usd REAL NOT NULL, ok INTEGER NOT NULL)")
    conn.execute("INSERT INTO agent_calls (ts, role, model, usd, ok) VALUES (1.0, 'plan', 'm', 0.5, 1)")
    conn.commit()
    conn.close()
    rows = Store(path).calls_since(0)
    assert rows[0]["tokens"] == 0 and rows[0]["usd"] == 0.5
