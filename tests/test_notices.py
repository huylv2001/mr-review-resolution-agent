import pytest
from conftest import CODE_PLAN, TOKEN, FakeRunner

from mr_agent.config import Limits
from mr_agent.guards.diff_checks import SIGNATURE, reply_violations
from mr_agent.notices import notice_text
from mr_agent.store import Store

TEXT = "Skipped: not now." + SIGNATURE


@pytest.fixture
def store(home):
    return Store(home / "state.db")


# --- the table ---

def test_notice_add_is_unique_per_discussion_kind_and_reference(store):
    assert store.notice_add(1, 7, "d1", "filtered", 5, TEXT, True) is True
    assert store.notice_add(1, 7, "d1", "filtered", 5, TEXT, True) is False  # queued once
    assert store.notice_add(1, 7, "d1", "filtered", 6, TEXT, True) is True   # another note
    assert store.notice_add(1, 7, "d1", "skipped", 5, TEXT, True) is True    # another kind
    assert store.notice_add(1, 8, "d1", "filtered", 5, TEXT, True) is True   # another MR
    assert len(store.notices_list()) == 4


def test_pending_notices_are_scoped_to_the_mr_and_status(store):
    store.notice_add(1, 7, "d1", "skipped", 1, TEXT, True)
    store.notice_add(1, 8, "d2", "skipped", 2, TEXT, False)
    [n] = store.notices_pending(1, 7)
    assert (n["discussion_id"], n["kind"], n["ref"], n["text"], n["resolve"], n["status"], n["attempts"]) == (
        "d1", "skipped", 1, TEXT, True, "pending", 0)
    store.notice_finish(n["id"], "posted")
    assert store.notices_pending(1, 7) == [] and store.notices_list()[0]["status"] == "posted"


def test_notice_attempt_counts(store):
    store.notice_add(1, 7, "d1", "skipped", 1, TEXT, True)
    nid = store.notices_pending(1, 7)[0]["id"]
    assert [store.notice_attempt(nid), store.notice_attempt(nid)] == [1, 2]


# --- the texts ---

@pytest.mark.parametrize("kind,detail", [("filtered", "skip_patterns matched '· low\\\\]'"), ("filtered", "author bot is ignored"),
                                         ("skipped", ""), ("skipped", "needs a product decision"),
                                         ("rejected", ""), ("rejected", "conflicts with an earlier decision"),
                                         ("escalated", "")])
def test_notice_texts_are_signed_and_pass_the_reply_checks(kind, detail):
    text = notice_text(kind, detail)
    assert text.endswith(SIGNATURE) and reply_violations(text) == []
    assert "Nothing was changed" in text or "nothing was changed" in text or "waiting" in text


def test_notice_text_carries_the_users_reason_and_the_rule():
    assert "needs a product decision" in notice_text("skipped", "needs a product decision")
    assert "needs a product decision" in notice_text("rejected", "needs a product decision")
    assert "author bot is ignored" in notice_text("filtered", "author bot is ignored")


def test_unknown_kind_is_an_error():
    with pytest.raises(ValueError):
        notice_text("dream", "")


# --- delivery in a pass ---

def calls(o, verb):
    return [c for c in o.gl.calls if c[0] == verb]


def queue(o, kind="skipped", resolve=True, text=TEXT, ref=1, discussion="d1"):
    o.store.notice_add(1, 7, discussion, kind, ref, text, resolve)


@pytest.fixture
def on(make_orch):
    return make_orch(skip_notices=True)


def test_a_pending_notice_is_posted_once_and_resolves_the_thread(on):
    queue(on)
    on.run_once()
    assert [c[1:4] + (c[4],) for c in calls(on, "reply")] == [(1, 7, "d1", TEXT)]
    assert [c[1:4] for c in calls(on, "resolve")] == [(1, 7, "d1")]
    assert on.store.notices_list()[0]["status"] == "posted"
    assert any(e["kind"] == "reply" and e.get("notice") for e in on.store.audit_log())
    on.run_once()
    assert len(calls(on, "reply")) == 1 and len(calls(on, "resolve")) == 1


def test_an_escalation_notice_replies_but_does_not_resolve(on):
    queue(on, kind="escalated", resolve=False)
    on.run_once()
    assert len(calls(on, "reply")) == 1 and calls(on, "resolve") == []


def test_nothing_is_posted_when_notices_are_off(make_orch):
    o = make_orch()  # skip_notices defaults to False
    queue(o)
    o.run_once()
    assert o.gl.calls == [] and o.store.notices_list()[0]["status"] == "pending"


