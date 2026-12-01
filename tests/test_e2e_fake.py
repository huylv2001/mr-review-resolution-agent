"""End to end over the real worktree, validation, policy and delivery against FakeGitLab + a bare remote."""
from conftest import NONE_FIX, FakeRunner

from mr_agent import delivery, worktree as wtm
from mr_agent.guards.diff_checks import SIGNATURE
from mr_agent.models import State


def test_full_cycle_with_approval(orch):
    orch.run_once()
    item = orch.item("d1")
    assert item.state == State.AWAITING_APPROVAL
    assert orch.runner.kinds() == ["resolve", "implement"]
    assert item.base_sha == orch.base and item.commit_sha == orch.wt_head() != orch.base
    assert (orch.wt / "calc.py").read_text() == NONE_FIX
    assert item.report.tests_ok and item.report.files_changed == ["calc.py"]
    assert orch.remote_head() == orch.base and orch.gl.calls == []  # nothing leaves before approval
    assert any("awaiting approval" in n for n in orch.notes)
    assert orch.store.find(1, 7, "d2") is None  # untrusted reviewer ignored

    delivery.approve(orch.store, item, None, orch.wt)
    orch.gl.set_pipeline(item.commit_sha, "success")
    orch.run_once()

    item = orch.item("d1")
    assert item.state == State.DONE
    assert orch.remote_head() == item.commit_sha
    replies = [c for c in orch.gl.calls if c[0] == "reply"]
    assert len(replies) == 1 and replies[0][3] == "d1" and replies[0][4].endswith(SIGNATURE)
    assert ("resolve", 1, 7, "d1") in orch.gl.calls
    assert next(d for d in orch.gl.list_discussions(1, 7) if d.id == "d1").resolved
    assert orch.runner.kinds() == ["resolve", "implement"]  # the second pass made no agent calls


def test_unclear_comment_escalates_without_gitlab_calls(make_orch):
    plan = {"kind": "unclear", "category": "other", "ui_signal": False, "summary": "?", "steps": [],
            "files": [], "draft_reply": ""}
    o = make_orch(runner=FakeRunner(plans=[plan]))
    o.run_once()
    item = o.item("d1")
    assert item.state == State.ESCALATED
    assert "plan kind: unclear" in o.reasons(item.id)[-1]
    assert o.runner.kinds() == ["resolve"]
    assert [c for c in o.gl.calls if c[0] in ("reply", "resolve")] == []
    assert o.remote_head() == o.base and o.audit("push") == []
    assert o.wt_head() == o.base and wtm.diff_since(o.wt, o.base)[1] == []
    assert any("escalated" in n for n in o.notes)
