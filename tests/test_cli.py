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

    async def fake_loop(ctx, once, **kw):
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

    async def fake_loop(ctx, once, **kw):
        seen.append(ctx)

    monkeypatch.setattr(cli, "run_loop", fake_loop)
    monkeypatch.setattr(cli.onboarding, "run", lambda: pytest.fail("setup must not run with --fake"))
    r = invoke("run", "--once", "--fake", str(FIXTURE), "--remote", str(repos[0]))
    assert r.exit_code == 0, r.output
    ctx = seen[0]
    assert type(ctx.gl).__name__ == "FakeGitLab" and 1 in ctx.cfg.projects
    assert ctx.cfg.projects[1].ci_required is False  # the fixture has no pipelines: the offline trial must reach DONE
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


@pytest.fixture
def stacked(make_orch):
    """Two trusted threads on one MR; both implemented, A's commit under B's."""
    from conftest import FakeRunner, fixture_data
    data = fixture_data()
    data["discussions"][1]["notes"][0]["author_id"] = 2
    appended = lambda wt: (wt / "calc.py").write_text((wt / "calc.py").read_text() + "\n# second\n")
    from conftest import write_none_fix
    o = make_orch(data=data, runner=FakeRunner(edits=[write_none_fix, appended]))
    o.run_once()
    return o, o.item("d1"), o.item("d2")


def test_reject_first_of_stack_leaves_no_old_commits_reachable(stacked):
    o, a, b = stacked
    assert (a.state, b.state) == (State.AWAITING_APPROVAL, State.AWAITING_APPROVAL) and b.base_sha == a.commit_sha
    r = invoke("reject", str(a.id))
    assert r.exit_code == 0, r.output
    assert o.wt_head() == a.base_sha
    b2 = o.store.get(b.id)
    assert b2.state == State.TRIAGED and b2.commit_sha is None and b2.base_sha == ""
    # B is planned again: a new commit lands on the clean base; the old commits must be unreachable
    (o.wt / "new.txt").write_text("x")
    subprocess.run(["git", "-C", str(o.wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(o.wt), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "new"],
                   check=True)
    for old in (a.commit_sha, b.commit_sha):
        r = subprocess.run(["git", "-C", str(o.wt), "merge-base", "--is-ancestor", old, "HEAD"])
        assert r.returncode == 1


def test_skip_and_retry_reset_the_stack_too(stacked):
    o, a, b = stacked
    assert invoke("retry", str(a.id), "--guidance", "again").exit_code == 0
    assert o.wt_head() == a.base_sha and o.store.get(b.id).state == State.TRIAGED


def test_reject_retriages_later_items_and_leaves_others(stacked):
    o, a, b = stacked
    store = o.store
    _, pushed = new_item(o.home, state=State.AWAITING_CI, kind="code_change", discussion="p", commit_sha=o.base)
    _, esc_plain = new_item(o.home, state=State.ESCALATED, kind="unclear", discussion="e2")
    _, done = new_item(o.home, state=State.DONE, discussion="c", commit_sha="e" * 40)
    r = invoke("reject", str(a.id))
    assert r.exit_code == 0, r.output
    assert store.get(a.id).state == State.REJECTED and o.wt_head() == a.base_sha
    got = store.get(b.id)
    assert (got.state, got.commit_sha, got.approved_sha, got.base_sha) == (State.TRIAGED, None, None, "")
    assert o.reasons(b.id)[-1] == "stack_reset"
    for i, st in ((pushed, State.AWAITING_CI), (esc_plain, State.ESCALATED), (done, State.DONE)):
        assert store.get(i.id).state == st
    assert store.get(pushed.id).commit_sha == o.base


def test_reject_later_item_keeps_the_earlier_one(stacked):
    o, a, b = stacked
    assert invoke("reject", str(b.id)).exit_code == 0
    assert o.wt_head() == a.commit_sha and o.store.get(a.id).state == State.AWAITING_APPROVAL


def test_skip_of_pushed_escalated_item_keeps_the_stack(stacked):
    """I1: a pushed commit is never 'discarded', whatever the item's state."""
    from mr_agent import delivery
    o, a, b = stacked
    delivery.approve(o.store, a, None, o.wt)
    o.gl.set_pipeline(a.commit_sha, "failed")
    o.run_once()
    a = o.store.get(a.id)
    assert a.state == State.ESCALATED and o.remote_head() == a.commit_sha
    assert invoke("skip", str(a.id)).exit_code == 0
    assert o.store.get(a.id).state == State.SKIPPED
    b = o.store.get(b.id)
    assert b.state == State.AWAITING_APPROVAL and o.wt_head() == b.commit_sha


def test_reply_on_code_item_drops_its_commit(ready, monkeypatch):
    orch, item = ready
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "Not changing this, it is intended.")
    r = invoke("reply", str(item.id))
    assert r.exit_code == 0, r.output
    got = orch.store.get(item.id)
    assert got.state == State.APPROVED and got.approved_sha is None and got.commit_sha is None
    assert orch.wt_head() == orch.base
    orch.run_once()  # reconciliation must not bring the dropped commit back
    assert orch.wt_head() == orch.base and orch.store.get(item.id).state == State.DONE


