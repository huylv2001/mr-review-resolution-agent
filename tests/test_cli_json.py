"""The JSON contract the Mac app reads (spec 2026-12-03-mac-app-design.md). Adding fields is fine; these pin the shape."""
import json

from test_cli import invoke, new_item

from mr_agent.models import Category, Decision, State, ValidationReport
from mr_agent.store import Store

QUEUE_KEYS = {"id", "project_id", "mr_iid", "state", "category", "ui_change", "reason"}
SHOW_KEYS = {"id", "project_id", "mr_iid", "discussion_id", "state", "ui_change", "comment", "plan", "checks",
             "reviewer", "violations", "diff", "policy", "draft_reply", "last_reason", "evidence",
             "missing_evidence", "commit", "actions", "regression_test"}


def j(*args):
    r = invoke(*args)
    assert r.exit_code == 0, r.output
    return json.loads(r.stdout)


def code_item(home, **kw):
    store, item = new_item(home, kind="code_change", category=Category.null_check, **kw)
    item.report = ValidationReport(True, True, False, False, "resolves", "REVIEWER-OK", "DIFF-TEXT", 3, ["a.py"], ["V-X"])
    item.decision = Decision("require_approval", ["POLICY-R"], ui_change=True)
    item.comment_text, item.comment_author = "Fix the null check", "rev"
    store.save(item)
    return store, item


def test_queue_json_lists_waiting_items_and_paused_flag(home):
    store, item = code_item(home)
    new_item(home, discussion="d10", state=State.NEW)
    new_item(home, discussion="d11", state=State.ESCALATED)
    store.set_flag("paused", "limit:tokens_per_day")
    d = j("queue", "--json")
    assert d["paused"] == "limit:tokens_per_day"
    assert [i["state"] for i in d["items"]] == ["AWAITING_APPROVAL", "ESCALATED"]
    first = d["items"][0]
    assert set(first) == QUEUE_KEYS and first["ui_change"] is True and first["category"] == "null_check"
    assert d["items"][1]["ui_change"] is False


def test_queue_json_is_valid_json_with_no_items(home):
    assert j("queue", "--json") == {"paused": "", "items": []}


def test_show_json_has_every_contract_field(home):
    _, item = code_item(home)
    d = j("show", str(item.id), "--json")
    assert set(d) == SHOW_KEYS
    assert d["comment"] == {"author": "rev", "text": "Fix the null check"}
    assert d["plan"]["kind"] == "code_change" and d["plan"]["files"] == ["a.py"]
    assert d["reviewer"] == {"verdict": "resolves", "notes": "REVIEWER-OK"} and d["violations"] == ["V-X"]
    assert d["diff"] == "DIFF-TEXT" and d["policy"] == {"action": "require_approval", "reasons": ["POLICY-R"]}
    assert d["draft_reply"].startswith("Because it is shared.") and d["checks"].startswith("Checks: build ok")
    assert d["ui_change"] is True and d["evidence"] == [] and d["missing_evidence"] == [] and d["commit"] is None


def test_show_json_without_plan_or_report_has_nulls_not_missing_keys(home):
    store = Store(home / "state.db")
    item = store.upsert_item(1, 7, "d1", 100, base_sha="b" * 40)
    d = j("show", str(item.id), "--json")
    assert set(d) == SHOW_KEYS
    for k in ("comment", "plan", "checks", "reviewer", "diff", "policy", "draft_reply", "commit"):
        assert d[k] is None, k
    assert d["violations"] == [] and d["actions"] == ["skip", "retry"]


def test_show_json_sanitises_the_comment(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value-123456")
    store, item = code_item(home)
    item.comment_text = "Fix\x1b[2J\x1b]0;pwned\x07 this\x00 sk-ant-secret-value-123456"
    item.comment_author = "rev\x1b[31m"
    store.save(item)
    raw = invoke("show", str(item.id), "--json").stdout
    d = json.loads(raw)
    assert d["comment"]["author"] == "rev" and "pwned" not in raw and "sk-ant-secret-value-123456" not in raw
    assert not any(c in raw for c in "\x1b\x07\x00")


def test_show_json_evidence_lists_absolute_image_paths(home):
    store, item = code_item(home)
    d = home / "evidence" / "ev1"
    d.mkdir(parents=True)
    (d / "a.png").write_bytes(b"x")
    e = store.evidence_start(item.id, "t" * 40, "ios", 1, 1.0)
    store.evidence_finish(e, "ok", str(d), "looks right", [])
    out = j("show", str(item.id), "--json")["evidence"]
    assert len(out) == 1 and out[0]["platform"] == "ios" and out[0]["status"] == "ok"
    assert out[0]["images"] == [str(d / "a.png")] and out[0]["dir"] == str(d) and out[0]["summary"] == "looks right"


def test_show_json_actions_follow_the_state(home):
    _, code = code_item(home)
    assert j("show", str(code.id), "--json")["actions"] == ["approve", "reject", "skip", "retry", "ui_verify"]
    _, reply = new_item(home, discussion="d2")  # a question: no ui_verify
    assert j("show", str(reply.id), "--json")["actions"] == ["approve", "reject", "skip", "retry"]
    _, esc = new_item(home, discussion="d3", state=State.ESCALATED, kind="optional_suggestion")
    assert j("show", str(esc.id), "--json")["actions"] == ["skip", "implement", "retry"]
    _, done = new_item(home, discussion="d4", state=State.DONE)
    assert j("show", str(done.id), "--json")["actions"] == []


def test_show_json_of_an_unknown_item_fails_with_nothing_on_stdout(home):
    r = invoke("show", "99", "--json")
    assert r.exit_code == 1 and r.stdout.strip() == "" and "No item 99" in r.stderr


# --- status / start / stop / approve --reply-file ---

def test_status_json_reports_agent_pause_tokens_and_recent_activity(home, monkeypatch):
    from mr_agent import agent_proc
    store, item = code_item(home)
    store.transition(item, State.ESCALATED, "needs a human")
    store.add_usage(1234, store.today())
    store.set_flag("paused", "user")
    d = j("status", "--json")
    assert set(d) == {"running", "pid", "paused", "tokens_today", "tokens_per_day", "recent"}
    assert d["running"] is False and d["pid"] is None and d["paused"] == "user" and d["tokens_today"] == 1234
    assert d["tokens_per_day"] == 0  # no config in this home
    assert d["recent"][0]["item"] == item.id and d["recent"][0]["reason"] == "needs a human"
    monkeypatch.setattr(agent_proc, "is_mr_agent", lambda pid: True)
    agent_proc.write_pid(home, 4242)
    d = j("status", "--json")
    assert d["running"] is True and d["pid"] == 4242


def test_start_and_stop_commands(home, monkeypatch):
    from mr_agent import agent_proc
    monkeypatch.setattr(agent_proc, "start", lambda h, **kw: 555)
    assert "555" in invoke("start").output
    monkeypatch.setattr(agent_proc, "stop", lambda h, **kw: False)
    r = invoke("stop")
    assert r.exit_code == 0 and "not running" in r.output.lower()
    monkeypatch.setattr(agent_proc, "stop", lambda h, **kw: True)
    assert "stop" in invoke("stop").output.lower()

    def boom(h, **kw):
        raise agent_proc.AlreadyRunning(9)
    monkeypatch.setattr(agent_proc, "start", boom)
    r = invoke("start")
    assert r.exit_code == 1 and "already running" in r.stderr.lower()
