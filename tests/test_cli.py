import subprocess
import tomllib
from pathlib import Path

import click
import pytest
from conftest import FIXTURE
from typer.testing import CliRunner

from mr_agent import cli, config, trust
from mr_agent.models import Category, Plan, State
from mr_agent.store import Store

runner = CliRunner()
UI_LABEL = "⚠ UI change — needs visual check"


def invoke(*args, input=None):
    return runner.invoke(cli.app, list(args), input=input)


def new_item(home, state=State.AWAITING_APPROVAL, kind="question", discussion="d9", mr_iid=7, commit_sha=None,
             draft="Because it is shared.", category=Category.answer_question):
    store = Store(home / "state.db")
    item = store.upsert_item(1, mr_iid, discussion, 100, base_sha="b" * 40)
    item.plan = Plan(kind, category, False, "sum", [], ["a.py"], draft)
    item.category, item.commit_sha, item.state = category, commit_sha, state
    store.save(item)
    return store, item


def test_console_script_declared():
    data = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    assert data["project"]["scripts"]["mr-agent"] == "mr_agent.cli:app"


def test_first_run_triggers_setup(home, monkeypatch):
    called = []

    def fake_setup():
        called.append("setup")
        cfg = config.Config(gitlab_url="https://gl.example.com")
        config.save(cfg)
        return cfg

    ran = []

    async def fake_loop(ctx, once):
        ran.append((ctx.cfg.gitlab_url, once))

    monkeypatch.setattr(cli.onboarding, "run", fake_setup)
    monkeypatch.setattr(cli.credentials, "get_token", lambda url: "glpat-abc")
    monkeypatch.setattr(cli, "RestGitLab", lambda url, token: object())
    monkeypatch.setattr(cli, "run_loop", fake_loop)
    r = invoke("run", "--once")
    assert r.exit_code == 0, r.output
    assert called == ["setup"] and ran == [("https://gl.example.com", True)]


def test_run_without_token_points_to_setup(home, monkeypatch):
    config.save(config.Config(gitlab_url="https://gl.example.com"))
    monkeypatch.setattr(cli.credentials, "get_token", lambda url: None)
    r = invoke("run", "--once")
    assert r.exit_code == 1 and "mr-agent setup" in r.output


def test_run_fake_builds_fake_gitlab_without_config(home, repos, monkeypatch):
    seen = []

    async def fake_loop(ctx, once):
        seen.append(ctx)

    monkeypatch.setattr(cli, "run_loop", fake_loop)
    monkeypatch.setattr(cli.onboarding, "run", lambda: pytest.fail("setup must not run with --fake"))
    r = invoke("run", "--once", "--fake", str(FIXTURE), "--remote", str(repos[0]))
    assert r.exit_code == 0, r.output
    ctx = seen[0]
    assert type(ctx.gl).__name__ == "FakeGitLab" and 1 in ctx.cfg.projects
    assert (Path(ctx.cfg.projects[1].local_path) / ".git").exists()
    assert ctx.token()  # delivery needs a non-empty (fake) token


def test_fake_requires_remote(home):
    r = invoke("run", "--once", "--fake", str(FIXTURE))
    assert r.exit_code != 0


def test_queue_shows_ui_warning(home):
    from mr_agent.models import Decision
    store, item = new_item(home, kind="code_change", category=Category.small_refactor)
    item.decision = Decision("require_approval", ["UI change - needs visual check"], ui_change=True)
    store.save(item)
    new_item(home, discussion="d10", state=State.NEW)  # not shown
    r = invoke("queue")
    assert r.exit_code == 0
    assert UI_LABEL in r.output and "AWAITING_APPROVAL" in r.output and "small_refactor" in r.output
    assert "NEW" not in r.output.replace("AWAITING", "")


def test_queue_without_ui_change_has_no_warning(home):
    new_item(home)
    assert UI_LABEL not in invoke("queue").output


def test_show_displays_everything(home):
    from mr_agent.models import Decision, ValidationReport
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    item.report = ValidationReport(True, True, False, False, "resolves", "REVIEWER-SAYS-OK", "DIFF-TEXT", 3,
                                   ["a.py"], ["VIOLATION-X"])
    item.decision = Decision("require_approval", ["POLICY-REASON"], ui_change=True)
    store.save(item)
    out = invoke("show", str(item.id)).output
    for needle in ("sum", "REVIEWER-SAYS-OK", "DIFF-TEXT", "VIOLATION-X", "POLICY-REASON", "Because it is shared.",
                   UI_LABEL, "build ok", "tests ok"):
        assert needle in out, needle


def test_show_prints_comment_stripped_of_escapes(home):
    store, item = new_item(home)
    item.comment_text = "Please fix\x1b[2J\x1b]0;pwned\x07 this\rnow\tok\nline2\x08"
    item.comment_author = "rev\x1b[31m"
    store.save(item)
    out = invoke("show", str(item.id)).output
    assert "Reviewer comment" in out and "untrusted" in out and "from rev" in out
    assert "Please fix this" in out and "now\tok" in out and "line2" in out
    assert not any(c in out for c in "\x1b\r\x07\x08") and "pwned" not in out