def test_nothing_is_posted_while_paused(on):
    queue(on)
    on.store.set_flag("paused", "user")
    on.run_once()
    assert on.gl.calls == [] and on.store.notices_list()[0]["status"] == "pending"


def test_a_thread_that_is_already_resolved_is_moot(on):
    on.gl._discussions[0].resolved = True
    queue(on)
    on.run_once()
    assert on.gl.calls == [] and on.store.notices_list()[0]["status"] == "moot"


def test_a_thread_that_is_gone_is_moot(on):
    queue(on, discussion="no-such-thread")
    on.run_once()
    assert calls(on, "reply") == [] and on.store.notices_list()[0]["status"] == "moot"


def test_a_notice_already_on_the_thread_is_not_posted_twice(on):
    on.gl.add_note("d1", on.gl.current_user(), TEXT)  # the token's user already wrote exactly this
    queue(on)
    on.run_once()
    assert calls(on, "reply") == [] and len(calls(on, "resolve")) == 1
    assert on.store.notices_list()[0]["status"] == "posted"


def test_the_daily_reply_limit_keeps_it_pending(make_orch):
    o = make_orch(skip_notices=True, limits=Limits(reply_per_day=0))
    queue(o)
    o.run_once()
    assert o.gl.calls == [] and o.store.notices_list()[0]["status"] == "pending"


def test_a_text_with_a_mention_is_blocked_and_reported_once(on):
    queue(on, text="Skipped: ask @bob." + SIGNATURE)
    on.run_once()
    on.run_once()
    row = on.store.notices_list()[0]
    assert row["status"] == "blocked" and "mention" in row["detail"] and on.gl.calls == []
    assert len([n for n in on.notes if "notice" in n.lower() and "blocked" in n.lower()]) == 1


def test_a_text_with_a_secret_is_blocked(on):
    queue(on, text=f"Skipped: token {TOKEN}" + SIGNATURE)
    on.run_once()
    assert on.store.notices_list()[0]["status"] == "blocked" and on.gl.calls == []


def test_a_gitlab_failure_is_retried_three_times_then_given_up_once(on):
    def boom(*a, **k):
        raise RuntimeError("GitLab POST failed: HTTP 500")

    on.gl.reply = boom
    queue(on)
    for _ in range(4):
        on.run_once()
    row = on.store.notices_list()[0]
    assert row["status"] == "failed" and row["attempts"] == 3
    assert len([n for n in on.notes if "could not post" in n]) == 1


def test_a_notice_of_another_mr_waits_for_its_own_mr(on):
    on.store.notice_add(1, 99, "d1", "skipped", 1, TEXT, True)
    on.run_once()
    assert on.gl.calls == [] and on.store.notices_list()[0]["status"] == "pending"


# --- end to end: a filtered comment ---

def test_a_filtered_comment_gets_a_reason_and_the_thread_is_resolved(make_orch):
    o = make_orch(skip_notices=True, ignore_authors=["rev"])
    o.run_once()
    assert o.store.list() == []  # no item, no agent call
    assert o.runner.calls == []
    [reply] = calls(o, "reply")
    assert "author rev is ignored" in reply[4] and reply[4].endswith(SIGNATURE)
    assert len(calls(o, "resolve")) == 1
    o.run_once()
    assert len(calls(o, "reply")) == 1


# --- end to end: an optional suggestion is escalated ---

def test_an_escalated_suggestion_gets_a_waiting_notice_without_resolving(make_orch):
    plan = dict(CODE_PLAN, kind="optional_suggestion", draft_reply="Maybe later.")
    o = make_orch(skip_notices=True, runner=FakeRunner(plans=[plan]))
    o.run_once()
    assert o.item("d1").state.value == "ESCALATED"
    [reply] = calls(o, "reply")
    assert "waiting" in reply[4] and calls(o, "resolve") == []


def test_a_notice_for_an_item_whose_commit_is_already_pushed_does_not_claim_nothing_changed():
    for kind in ("skipped", "rejected"):
        text = notice_text(kind, "", pushed=True)
        assert "already pushed" in text and "Nothing was changed" not in text and text.endswith(SIGNATURE)
        assert reply_violations(text) == []
    assert "Nothing was changed" in notice_text("skipped", "", pushed=False)


def test_agent_skipped_notice_names_the_reason():
    from mr_agent.notices import notice_text
    t = notice_text("agent_skipped", "checked Foo.swift:12, the nil case is already guarded")
    assert "Skipped by mr-agent" in t and "already guarded" in t
