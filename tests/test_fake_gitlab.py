import subprocess

import pytest

from mr_agent.gitlab.base import GitLabClient
from mr_agent.models import User


def test_fixture_loads_discussions(fake_gl):
    assert isinstance(fake_gl, GitLabClient)
    ds = fake_gl.list_discussions(1, 7)
    assert sum(1 for d in ds if d.resolvable and not d.resolved) == 2
    assert sum(1 for d in ds if d.resolved) == 1
    assert sum(1 for d in ds for n in d.notes if n.author.bot) == 1
    assert fake_gl.current_user().username == "me"
    assert fake_gl.access_level(1, 2) == 30
    assert fake_gl.access_level(1, 3) < 30
    assert fake_gl.list_open_mrs(fake_gl.current_user().id, [1])[0].iid == 7


def test_reply_and_resolve_recorded(fake_gl):
    d = next(d for d in fake_gl.list_discussions(1, 7) if not d.resolved)
    nid = fake_gl.reply(1, 7, d.id, "done")
    fake_gl.resolve(1, 7, d.id)
    assert ("reply", 1, 7, d.id, "done") in fake_gl.calls
    assert ("resolve", 1, 7, d.id) in fake_gl.calls
    after = next(x for x in fake_gl.list_discussions(1, 7) if x.id == d.id)
    assert after.resolved
    assert after.notes[-1].id == nid and after.notes[-1].body == "done"


def test_add_note_appends(fake_gl):
    d = fake_gl.list_discussions(1, 7)[0]
    n = len(d.notes)
    fake_gl.add_note(d.id, User(2, "rev"), "more")
    after = next(x for x in fake_gl.list_discussions(1, 7) if x.id == d.id)
    assert len(after.notes) == n + 1 and after.notes[-1].body == "more"


def test_mr_sha_tracks_remote_head_and_push_url(fake_gl, repos):
    remote, clone = repos
    old = fake_gl.get_mr(1, 7).sha
    subprocess.run(["git", "-C", str(clone), "commit", "--allow-empty", "-m", "x"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "push", "origin", "feature/x"], check=True, capture_output=True)
    assert fake_gl.get_mr(1, 7).sha != old
    assert fake_gl.push_url(1) == str(remote) and fake_gl.git_env() == {}


def test_pipeline_and_branch_info(fake_gl):
    assert fake_gl.pipeline_status(1, "abc") is None
    fake_gl.set_pipeline("abc", "success")
    assert fake_gl.pipeline_status(1, "abc") == "success"
    assert fake_gl.branch_info(1, "main") == (True, True)
    assert fake_gl.branch_info(1, "feature/x") == (False, False)


def test_list_discussions_returns_copies(fake_gl):
    fake_gl.list_discussions(1, 7)[0].resolved = True
    fake_gl.list_discussions(1, 7)[0].notes.clear()
    d = fake_gl.list_discussions(1, 7)[0]
    assert not d.resolved and d.notes


def test_wrong_mr_and_unknown_discussion_raise(fake_gl):
    for call in (
        lambda: fake_gl.get_mr(2, 7),
        lambda: fake_gl.list_discussions(1, 99),
        lambda: fake_gl.reply(1, 99, "d1", "x"),
        lambda: fake_gl.resolve(2, 7, "d1"),
    ):
        with pytest.raises(KeyError):
            call()
    with pytest.raises(KeyError, match="nope"):
        fake_gl.resolve(1, 7, "nope")