def test_reject_with_invalid_move_keeps_the_commit(ready):
    orch, item = ready
    item.state = State.ESCALATED
    orch.store.save(item)
    assert invoke("reject", str(item.id)).exit_code == 1
    assert orch.wt_head() == item.commit_sha


def test_reject_refuses_escalated_item(home):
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


def test_retry_refuses_pushed_items(home):
    store, item = new_item(home, state=State.AWAITING_CI, kind="code_change", commit_sha="c" * 40)
    r = invoke("retry", str(item.id), "--guidance", "x")
    assert r.exit_code == 1 and store.get(item.id).state == State.AWAITING_CI


def test_retry_on_triaged_item_still_audits(home):
    store, item = new_item(home, state=State.TRIAGED)
    assert invoke("retry", str(item.id), "--guidance", "hint").exit_code == 0
    assert any(e["kind"] == "retry" and e["item"] == item.id for e in store.audit_log())
    assert store.get(item.id).guidance == "hint"


def test_approve_refuses_empty_edited_reply(ready, monkeypatch):
    orch, item = ready
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "  \n")
    r = invoke("approve", str(item.id), "--edit-reply")
    assert r.exit_code == 1 and orch.store.get(item.id).state == State.AWAITING_APPROVAL


def test_show_redacts_token_and_strips_escapes(home, monkeypatch):
    from mr_agent.models import ValidationReport
    token = "glpat-SECRETSECRET1234567890"
    config.save(config.Config(gitlab_url="https://gl.example.com"))
    monkeypatch.setattr(cli.credentials, "get_token", lambda url: token)
    monkeypatch.setattr("mr_agent.cli_common.credentials.get_token", lambda url: token)
    store, item = new_item(home, kind="code_change")
    item.plan.summary = f"use {token} here"
    item.report = ValidationReport(True, True, False, False, "resolves", "ok", f"+key={token}\n+\x1b[2Jevil",
                                   1, ["a.py"], [])
    store.save(item)
    out = invoke("show", str(item.id)).output
    assert "SECRETSECRET" not in out and out.count("[redacted]") >= 2
    assert "\x1b" not in out and "evil" in out


def test_queue_and_audit_strip_escapes(home):
    store, item = new_item(home, state=State.ESCALATED)
    store.audit(
        "transition", {"item": item.id, "from": "A", "to": "ESCALATED", "reason": "bad\x1b[2Jreason"})
    store.audit("note", {"msg": "a\x1b[31mred"})
    assert "\x1b" not in invoke("queue").output and "\x1b" not in invoke("audit").output


def test_mutating_commands_wait_for_the_run_lock(home, monkeypatch):
    from mr_agent.lock import run_lock
    monkeypatch.setattr("mr_agent.cli_common.LOCK_TIMEOUT_S", 0.2)
    _, item = new_item(home)
    cmds = [("approve", str(item.id)), ("reply", str(item.id)), ("reject", str(item.id)),
            ("retry", str(item.id), "--guidance", "g"), ("skip", str(item.id)), ("implement", str(item.id)),
            ("trust", "promote", "rename_typo")]
    with run_lock(home):
        for c in cmds:
            r = invoke(*c, input="y\n")
            assert r.exit_code == 1 and "mid-pass" in r.output, c
    assert invoke("queue").exit_code == 0  # read-only commands never need the lock


def test_pause_and_resume_work_while_a_pass_holds_the_lock(home, monkeypatch):
    from mr_agent.lock import run_lock
    monkeypatch.setattr("mr_agent.cli_common.LOCK_TIMEOUT_S", 0.2)
    store = Store(home / "state.db")
    with run_lock(home):
        assert invoke("pause").exit_code == 0
        assert store.get_flag("paused") == "user"
        assert invoke("resume").exit_code == 0
        assert store.get_flag("paused") == ""


