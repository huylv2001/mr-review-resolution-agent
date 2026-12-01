import pytest

from mr_agent.collector import collect
from mr_agent.config import Config, ProjectConfig
from mr_agent.models import State, User
from mr_agent.store import Store

REV = User(2, "rev")
ME = User(1, "me")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


@pytest.fixture
def cfg():
    return Config(gitlab_url="https://gitlab.example.com", projects={1: ProjectConfig(local_path="/x")})


def _by_discussion(store):
    return {i.discussion_id: i for i in store.list()}


def _drive_to_done(store, item):
    for s in (State.TRIAGED, State.PLANNED, State.IMPLEMENTING, State.VALIDATING,
              State.APPROVED, State.DELIVERED, State.DONE):
        store.transition(item, s, "test")


def test_creates_items_for_unresolved_only(fake_gl, store, cfg):
    new = collect(fake_gl, store, cfg, fake_gl.current_user())
    items = _by_discussion(store)
    assert set(items) == {"d1"}  # d2 untrusted, d3 resolved, d4 not resolvable
    assert [i.id for i in new] == [items["d1"].id]
    d1 = items["d1"]
    assert d1.state == State.NEW and d1.last_note_id == 101
    assert d1.base_sha == fake_gl.get_mr(1, 7).sha and d1.project_id == 1 and d1.mr_iid == 7


def test_ignores_bot_and_untrusted_notes(fake_gl, store, cfg):
    d4 = next(d for d in fake_gl.list_discussions(1, 7) if d.id == "d4")
    assert not d4.resolvable  # fixture: only the bot thread is non-resolvable; add a resolvable bot note
    fake_gl._find("d4").resolvable = True
    collect(fake_gl, store, cfg, fake_gl.current_user())
    assert set(_by_discussion(store)) == {"d1"}
    ignored = {e["note"]: e for e in store.audit_log() if e["kind"] == "ignored_untrusted"}
    assert set(ignored) == {102, 105}


def test_ignored_note_audited_once(fake_gl, store, cfg):
    collect(fake_gl, store, cfg, fake_gl.current_user())
    collect(fake_gl, store, cfg, fake_gl.current_user())
    assert [e["note"] for e in store.audit_log() if e["kind"] == "ignored_untrusted"] == [102]


def test_trusted_reviewer_override(fake_gl, store, cfg):
    cfg.trusted_reviewers = ["drive_by"]
    collect(fake_gl, store, cfg, fake_gl.current_user())
    assert set(_by_discussion(store)) == {"d1", "d2"}
    assert not [e for e in store.audit_log() if e["kind"] == "ignored_untrusted"]


def test_new_note_supersedes_pending(fake_gl, store, cfg):
    me = fake_gl.current_user()
    collect(fake_gl, store, cfg, me)
    old = store.find(1, 7, "d1")
    nid = fake_gl.add_note("d1", REV, "Actually, also check empty strings.")
    new = collect(fake_gl, store, cfg, me)
    assert store.get(old.id).state == State.SKIPPED
    cur = store.find(1, 7, "d1")
    assert cur.id != old.id and cur.state == State.NEW and cur.last_note_id == nid
    assert [i.id for i in new] == [cur.id]
    assert any(e["kind"] == "transition" and e["item"] == old.id and e["reason"] == "superseded"
               for e in store.audit_log())


def test_human_resolved_skips_item(fake_gl, store, cfg):
    me = fake_gl.current_user()
    collect(fake_gl, store, cfg, me)
    fake_gl.resolve(1, 7, "d1")
    assert collect(fake_gl, store, cfg, me) == []
    item = store.find(1, 7, "d1")
    assert item.state == State.SKIPPED
    assert any(e["kind"] == "transition" and e["item"] == item.id and e["reason"] == "resolved_by_human"
               for e in store.audit_log())


def test_reopened_thread_demotes(fake_gl, store, cfg):
    me = fake_gl.current_user()
    collect(fake_gl, store, cfg, me)
    done = store.find(1, 7, "d1")
    _drive_to_done(store, done)
    fake_gl.resolve(1, 7, "d1")
    collect(fake_gl, store, cfg, me)  # resolved thread with DONE item: nothing to do
    assert store.find(1, 7, "d1").state == State.DONE

    fake_gl._find("d1").resolved = False
    nid = fake_gl.add_note("d1", REV, "Still broken.")
    reopened: list = []
    new = collect(fake_gl, store, cfg, me, on_reopened=reopened.append)
    assert [i.id for i in reopened] == [done.id] and reopened[0].state == State.DONE
    cur = store.find(1, 7, "d1")
    assert cur.id != done.id and cur.state == State.NEW and cur.last_note_id == nid
    assert [i.id for i in new] == [cur.id]
    assert store.get(done.id).state == State.DONE


def test_idempotent_second_collect(fake_gl, store, cfg):
    me = fake_gl.current_user()
    collect(fake_gl, store, cfg, me)
    before = [(i.id, i.state) for i in store.list()]
    assert collect(fake_gl, store, cfg, me) == []
    assert [(i.id, i.state) for i in store.list()] == before


def test_only_own_mrs_filter(fake_gl, store, cfg):
    other = User(9, "other")
    collect(fake_gl, store, cfg, other)  # MR author is user 1, not 2
    assert store.list() == []
    cfg.only_own_mrs = False
    collect(fake_gl, store, cfg, other)
    assert {i.discussion_id for i in store.list()} == {"d1"}