def test_unknown_item_is_an_error(home):
    r = invoke("show", "99")
    assert r.exit_code == 1 and "No item 99" in r.output


@pytest.fixture
def ready(orch):
    """An item awaiting approval with a real commit in a real worktree."""
    orch.run_once()
    return orch, orch.item("d1")


def test_approve_edit_reply_marks_changed(ready, monkeypatch):
    orch, item = ready
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "Edited by me")
    r = invoke("approve", str(item.id), "--edit-reply")
    assert r.exit_code == 0, r.output
    item = orch.store.get(item.id)
    assert item.state == State.APPROVED and item.approved_sha == item.commit_sha
    assert item.reply_text.startswith("Edited by me")
    ev = orch.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert ev["approved_unchanged"] == 0
    assert orch.remote_head() == orch.base and orch.gl.calls == []  # the CLI never pushes
    assert "next pass" in r.output


def test_approve_keeps_draft_is_unchanged_evidence(ready):
    orch, item = ready
    assert invoke("approve", str(item.id)).exit_code == 0
    ev = orch.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert ev["approved_unchanged"] == 1 and orch.store.get(item.id).state == State.APPROVED


def test_approve_edit_with_unsaved_editor_keeps_draft(ready, monkeypatch):
    orch, item = ready
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: None)  # editor closed without saving
    assert invoke("approve", str(item.id), "--edit-reply").exit_code == 0
    ev = orch.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert ev["approved_unchanged"] == 1


def test_approve_requires_awaiting_approval(home):
    store, item = new_item(home, state=State.ESCALATED)
    r = invoke("approve", str(item.id))
    assert r.exit_code == 1 and "AWAITING_APPROVAL" in r.output
    assert store.get(item.id).state == State.ESCALATED


def test_approve_code_item_without_worktree_fails_cleanly(home):
    store, item = new_item(home, kind="code_change", commit_sha="c" * 40)
    r = invoke("approve", str(item.id))
    assert r.exit_code == 1 and "worktree" in r.output
    assert store.get(item.id).state == State.AWAITING_APPROVAL


def test_reply_only_approval(home, monkeypatch):
    store, item = new_item(home, kind="question")
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "It is shared on purpose.")
    r = invoke("reply", str(item.id))
    assert r.exit_code == 0, r.output
    item = store.get(item.id)
    assert item.state == State.APPROVED and item.approved_sha is None
    assert item.reply_text.startswith("It is shared on purpose.")


def test_reply_on_escalated_suggestion(home, monkeypatch):
    store, item = new_item(home, state=State.ESCALATED, kind="optional_suggestion", draft="")
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "Thanks, not now.")
    r = invoke("reply", str(item.id))
    assert r.exit_code == 0, r.output
    assert store.get(item.id).state == State.APPROVED and store.get(item.id).approved_sha is None


def test_reply_empty_text_is_refused(home, monkeypatch):
    store, item = new_item(home, state=State.ESCALATED, kind="unclear", draft="")
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "   ")
    r = invoke("reply", str(item.id))
    assert r.exit_code == 1 and store.get(item.id).state == State.ESCALATED


def test_reject_drops_commit_and_demotes(ready):
    orch, item = ready
    trust._set_level(orch.store, "null_check", 2, 1.0, "trust_promote", {})
    r = invoke("reject", str(item.id), "--note", "wrong approach")
    assert r.exit_code == 0, r.output
    assert orch.store.get(item.id).state == State.REJECTED
    assert orch.wt_head() == orch.base
    assert trust.level(orch.store, "null_check") == 1
    assert any(e.get("note") == "wrong approach" for e in orch.audit("reject"))


def test_reject_rebase_conflict_escalates_later_items(home, monkeypatch):
    store, first = new_item(home, kind="code_change", commit_sha="c" * 40, discussion="a")
    _, later = new_item(home, kind="code_change", commit_sha="d" * 40, discussion="b")
    _, done = new_item(home, state=State.DONE, discussion="c", commit_sha="e" * 40)
    (home / "worktrees" / "1-7").mkdir(parents=True)
    monkeypatch.setattr(cli.wtm, "is_ancestor", lambda wt, a, b: True)
    monkeypatch.setattr(cli.wtm, "drop_commit", lambda wt, sha: False)
    r = invoke("reject", str(first.id))
    assert r.exit_code == 0, r.output
    assert store.get(first.id).state == State.REJECTED
    assert store.get(later.id).state == State.ESCALATED
    log = [e for e in store.audit_log() if e["kind"] == "transition" and e["item"] == later.id]
    assert log[-1]["reason"] == "rebase_conflict"
    assert store.get(done.id).state == State.DONE