def test_run_refuses_when_the_agent_sandbox_is_unsupported(home, monkeypatch):
    from mr_agent.agents import poteto

    def unsupported():
        raise poteto.SandboxUnavailable("installed claude_agent_sdk lacks sandbox keys")

    config.save(config.Config(gitlab_url="https://gl.example.com",
                              projects={1: config.ProjectConfig(local_path=str(home))}))
    monkeypatch.setattr(cli, "check_sandbox_support", unsupported)
    monkeypatch.setattr(cli, "run_loop", lambda *a, **kw: pytest.fail("must not run"))
    r = invoke("run", "--once")
    assert r.exit_code == 1 and "sandbox" in r.output


# --- I4: trust demotions are visible ---

def test_approve_edited_reply_demotes_with_message(ready, monkeypatch):
    orch, item = ready
    trust._set_level(orch.store, "null_check", 2, 1.0, "trust_promote", {})
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "Edited by me")
    r = invoke("approve", str(item.id), "--edit-reply")
    assert r.exit_code == 0, r.output
    assert "trust: null_check demoted to L1 (edited)" in r.output
    assert trust.level(orch.store, "null_check") == 1


def test_reply_on_code_item_demotes_diff_rejected(ready, monkeypatch):
    orch, item = ready
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "We keep this as is.")
    r = invoke("reply", str(item.id))
    assert r.exit_code == 0, r.output
    assert "trust: null_check demoted to L1 (diff_rejected)" in r.output
    ev = orch.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert ev["approved_unchanged"] == 0


def test_reject_prints_the_demotion(ready):
    orch, item = ready
    trust._set_level(orch.store, "null_check", 2, 1.0, "trust_promote", {})
    r = invoke("reject", str(item.id))
    assert "trust: null_check demoted to L1 (rejected)" in r.output


def test_show_renders_the_commit_diff_not_the_stored_report(ready):
    orch, item = ready
    item.report.diff = "STALE-REPORT-DIFF"
    orch.store.save(item)
    out = invoke("show", str(item.id)).output
    assert "STALE-REPORT-DIFF" not in out and "calc.py" in out


def test_approve_rejects_edited_reply_with_mention(ready, monkeypatch):
    orch, item = ready
    monkeypatch.setattr(click, "edit", lambda text=None, **kw: "Thanks @bob, done")
    r = invoke("approve", str(item.id), "--edit-reply")
    assert r.exit_code == 1 and "not allowed" in r.output
    assert orch.store.get(item.id).state == State.AWAITING_APPROVAL


def test_run_notifications_are_echoed_to_the_terminal(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "notify_macos", lambda msg: None)
    cli._notify("trust: x demoted to L1 (edited)")
    assert "trust: x demoted to L1 (edited)" in capsys.readouterr().err


def test_approve_several_items_at_once(orch):
    orch.run_once()
    first = orch.item("d1")
    second = orch.store.upsert_item(1, 7, "d-extra", 999, base_sha=orch.base)
    second.state = State.AWAITING_APPROVAL
    second.plan = first.plan
    second.category, second.commit_sha = first.category, first.commit_sha
    orch.store.save(second)
    r = invoke("approve", str(first.id), str(second.id))
    assert r.exit_code == 0, r.output
    assert orch.store.get(first.id).state == State.APPROVED
    assert orch.store.get(second.id).state == State.APPROVED
    assert "Approved 2 of 2" in r.output


def test_approve_several_continues_after_a_bad_id(ready):
    orch, item = ready
    r = invoke("approve", "99", str(item.id), str(item.id))
    assert r.exit_code == 1
    assert orch.store.get(item.id).state == State.APPROVED  # the good one still went through, once
    assert "No item 99" in r.output and "Approved 1 of 2" in r.output and "Not approved: 99" in r.output


def test_approve_edit_reply_needs_a_single_item(ready):
    orch, item = ready
    r = invoke("approve", str(item.id), "98", "--edit-reply")
    assert r.exit_code == 1 and "one item at a time" in r.output
    assert orch.store.get(item.id).state == State.AWAITING_APPROVAL


# --- ui-verify ---

def _uv_config(*project_ids, with_block=True):
    config.save(config.Config(gitlab_url="https://gl.example.com", projects={
        pid: config.ProjectConfig(local_path="/x", ui_verify=config.UiVerifyConfig() if with_block else None)
        for pid in project_ids}))