def test_reopen_without_new_note_fires_once(fake_gl, store, cfg):
    me = fake_gl.current_user()
    collect(fake_gl, store, cfg, me)
    done = store.find(1, 7, "d1")
    _drive_to_done(store, done)
    fake_gl.resolve(1, 7, "d1")
    fake_gl._find("d1").resolved = False  # reviewer re-opens, no new note
    reopened: list = []
    first = collect(fake_gl, store, cfg, me, on_reopened=reopened.append)
    second = collect(fake_gl, store, cfg, me, on_reopened=reopened.append)
    assert [i.id for i in reopened] == [done.id]
    cur = store.find(1, 7, "d1")
    assert cur.id != done.id and cur.state == State.NEW and cur.last_note_id == done.last_note_id
    assert [i.id for i in first] == [cur.id] and second == []


@pytest.mark.parametrize("last_author", [User(3, "drive_by"), None])
def test_reopen_callback_fires_once_without_trusted_note(fake_gl, store, cfg, last_author):
    me = fake_gl.current_user()
    collect(fake_gl, store, cfg, me)
    done = store.find(1, 7, "d1")
    _drive_to_done(store, done)
    d = fake_gl._find("d1")
    d.notes[:] = [n for n in d.notes if n.author.id == me.id]  # drop reviewer notes
    if last_author:
        fake_gl.add_note("d1", last_author, "untrusted comment")
    reopened: list = []
    for _ in range(3):
        assert collect(fake_gl, store, cfg, me, on_reopened=reopened.append) == []
    assert [i.id for i in reopened] == [done.id]
    assert store.find(1, 7, "d1").id == done.id


def test_collector_stores_comment_text_and_author(fake_gl, tmp_path):
    from mr_agent.collector import collect
    from mr_agent.config import Config, ProjectConfig
    from mr_agent.store import Store
    store = Store(tmp_path / "s.db")
    cfg = Config(gitlab_url="https://x", projects={1: ProjectConfig(local_path="x")})
    items = collect(fake_gl, store, cfg, fake_gl.current_user())
    d1 = next(i for i in items if i.discussion_id == "d1")
    got = store.get(d1.id)
    assert (got.comment_text, got.comment_author) == ("Please handle None inputs.", "rev")


def test_owner_username_selects_mrs_for_a_bot_token(fake_gl, store, cfg):
    bot = User(9, "project_bot", bot=True)
    cfg.owner_username = "me"  # MR author is user 1 ("me"); the token's user is the bot
    assert len(collect(fake_gl, store, cfg, bot)) == 1


def test_owner_username_unknown_raises(fake_gl, store, cfg):
    import pytest
    from mr_agent.owner import OwnerNotFound
    cfg.owner_username = "nobody"
    with pytest.raises(OwnerNotFound):
        collect(fake_gl, store, cfg, User(9, "project_bot", bot=True))


# --- comment filters (cost control) ---

def _filtered(store):
    return [e for e in store.audit_log() if e["kind"] == "filtered_comment"]


def test_ignore_authors_creates_no_item(fake_gl, store, cfg):
    cfg.ignore_authors = ["rev"]
    assert collect(fake_gl, store, cfg, fake_gl.current_user()) == [] and store.list() == []
    [e] = _filtered(store)
    assert e["reason"] == "author rev is ignored"


def test_skip_patterns_match_case_insensitively_in_the_body(fake_gl, store, cfg):
    cfg.skip_patterns = ["handle none"]  # the fixture comment is "Please handle None inputs."
    assert collect(fake_gl, store, cfg, fake_gl.current_user()) == []
    assert "skip_patterns" in _filtered(store)[0]["reason"]


def test_a_filtered_comment_is_audited_once_not_every_pass(fake_gl, store, cfg):
    cfg.ignore_authors = ["rev"]
    collect(fake_gl, store, cfg, fake_gl.current_user())
    collect(fake_gl, store, cfg, fake_gl.current_user())
    assert len(_filtered(store)) == 1


def test_a_comment_that_matches_nothing_still_creates_an_item(fake_gl, store, cfg):
    cfg.ignore_authors = ["someone_else"]
    cfg.skip_patterns = ["^never$"]
    assert len(collect(fake_gl, store, cfg, fake_gl.current_user())) == 1 and _filtered(store) == []


def test_filters_apply_before_the_trust_lookup(fake_gl, store, cfg, monkeypatch):
    cfg.ignore_authors = sorted({n.author.username for d in fake_gl._discussions for n in d.notes})  # every author
    calls = []
    monkeypatch.setattr(fake_gl, "access_level", lambda *a: calls.append(a) or 0)
    assert collect(fake_gl, store, cfg, fake_gl.current_user()) == []
    assert calls == []  # not one permission lookup was spent on a filtered note


def test_a_filtered_comment_queues_a_notice_that_resolves_when_notices_are_on(fake_gl, store, cfg):
    cfg.skip_notices = True
    cfg.skip_patterns = ["handle none"]
    collect(fake_gl, store, cfg, fake_gl.current_user())
    collect(fake_gl, store, cfg, fake_gl.current_user())
    [n] = [n for n in store.notices_list() if n["discussion_id"] == "d1"]
    assert (n["kind"], n["resolve"], n["status"]) == ("filtered", True, "pending")
    assert "skip_patterns" in n["text"] and "handle none" in n["text"]


def test_no_notice_is_queued_when_notices_are_off(fake_gl, store, cfg):
    cfg.ignore_authors = ["rev"]
    collect(fake_gl, store, cfg, fake_gl.current_user())
    assert store.notices_list() == []
