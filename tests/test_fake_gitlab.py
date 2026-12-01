import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from make_repo import make_repo  # noqa: E402

from mr_agent.gitlab.base import GitLabClient  # noqa: E402
from mr_agent.gitlab.fake import FakeGitLab  # noqa: E402
from mr_agent.models import User  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "sample_mr.json"


@pytest.fixture
def fake(tmp_path):
    remote, _clone = make_repo(tmp_path)
    return FakeGitLab.from_fixture(FIXTURE, remote)


def test_fixture_loads_discussions(fake):
    assert isinstance(fake, GitLabClient)
    ds = fake.list_discussions(1, 7)
    assert sum(1 for d in ds if d.resolvable and not d.resolved) == 2
    assert sum(1 for d in ds if d.resolved) == 1
    assert sum(1 for d in ds for n in d.notes if n.author.bot) == 1
    assert fake.current_user().username == "me"
    assert fake.access_level(1, 2) == 30
    assert fake.access_level(1, 3) < 30
    assert fake.list_open_mrs(fake.current_user().id, [1])[0].iid == 7


def test_reply_and_resolve_recorded(fake):
    d = next(d for d in fake.list_discussions(1, 7) if not d.resolved)
    nid = fake.reply(1, 7, d.id, "done")
    fake.resolve(1, 7, d.id)
    assert ("reply", 1, 7, d.id, "done") in fake.calls
    assert ("resolve", 1, 7, d.id) in fake.calls
    after = next(x for x in fake.list_discussions(1, 7) if x.id == d.id)
    assert after.resolved
    assert after.notes[-1].id == nid and after.notes[-1].body == "done"


def test_add_note_appends(fake):
    d = fake.list_discussions(1, 7)[0]
    n = len(d.notes)
    fake.add_note(d.id, User(2, "rev"), "more")
    after = next(x for x in fake.list_discussions(1, 7) if x.id == d.id)
    assert len(after.notes) == n + 1 and after.notes[-1].body == "more"


def test_mr_sha_tracks_remote_head_and_push_url(tmp_path):
    remote, clone = make_repo(tmp_path)
    fake = FakeGitLab.from_fixture(FIXTURE, remote)
    old = fake.get_mr(1, 7).sha
    subprocess.run(["git", "-C", str(clone), "commit", "--allow-empty", "-m", "x"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "push", "origin", "feature/x"], check=True, capture_output=True)
    assert fake.get_mr(1, 7).sha != old
    assert fake.push_url(1) == str(remote) and fake.git_env() == {}


def test_pipeline_and_branch_info(fake):
    assert fake.pipeline_status(1, "abc") is None
    fake.set_pipeline("abc", "success")
    assert fake.pipeline_status(1, "abc") == "success"
    assert fake.branch_info(1, "main") == (True, True)
    assert fake.branch_info(1, "feature/x") == (False, False)