def _evidence(store, item, status="ok", tip=None, summary="the badge is top-left", pngs=("1.png", "2.png"), home=None):
    tip = tip or item.commit_sha or "a" * 40
    d = (home or config.home()) / "evidence" / str(item.id) / tip
    d.mkdir(parents=True, exist_ok=True)
    for name in pngs:
        (d / name).write_bytes(b"png")
    eid = store.evidence_start(item.id, tip, "ios", 1, 1.0)
    store.evidence_finish(eid, status, str(d), summary, ["mcp__maestro__run {}"])
    return store.evidence_for_item(item.id)[0]


def _fake_verify(rows, calls):
    async def fake(store, cfg, agent_runner, home, project_id, mr_iid, **kw):
        calls.append((project_id, mr_iid, kw.get("item_ids")))
        return rows(store) if callable(rows) else rows
    return fake


def test_ui_verify_runs_and_prints_one_line_per_item(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    calls = []
    monkeypatch.setattr(cli, "verify_mr", _fake_verify(lambda s: [_evidence(s, item)], calls))
    r = invoke("ui-verify", "7")
    assert r.exit_code == 0, r.output
    assert calls == [(1, 7, None)]
    assert f"item {item.id} [ios]: ok" in r.output and "the badge is top-left" in r.output


def test_ui_verify_item_option_limits_the_run(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    calls = []
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], calls))
    invoke("ui-verify", "7", "--item", str(item.id))
    assert calls == [(1, 7, [item.id])]


def test_verify_ui_alias(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    calls = []
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], calls))
    assert invoke("verify-ui", "7").exit_code == 0 and calls == [(1, 7, None)]


def test_ui_verify_nothing_to_verify_says_so(home, monkeypatch):
    new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    r = invoke("ui-verify", "7")
    assert r.exit_code == 0 and "Nothing to verify" in r.output


def test_ui_verify_reports_a_running_verification(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    eid = store.evidence_start(item.id, "a" * 40, "ios", 777, 1.0)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify(lambda s: s.evidence_running(), []))
    r = invoke("ui-verify", "7")
    assert "already running" in r.output and "777" in r.output and eid


def test_ui_verify_exits_1_when_an_item_errored(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify(lambda s: [_evidence(s, item, status="error", summary="build failed")], []))
    r = invoke("ui-verify", "7")
    assert r.exit_code == 1 and "error" in r.output and "build failed" in r.output


def test_ui_verify_needs_project_when_several(home, monkeypatch):
    new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1, 2)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    r = invoke("ui-verify", "7")
    assert r.exit_code == 1 and "--project" in r.output and "1" in r.output and "2" in r.output
    assert invoke("ui-verify", "7", "--project", "1").exit_code == 0


def test_ui_verify_unknown_mr_is_an_error(home, monkeypatch):
    new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    r = invoke("ui-verify", "99")
    assert r.exit_code == 1 and "!99" in r.output


def test_ui_verify_without_config_points_to_setup(home):
    r = invoke("ui-verify", "7")
    assert r.exit_code == 1 and "setup" in r.output


def test_ui_verify_needs_an_mr_unless_purging(home):
    _uv_config(1)
    assert invoke("ui-verify").exit_code != 0


def test_ui_verify_does_not_take_the_run_lock(home, monkeypatch):
    from mr_agent.lock import run_lock
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    monkeypatch.setattr("mr_agent.cli_common.LOCK_TIMEOUT_S", 0.1)
    with run_lock(home, 5):
        assert invoke("ui-verify", "7").exit_code == 0


def test_ui_verify_purge_deletes_dirs_and_rows(home):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    ev = _evidence(store, item)
    stray = home / "evidence" / "999" / ("c" * 40)
    stray.mkdir(parents=True)
    outside = home / "keep-me"
    outside.mkdir()
    r = invoke("ui-verify", "--purge")
    assert r.exit_code == 0 and "Purged" in r.output
    assert not Path(ev.dir).exists() and not stray.exists() and outside.exists()
    assert store.evidence_for_item(item.id) == []


def test_show_lists_evidence_paths_and_marks_older_builds(ready):
    orch, item = ready
    _evidence(orch.store, item, tip="b" * 40, summary="an old look")
    current = _evidence(orch.store, item, summary="the badge is top-left")
    out = invoke("show", str(item.id)).output
    assert "UI evidence (ok, ios, build " + item.commit_sha[:10] in out and "the badge is top-left" in out
    assert str(Path(current.dir) / "1.png") in out and str(Path(current.dir) / "2.png") in out
    assert "(older build)" in out and "an old look" in out
    assert f'open "{current.dir}"' in out