def test_reject_success_retriages_later_stacked_items(home, monkeypatch):
    store, first = new_item(home, kind="code_change", commit_sha="c" * 40, discussion="a")
    _, later = new_item(home, kind="code_change", commit_sha="d" * 40, discussion="b")
    (home / "worktrees" / "1-7").mkdir(parents=True)
    monkeypatch.setattr(cli.wtm, "is_ancestor", lambda wt, a, b: True)
    monkeypatch.setattr(cli.wtm, "drop_commit", lambda wt, sha: True)
    assert invoke("reject", str(first.id)).exit_code == 0
    later = store.get(later.id)
    assert later.state == State.TRIAGED and later.commit_sha is None and later.approved_sha is None


def test_reject_requires_awaiting_approval(home):
    _, item = new_item(home, state=State.ESCALATED)
    assert invoke("reject", str(item.id)).exit_code == 1


def test_retry_stores_guidance_and_resets(home):
    store, item = new_item(home, state=State.ESCALATED)
    item.attempts = 2
    store.save(item)
    r = invoke("retry", str(item.id), "--guidance", "use the formatter")
    assert r.exit_code == 0, r.output
    item = store.get(item.id)
    assert (item.state, item.guidance, item.attempts) == (State.TRIAGED, "use the formatter", 0)


def test_retry_drops_unpushed_commit(ready):
    orch, item = ready
    assert invoke("retry", str(item.id), "--guidance", "again").exit_code == 0
    assert orch.wt_head() == orch.base
    item = orch.store.get(item.id)
    assert item.state == State.TRIAGED and item.commit_sha is None


def test_retry_requires_guidance(home):
    _, item = new_item(home)
    assert invoke("retry", str(item.id)).exit_code != 0


def test_skip(home):
    store, item = new_item(home)
    assert invoke("skip", str(item.id)).exit_code == 0
    assert store.get(item.id).state == State.SKIPPED


def test_skip_terminal_item_is_an_error(home):
    _, item = new_item(home, state=State.DONE)
    assert invoke("skip", str(item.id)).exit_code == 1


def test_implement_turns_suggestion_into_code_change(home):
    store, item = new_item(home, state=State.ESCALATED, kind="optional_suggestion")
    assert invoke("implement", str(item.id)).exit_code == 0
    item = store.get(item.id)
    assert item.state == State.PLANNED and item.plan.kind == "code_change" and item.plan.summary == "sum"


def test_implement_without_plan_goes_to_triaged(home):
    store, item = new_item(home, state=State.ESCALATED, kind="unclear")
    item.plan = None
    store.save(item)
    assert invoke("implement", str(item.id)).exit_code == 0
    assert store.get(item.id).state == State.TRIAGED


def test_implement_refuses_other_escalations(home):
    _, item = new_item(home, state=State.ESCALATED, kind="code_change")
    assert invoke("implement", str(item.id)).exit_code == 1


def test_pause_then_resume(home):
    store = Store(home / "state.db")
    assert invoke("pause").exit_code == 0
    assert store.get_flag("paused") == "user"
    store.set_flag("paused", "limit:usd_per_day")  # as set by a limit
    r = invoke("resume")
    assert r.exit_code == 0 and not store.get_flag("paused")
    kinds = [e["kind"] for e in store.audit_log()]
    assert kinds.count("pause") == 1 and kinds.count("resume") == 1
    assert [e for e in store.audit_log() if e["kind"] == "resume"][0]["was"] == "limit:usd_per_day"


def test_trust_table_lists_every_category(home):
    out = invoke("trust").output
    for c in Category:
        assert c.value in out
    assert "L1" in out and "consecutive approved-unchanged" in out


def test_trust_promote_refuses_when_not_eligible(home):
    r = invoke("trust", "promote", "rename_typo", input="y\n")
    assert r.exit_code == 1 and "consecutive" in r.output
    assert trust.level(Store(home / "state.db"), "rename_typo") == 1


def test_trust_promote_asks_for_confirmation(home, monkeypatch):
    monkeypatch.setattr(trust, "eligibility", lambda store, c: trust.Eligibility(True, 2))
    monkeypatch.setattr(trust, "promote", lambda store, c: 2)
    assert invoke("trust", "promote", "rename_typo", input="n\n").exit_code == 1
    r = invoke("trust", "promote", "rename_typo", input="y\n")
    assert r.exit_code == 0 and "L2" in r.output


def test_trust_promote_unknown_category(home):
    assert invoke("trust", "promote", "nope", input="y\n").exit_code == 1


def test_audit_newest_first_limit_and_redaction(home, monkeypatch):
    config.save(config.Config(gitlab_url="https://gl.example.com"))
    monkeypatch.setattr(cli.credentials, "get_token", lambda url: "glpat-SECRETSECRET1234567890")
    store = Store(home / "state.db")
    store.audit("note", {"msg": "first"})
    store.audit("error", {"msg": "token glpat-SECRETSECRET1234567890 leaked"})
    store.audit("note", {"msg": "third"})
    out = invoke("audit", "--limit", "2").output
    assert "SECRETSECRET" not in out and "[redacted]" in out
    assert "first" not in out and out.index("third") < out.index("[redacted]")