def test_show_without_evidence_has_no_evidence_section(ready):
    orch, item = ready
    assert "UI evidence" not in invoke("show", str(item.id)).output


def test_module_entry_point_runs():
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "mr_agent", "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "ui-verify" in r.stdout


def test_ui_verify_turns_sigterm_into_an_interrupt_so_cleanup_runs(home, monkeypatch):
    import signal
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    before = signal.getsignal(signal.SIGTERM)
    try:
        invoke("ui-verify", "7")
        handler = signal.getsignal(signal.SIGTERM)
        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, before)


# --- mr-agent cost ---

def _calls(store):
    store.record_call(1, 1, 7, "plan", "sonnet", 0.40, True, tokens=40_000)
    store.record_call(1, 1, 7, "implement", "haiku", 0.20, True, tokens=20_000)
    store.record_call(2, 1, 8, "plan", "sonnet", 0.50, True, tokens=50_000)
    store.record_call(2, 1, 8, "implement", "sonnet", 0.0, False, tokens=500_000)  # capped or failed


def test_cost_summarises_by_role_model_and_item_in_tokens(home):
    store = Store(home / "state.db")
    _calls(store)
    store.add_usage(610_000)
    store.add_cost(1.1)
    config.save(config.Config(gitlab_url="https://gl.example.com"))
    r = invoke("cost")
    assert r.exit_code == 0, r.output
    out = r.output
    assert "4 agent calls" in out and "610,000 tokens" in out and "≈ $1.10" in out
    assert "plan" in out and "implement" in out and "sonnet" in out and "haiku" in out
    assert "failed or capped" in out.lower() and "500,000" in out
    assert "item 2" in out and "!8" in out  # the most expensive item first
    assert "610,000 of 5,000,000 tokens" in out  # today against the daily limit


def test_cost_with_nothing_recorded_says_so(home):
    r = invoke("cost")
    assert r.exit_code == 0 and "No agent calls" in r.output


def test_cost_days_option_limits_the_window(home):
    store = Store(home / "state.db")
    store.record_call(1, 1, 7, "plan", "sonnet", 9.0, True, now=1.0, tokens=900_000)  # long ago
    store.record_call(1, 1, 7, "plan", "sonnet", 0.3, True, tokens=30_000)
    r = invoke("cost", "--days", "1")
    assert "1 agent calls" in r.output and "30,000 tokens" in r.output and "900,000" not in r.output


def _capture_runner(monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, count_cache_reads=False):
            seen.append(count_cache_reads)

    monkeypatch.setattr(cli, "SdkRunner", Recorder)
    return seen


def test_run_builds_the_runner_with_the_cache_read_setting(home, monkeypatch):
    config.save(config.Config(gitlab_url="https://gl.example.com", limits=config.Limits(count_cache_reads=True)))
    seen = _capture_runner(monkeypatch)
    monkeypatch.setattr(cli.credentials, "get_token", lambda url: "t")
    monkeypatch.setattr(cli, "check_sandbox_support", lambda: None)

    async def no_loop(*a, **k):
        return None
    monkeypatch.setattr(cli, "run_loop", no_loop)
    invoke("run", "--once")
    assert seen == [True]


def test_ui_verify_builds_the_runner_with_the_cache_read_setting(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    config.save(config.Config(gitlab_url="https://gl.example.com", limits=config.Limits(count_cache_reads=True),
                              projects={1: config.ProjectConfig(local_path="/x")}))
    seen = _capture_runner(monkeypatch)
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    invoke("ui-verify", "7")
    assert seen == [True]


# --- skip / reject notices ---

def _notices_on(home, on=True):
    config.save(config.Config(gitlab_url="https://gl.example.com", skip_notices=on,
                              projects={1: config.ProjectConfig(local_path="/x")}))


def test_skip_queues_a_resolving_notice_with_the_users_reason(home):
    store, item = new_item(home)
    _notices_on(home)
    r = invoke("skip", str(item.id), "--note", "needs a product decision")
    assert r.exit_code == 0, r.output
    [n] = store.notices_list()
    assert (n["kind"], n["ref"], n["resolve"], n["discussion_id"], n["mr_iid"]) == ("skipped", item.id, True, "d9", 7)
    assert "needs a product decision" in n["text"]
    assert "posted" in r.output and "resolve" in r.output


def test_skip_without_a_note_uses_the_default_reason(home):
    store, item = new_item(home)
    _notices_on(home)
    invoke("skip", str(item.id))
    assert "left to a person" in store.notices_list()[0]["text"]


def test_reject_queues_a_resolving_notice(home):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _notices_on(home)
    invoke("reject", str(item.id), "--note", "conflicts with the earlier decision")
    [n] = store.notices_list()
    assert (n["kind"], n["resolve"]) == ("rejected", True) and "conflicts with the earlier decision" in n["text"]


def test_no_notice_when_the_setting_is_off(home):
    store, item = new_item(home)
    _notices_on(home, on=False)
    r = invoke("skip", str(item.id))
    assert r.exit_code == 0 and store.notices_list() == [] and "posted" not in r.output


def test_no_notice_when_there_is_no_config(home):
    store, item = new_item(home)
    assert invoke("skip", str(item.id)).exit_code == 0 and store.notices_list() == []


def test_a_note_with_a_mention_is_refused_before_anything_is_changed(home):
    store, item = new_item(home)
    _notices_on(home)
    r = invoke("skip", str(item.id), "--note", "ask @bob")
    assert r.exit_code == 1 and "mention" in r.output
    assert store.get(item.id).state == State.AWAITING_APPROVAL and store.notices_list() == []


def test_trust_listing_shows_how_many_auto_delivered_items_were_not_counted(home):
    store = Store(home / "state.db")
    for i in range(3):
        trust.record(store, i + 1, "rename_typo", True, f"mr{i}", source="auto")
    trust.record(store, 10, "rename_typo", True, "mr9")
    r = invoke("trust")
    assert r.exit_code == 0 and "AUTO" in r.output and "auto-delivered" in r.output
    line = next(l for l in r.output.splitlines() if l.startswith("rename_typo"))
    assert "3" in line.split()  # the AUTO column


# --- show: checks that did not run ---

def _show_with(home, checks_run, **kw):
    from mr_agent.models import ValidationReport
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    item.report = ValidationReport(True, True, False, False, "resolves", "ok", "DIFF", 3, ["a.py"], [],
                                   checks_run=checks_run)
    store.save(item)
    return invoke("show", str(item.id)).output


def test_show_says_checks_were_not_run(home):
    out = _show_with(home, [])
    assert "Checks: NOT RUN" in out and "build ok" not in out and "tests ok" not in out


def test_show_names_a_check_that_was_not_run(home):
    out = _show_with(home, ["lint"])
    assert "build ok" in out and "tests not run" in out


def test_show_lists_both_when_everything_ran(home):
    out = _show_with(home, ["lint", "build", "test"])
    assert "build ok, tests ok" in out


def test_show_without_checks_information_is_unchanged(home):
    out = _show_with(home, None)
    assert "build ok, tests ok" in out and "NOT RUN" not in out


def test_an_older_stored_report_without_checks_run_loads(home):
    import json
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    old = {"build_ok": True, "tests_ok": True, "flaky": False, "lint_only": False, "reviewer_verdict": "resolves",
           "reviewer_notes": "n", "diff": "d", "lines_changed": 1, "files_changed": ["a.py"], "violations": []}
    store.conn.execute("UPDATE items SET report=? WHERE id=?", (json.dumps(old), item.id))
    store.conn.commit()
    assert store.get(item.id).report.checks_run is None
    assert "build ok, tests ok" in invoke("show", str(item.id)).output


def test_skip_of_an_item_with_a_pushed_commit_does_not_say_nothing_changed(home):
    store, item = new_item(home, state=State.ESCALATED, kind="code_change", category=Category.null_check,
                           commit_sha="c" * 40)
    store.audit("push", {"item": item.id, "branch": "feature/x", "sha": "c" * 40})
    _notices_on(home)
    invoke("skip", str(item.id), "--note", "checked by hand, it is fine")
    [n] = store.notices_list()
    assert "already pushed" in n["text"] and "Nothing was changed" not in n["text"] and "checked by hand" in n["text"]


def test_skip_of_an_item_with_no_pushed_commit_keeps_the_default_wording(home):
    store, item = new_item(home)
    _notices_on(home)
    invoke("skip", str(item.id))
    assert "Nothing was changed" in store.notices_list()[0]["text"]


# --- ui-verify --platform ---

def _platform_config(*platforms):
    ios = config.PlatformTarget(app_id="vn.x.App", device="iPhone 17 Pro", build_cmd="make", app_path="b/App.app")
    android = config.PlatformTarget(app_id="vn.x.app", device="pixel_6", build_cmd="gradle", app_path="a.apk",
                                    image="system-images;android-35;google_apis;arm64-v8a")
    targets = {p: {"ios": ios, "android": android}[p] for p in platforms}
    uv = config.UiVerifyConfig(enabled=True, targets=targets)
    config.save(config.Config(gitlab_url="https://gl.example.com",
                              projects={1: config.ProjectConfig(local_path="/x", ui_verify=uv)}))


def _platform_fake(rows, seen):
    async def fake(store, cfg, agent_runner, home, project_id, mr_iid, **kw):
        seen.append(kw.get("platform"))
        return rows(store, kw.get("platform"))
    return fake


def _row(store, item, platform, status="ok"):
    eid = store.evidence_start(item.id, "a" * 40, platform, 1, 1.0)
    store.evidence_finish(eid, status, "", f"{platform} summary", [])
    return store.evidence_for_item(item.id)[0]


def test_ui_verify_runs_every_configured_platform_in_order(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _platform_config("ios", "android")
    seen = []
    monkeypatch.setattr(cli, "verify_mr", _platform_fake(lambda s, p: [_row(s, item, p)], seen))
    r = invoke("ui-verify", "7")
    assert seen == ["ios", "android"] and r.exit_code == 0, r.output
    assert f"item {item.id} [ios]: ok" in r.output and f"item {item.id} [android]: ok" in r.output


def test_platform_option_runs_only_that_platform(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _platform_config("ios", "android")
    seen = []
    monkeypatch.setattr(cli, "verify_mr", _platform_fake(lambda s, p: [_row(s, item, p)], seen))
    assert invoke("ui-verify", "7", "--platform", "android").exit_code == 0 and seen == ["android"]


def test_an_unconfigured_platform_is_an_error_listing_the_configured_ones(home, monkeypatch):
    new_item(home, kind="code_change", category=Category.null_check)
    _platform_config("ios")
    seen = []
    monkeypatch.setattr(cli, "verify_mr", _platform_fake(lambda s, p: [], seen))
    r = invoke("ui-verify", "7", "--platform", "android")
    assert r.exit_code == 1 and "android" in r.output and "ios" in r.output and seen == []


def test_exit_code_is_1_if_any_platform_failed_but_the_others_still_ran(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _platform_config("ios", "android")
    seen = []
    monkeypatch.setattr(cli, "verify_mr", _platform_fake(
        lambda s, p: [_row(s, item, p, "error" if p == "ios" else "ok")], seen))
    r = invoke("ui-verify", "7")
    assert r.exit_code == 1 and seen == ["ios", "android"]


def test_a_single_platform_project_needs_no_option(home, monkeypatch):
    store, item = new_item(home, kind="code_change", category=Category.null_check)
    _platform_config("android")
    seen = []
    monkeypatch.setattr(cli, "verify_mr", _platform_fake(lambda s, p: [_row(s, item, p)], seen))
    assert invoke("ui-verify", "7").exit_code == 0 and seen == ["android"]


def test_nothing_to_verify_message_names_the_platform(home, monkeypatch):
    new_item(home, kind="code_change", category=Category.null_check)
    _platform_config("ios", "android")
    monkeypatch.setattr(cli, "verify_mr", _platform_fake(lambda s, p: [], []))
    r = invoke("ui-verify", "7")
    assert "on ios" in r.output and "on android" in r.output


def test_show_keeps_each_platform_visible_and_names_the_one_without_evidence(ready):
    orch, item = ready
    _platform_config("ios", "android")
    _row_at = lambda platform, status: _evidence_platform(orch.store, item, platform, status)  # noqa: E731
    _row_at("ios", "ok")
    for _ in range(3):
        _row_at("android", "error")
    out = invoke("show", str(item.id)).output
    assert "ok, ios" in out and out.count("error, android") == 3


def test_show_says_when_a_configured_platform_has_no_evidence(ready):
    orch, item = ready
    _platform_config("ios", "android")
    _evidence_platform(orch.store, item, "ios", "ok")
    out = invoke("show", str(item.id)).output
    assert "ok, ios" in out and "android: no evidence for the current build" in out


def _evidence_platform(store, item, platform, status):
    eid = store.evidence_start(item.id, item.commit_sha, platform, 1, 1.0)
    store.evidence_finish(eid, status, "", f"{platform} {status}", [])


def test_approve_reply_file_marks_changed(ready, tmp_path):
    orch, item = ready
    f = tmp_path / "reply.txt"
    f.write_text("Edited from a file\n")
    r = invoke("approve", str(item.id), "--reply-file", str(f))
    assert r.exit_code == 0, r.output
    item = orch.store.get(item.id)
    assert item.state == State.APPROVED and item.reply_text.startswith("Edited from a file")


@pytest.mark.parametrize("content", ["", "   \n", "token glpat-test-token-value-0000 leaked"])
def test_approve_reply_file_refuses_empty_or_secret_text(ready, tmp_path, content, monkeypatch):
    orch, item = ready
    monkeypatch.setattr("mr_agent.cli.known_secrets", lambda: ["glpat-test-token-value-0000"])
    f = tmp_path / "reply.txt"
    f.write_text(content)
    r = invoke("approve", str(item.id), "--reply-file", str(f))
    assert r.exit_code == 1 and orch.store.get(item.id).state == State.AWAITING_APPROVAL


def test_approve_reply_file_conflicts_with_edit_reply_and_missing_file(ready, tmp_path):
    orch, item = ready
    f = tmp_path / "r.txt"
    f.write_text("x")
    assert invoke("approve", str(item.id), "--reply-file", str(f), "--edit-reply").exit_code == 1
    assert invoke("approve", str(item.id), "--reply-file", str(tmp_path / "nope.txt")).exit_code == 1
    assert orch.store.get(item.id).state == State.AWAITING_APPROVAL


def test_ui_verify_says_so_when_the_project_has_no_ui_verify_block(home, monkeypatch):
    new_item(home, kind="code_change", category=Category.null_check)
    _uv_config(1, with_block=False)                    # a project without [projects.1.ui_verify]
    monkeypatch.setattr(cli, "verify_mr", _fake_verify([], []))
    r = invoke("ui-verify", "7")
    assert r.exit_code == 1 and "not set up" in r.output and "ui_verify" in r.output and "Nothing to verify" not in r.output


def test_ui_verify_test_build_json_carries_ok_and_plain_exits_1_on_failure(home, monkeypatch):
    import json as _json
    _uv_config(1)
    results = iter([{"ok": True, "stage": "built", "sha": "a" * 40, "seconds": 1.0, "message": "Built"},
                    {"ok": False, "stage": "build", "sha": "a" * 40, "seconds": 1.0, "message": "The build failed: x"}])
    calls = []
    monkeypatch.setattr(cli, "check_build", lambda cfg, h, pid, plat: (calls.append((pid, plat)), next(results))[1])
    r = invoke("ui-verify", "--test-build", "--platform", "ios", "--json")
    assert r.exit_code == 0 and _json.loads(r.output)["ok"] is True and calls == [(1, "ios")]
    r = invoke("ui-verify", "--test-build", "--platform", "ios", "--json")
    assert r.exit_code == 0 and _json.loads(r.output)["ok"] is False and _json.loads(r.output)["stage"] == "build"
    results2 = iter([{"ok": False, "stage": "build", "sha": "a" * 40, "seconds": 1.0, "message": "The build failed: x"}])
    monkeypatch.setattr(cli, "check_build", lambda cfg, h, pid, plat: next(results2))
    assert invoke("ui-verify", "--test-build", "--platform", "ios").exit_code == 1


def test_ui_verify_test_build_is_refused_while_a_verification_runs(home, monkeypatch):
    _uv_config(1)
    monkeypatch.setattr(cli, "check_build", lambda *a: pytest.fail("must not build"))
    monkeypatch.setattr(cli.Store, "evidence_running", lambda self: [object()])
    r = invoke("ui-verify", "--test-build", "--platform", "ios")
    assert r.exit_code == 1 and "already running" in r.output


def test_reject_of_a_proposed_skip_posts_nothing_and_escalates(home):
    store, item = new_item(home, kind="skip", category=Category.skip, draft="reason")
    _notices_on(home)
    trust._set_level(store, "skip", 2, 1.0, "trust_promote", {})
    r = invoke("reject", str(item.id), "--note", "this one matters")
    assert r.exit_code == 0, r.output
    got = store.get(item.id)
    assert got.state == State.ESCALATED and got.plan.kind == "unclear"
    assert store.notices_list() == [] and trust.level(store, "skip") == 1
    r = invoke("implement", str(item.id))  # a person can still decide: implement it anyway
    assert r.exit_code == 0, r.output
    assert store.get(item.id).state == State.PLANNED
