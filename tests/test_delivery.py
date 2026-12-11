import os
import subprocess
import time

import pytest

from mr_agent import delivery, trust, worktree as wtm
from mr_agent.config import Config, ProjectConfig
from mr_agent.gitlab.base import AuthError
from mr_agent.guards.diff_checks import SIGNATURE
from mr_agent.models import Category, Plan, State
from mr_agent.store import Store

TOKEN = "glpat-test-token-value-0000"
DRAFT = "Handled None inputs in add()."


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def provider():
    return TOKEN


class Env:
    def __init__(self, repos, fake_gl, home):
        self.remote, self.clone = repos
        self.gl = fake_gl
        self.cfg = Config(gitlab_url="https://gl.example.com", projects={1: ProjectConfig(local_path=str(self.clone))})
        self.store = Store(home / "state.db")
        mr = self.gl.get_mr(1, 7)
        self.base = mr.sha
        self.wt = wtm.ensure_worktree(self.cfg.projects[1], mr, home)
        self.item = self.make_item()

    def make_item(self, content="def add(a, b):\n    return (a or 0) + (b or 0)\n", message="fix: handle None",
                  discussion="d1", base=None, note=101):
        (self.wt / "calc.py").write_text(content)
        sha = wtm.commit(self.wt, message)
        s = self.store
        item = s.upsert_item(1, 7, discussion, note, base_sha=base or self.base)
        for st in (State.TRIAGED, State.PLANNED, State.IMPLEMENTING, State.VALIDATING, State.AWAITING_APPROVAL):
            s.transition(item, st, "test")
        item.plan = Plan("code_change", Category.null_check, False, "s", [], ["calc.py"], DRAFT)
        item.category = Category.null_check
        item.commit_sha = sha
        s.save(item)
        return item

    def bless(self):
        """Treat the current HEAD as the item's validated commit (after the test added more commits)."""
        self.item.commit_sha = git(self.wt, "rev-parse", "HEAD")
        self.store.save(self.item)

    def approve(self, reply=None):
        self.item = delivery.approve(self.store, self.item, reply, self.wt)
        return self.item

    def step(self, now=None, token=provider):
        self.item = delivery.deliver_step(self.gl, self.store, self.item, self.cfg, self.wt, now,
                                          token_provider=token)
        return self.item

    def kinds(self, kind):
        return [e for e in self.store.audit_log() if e["kind"] == kind]


@pytest.fixture
def env(repos, fake_gl, home):
    return Env(repos, fake_gl, home)


def test_approve_stores_hashes_and_trust(env):
    item = env.approve()
    assert item.state == State.APPROVED
    assert item.reply_text == DRAFT + SIGNATURE
    assert item.reply_hash == delivery.sha256(item.reply_text) and item.approved_sha == git(env.wt, "rev-parse", "HEAD")
    assert item.diff_hash == delivery.sha256(wtm.diff_range(env.wt, env.base, item.approved_sha))
    row = env.store.conn.execute("SELECT * FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert row["approved_unchanged"] == 1 and row["category"] == "null_check"


def test_approve_edited_reply_records_changed(env):
    item = env.approve("Different wording.")
    assert item.reply_text == "Different wording." + SIGNATURE
    row = env.store.conn.execute("SELECT approved_unchanged FROM trust_evidence").fetchone()
    assert row[0] == 0


def test_happy_path_push_wait_ci_reply_resolve(env):
    env.approve()
    assert env.step().state == State.AWAITING_CI
    head = git(env.wt, "rev-parse", "HEAD")
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == head
    assert len(env.kinds("push")) == 1
    env.gl.set_pipeline(head, "running")
    assert env.step().state == State.AWAITING_CI and env.gl.calls == []
    env.gl.set_pipeline(head, "success")
    assert env.step().state == State.DONE
    assert [c[0] for c in env.gl.calls] == ["reply", "resolve"]
    assert env.gl.calls[0][4] == DRAFT + SIGNATURE
    assert len(env.kinds("reply")) == 1
    row = env.store.conn.execute("SELECT ci_green_first_try FROM trust_evidence").fetchone()
    assert row[0] == 1


def _ci_evidence(env):
    return env.store.conn.execute("SELECT ci_green_first_try FROM trust_evidence WHERE item_id=?",
                                  (env.item.id,)).fetchone()[0]


def test_no_pipeline_within_the_grace_period_still_waits(env):
    env.approve()
    env.step()
    assert env.step(now=time.time() + 60).state == State.AWAITING_CI and env.gl.calls == []


def test_no_pipeline_after_the_grace_period_escalates_when_ci_is_required(env):
    env.approve()
    env.step()
    assert env.step(now=time.time() + 200).state == State.ESCALATED
    assert env.gl.calls == []  # nothing is posted: there is no CI result to stand behind
    assert any("no CI result" in e["reason"] for e in env.kinds("transition"))
    assert _ci_evidence(env) is None  # unknown, not green
    assert env.kinds("trust_demote") == []  # and not a failure either


def test_a_skipped_pipeline_escalates_when_ci_is_required(env):
    env.approve()
    env.step()
    env.gl.set_pipeline(env.item.commit_sha, "skipped")
    assert env.step().state == State.ESCALATED and env.gl.calls == []
    assert _ci_evidence(env) is None


def test_no_ci_delivers_without_claiming_green_when_ci_is_not_required(env):
    env.cfg.projects[1].ci_required = False
    env.approve()
    env.step()
    assert env.step(now=time.time() + 200).state == State.DONE
    assert [c[0] for c in env.gl.calls] == ["reply", "resolve"]
    assert _ci_evidence(env) is None


def test_a_skipped_pipeline_delivers_without_claiming_green_when_ci_is_not_required(env):
    env.cfg.projects[1].ci_required = False
    env.approve()
    env.step()
    env.gl.set_pipeline(env.item.commit_sha, "skipped")
    assert env.step().state == State.DONE and _ci_evidence(env) is None


def test_a_success_pipeline_is_the_only_green(env):
    env.approve()
    env.step()
    env.gl.set_pipeline(env.item.commit_sha, "success")
    assert env.step().state == State.DONE and _ci_evidence(env) == 1


def test_a_pipeline_that_appears_after_escalation_changes_nothing(env):
    env.approve()
    env.step()
    assert env.step(now=time.time() + 200).state == State.ESCALATED
    env.gl.set_pipeline(env.item.commit_sha, "success")  # CI finally started and passed
    assert env.step(now=time.time() + 400).state == State.ESCALATED  # the human decides; no silent green
    assert env.gl.calls == [] and _ci_evidence(env) is None


@pytest.mark.parametrize("status", ["failed", "canceled"])
def test_ci_failed_escalates_and_demotes(env, status):
    env.approve()
    env.step()
    env.gl.set_pipeline(git(env.wt, "rev-parse", "HEAD"), status)
    assert env.step().state == State.ESCALATED
    assert env.gl.calls == []
    assert env.store.conn.execute("SELECT ci_green_first_try FROM trust_evidence").fetchone()[0] == 0
    assert any(e["reason"] == "ci_failed" for e in env.kinds("trust_demote"))


def _move_remote(env, tmp_path):
    other = tmp_path / "other"
    git(tmp_path, "clone", "-b", "feature/x", str(env.remote), str(other))
    git(other, "config", "user.name", "O")
    git(other, "config", "user.email", "o@example.com")
    (other / "o.txt").write_text("o\n")
    git(other, "add", ".")
    git(other, "commit", "-m", "other")
    git(other, "push", "origin", "feature/x")


def test_remote_moved_returns_to_triaged(env, tmp_path):
    env.approve()
    _move_remote(env, tmp_path)
    before = git(env.remote, "rev-parse", "refs/heads/feature/x")
    assert env.step().state == State.TRIAGED
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == before
    assert any(e.get("reason") == "remote_moved" for e in env.kinds("transition"))


def test_hash_mismatch_requires_reapproval(env):
    env.approve()
    env.item.reply_text = "tampered" + SIGNATURE
    env.store.save(env.item)
    assert env.step().state == State.AWAITING_APPROVAL
    assert env.kinds("push") == []


def test_amend_after_approval_requires_reapproval(env):
    env.approve()
    (env.wt / "calc.py").write_text("sneaky = 1\n")
    git(env.wt, "commit", "-a", "--amend", "-m", "rewritten")
    assert env.step().state == State.AWAITING_APPROVAL
    assert env.kinds("push") == []


def test_extra_commit_after_approval_is_not_pushed(env):
    approved = env.approve().approved_sha
    (env.wt / "extra.txt").write_text("late\n")
    wtm.commit(env.wt, "late commit")
    assert env.step().state == State.AWAITING_CI
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == approved != git(env.wt, "rev-parse", "HEAD")
    assert env.item.commit_sha == approved


def test_stacked_items_push_their_own_sha(env):
    a = env.approve().approved_sha
    env.step()
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == a
    env.item = env.make_item("def add(a, b):\n    return b + a\n", "fix: second", discussion="d2", base=a, note=102)
    b = env.approve().approved_sha
    assert b != a
    assert env.step().state == State.AWAITING_CI
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == b
    assert [e["sha"] for e in env.kinds("push")] == [a, b]


def test_secret_added_then_removed_in_later_commit_escalates(env):
    (env.wt / "tmp.txt").write_text(f"t = {TOKEN}\n")
    wtm.commit(env.wt, "add tmp")
    (env.wt / "tmp.txt").unlink()
    wtm.commit(env.wt, "remove tmp")
    env.bless()
    env.approve()
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_secret_in_commit_identity_escalates(env):
    (env.wt / "i.txt").write_text("i\n")
    git(env.wt, "add", ".")
    envv = {**os.environ, "GIT_AUTHOR_NAME": TOKEN, "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": "c@example.com"}
    subprocess.run(["git", "commit", "-q", "-m", "ident"], cwd=env.wt, env=envv, check=True)
    env.bless()
    env.approve()
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_merge_commit_escalates(env):
    git(env.wt, "checkout", "-q", "-b", "side", env.base)
    (env.wt / "s.txt").write_text("s\n")
    wtm.commit(env.wt, "side")
    git(env.wt, "checkout", "-q", "mr-agent/1-7")
    git(env.wt, "merge", "--no-ff", "-m", "merge side", "side")
    env.bless()
    env.approve()
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_fork_mr_escalates(env):
    env.approve()
    env.gl._mr["source_project_id"] = 99
    assert env.step().state == State.ESCALATED
    assert any("fork MR not supported" in e["reason"] for e in env.kinds("transition"))
    assert env.kinds("push") == []


def test_pipeline_manual_escalates(env):
    env.approve()
    env.step()
    env.gl.set_pipeline(env.item.commit_sha, "manual")
    assert env.step().state == State.ESCALATED
    assert any("CI needs manual action" in e["reason"] for e in env.kinds("transition"))
    assert env.gl.calls == []


def test_recovery_path_writes_missing_push_audit(env):
    env.approve()
    git(env.wt, "push", str(env.remote), f"{env.item.approved_sha}:refs/heads/feature/x")  # pushed, then died
    assert env.kinds("push") == []
    assert env.step().state == State.AWAITING_CI
    assert len(env.kinds("push")) == 1


def test_refuses_default_or_protected_branch(env):
    env.approve()
    env.gl._mr["source_branch"] = "main"
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_refuses_protected_branch(env):
    env.approve()
    env.gl._branches[1]["feature/x"]["protected"] = True
    assert env.step().state == State.ESCALATED


def test_refuses_closed_mr(env):
    env.approve()
    env.gl._mr["state"] = "merged"
    assert env.step().state == State.SKIPPED


def test_refuses_foreign_mr_when_only_own(env):
    env.approve()
    env.gl._mr["author_id"] = 2
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_never_force_push(env, monkeypatch):
    approved = env.approve().approved_sha
    argvs = []
    real = subprocess.run

    def spy(argv, *a, **kw):
        argvs.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(delivery.subprocess, "run", spy)
    env.step()
    pushes = [a for a in argvs if "push" in a]
    assert len(pushes) == 1
    argv = pushes[0]
    assert argv[argv.index("push") + 1:] == [str(env.remote), f"{approved}:refs/heads/feature/x"]
    assert "core.hooksPath=/dev/null" in argv
    for bad in ("--force", "-f", "--force-with-lease", "--mirror", "--delete"):
        assert bad not in argv
    assert not any(a.startswith("+") for a in argv)


@pytest.mark.parametrize("bad", [["--force"], ["-f"], ["--force-with-lease=x"], ["--mirror"], ["--delete"], ["+HEAD:x"]])
def test_assert_push_argv_rejects_forbidden(bad):
    with pytest.raises(ValueError):
        delivery._assert_ff_only_argv(["git", "push", *bad])


def test_paused_blocks_delivery(env):
    env.approve()
    env.store.set_flag("paused", "manual")
    assert env.step().state == State.APPROVED
    assert env.kinds("push") == []


def test_push_rate_limit_pauses(env):
    env.approve()
    for _ in range(10):
        env.store.audit("push", {"item": 0})
    assert env.step().state == State.APPROVED
    assert env.store.get_flag("paused") == "limit:push_per_hour"
    assert len(env.kinds("push")) == 10


def test_token_limit_pauses(env):
    env.approve()
    env.store.add_usage(5_000_000)
    assert env.step().state == State.APPROVED
    assert env.store.get_flag("paused") == "limit:tokens_per_day"


def test_reply_rate_limit_pauses(env):
    env.approve()
    env.step()
    for _ in range(30):
        env.store.audit("reply", {"item": 0})
    env.gl.set_pipeline(env.item.commit_sha, "success")
    assert env.step(now=time.time() + 200).state == State.AWAITING_CI
    assert env.store.get_flag("paused") == "limit:reply_per_day"
    assert env.gl.calls == []


def test_resume_after_crash_mid_delivery(env):
    env.approve()
    env.step()
    pushed = git(env.remote, "rev-parse", "refs/heads/feature/x")
    # crash: process restarts and reloads the item from the store
    env.item = env.store.get(env.item.id)
    assert env.item.state == State.AWAITING_CI
    env.gl.set_pipeline(env.item.commit_sha, "success")
    assert env.step().state == State.DONE
    env.item = env.store.get(env.item.id)
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == pushed
    assert len(env.kinds("push")) == 1 and [c[0] for c in env.gl.calls] == ["reply", "resolve"]


def test_resume_after_crash_between_reply_and_resolve(env):
    env.approve()
    env.step()
    env.gl.reply(1, 7, "d1", env.item.reply_text)  # reply landed, process died before resolve
    env.gl.calls.clear()
    env.gl.set_pipeline(env.item.commit_sha, "success")
    assert env.step().state == State.DONE
    assert [c[0] for c in env.gl.calls] == ["resolve"]


def test_resume_after_crash_between_push_and_state_save(env):
    env.approve()
    env.step()
    env.store.conn.execute("UPDATE items SET state='APPROVED' WHERE id=?", (env.item.id,))
    env.store.conn.commit()
    env.item = env.store.get(env.item.id)
    assert env.step().state == State.AWAITING_CI
    assert len(env.kinds("push")) == 1


def test_secret_in_commit_message_escalates_without_push(env):
    (env.wt / "x.txt").write_text("x\n")
    wtm.commit(env.wt, f"fix thing {TOKEN}")
    env.bless()
    env.approve()
    before = git(env.remote, "rev-parse", "refs/heads/feature/x")
    assert env.step().state == State.ESCALATED
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == before
    assert all(TOKEN not in str(e) for e in env.store.audit_log())


def test_secret_in_diff_escalates(env):
    (env.wt / "cfg.py").write_text(f"T = '{TOKEN}'\n")
    wtm.commit(env.wt, "add cfg")
    env.bless()
    env.approve()
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_secret_in_reply_escalates(env):
    env.approve(f"Here is the token {TOKEN}")
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_reply_violation_escalates_before_push(env):
    env.approve("Thanks @reviewer, will do tomorrow.")
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []


def test_push_failure_keeps_state_and_audits_error(env, monkeypatch):
    env.approve()

    def boom(argv, *a, **kw):
        raise subprocess.CalledProcessError(1, argv, stderr=f"auth failed {TOKEN}")

    monkeypatch.setattr(delivery.subprocess, "run", boom)
    assert env.step().state == State.APPROVED
    errs = env.kinds("error")
    assert len(errs) == 1 and TOKEN not in str(errs[0])


def test_gitlab_error_keeps_state(env, monkeypatch):
    env.approve()
    env.step()

    def boom(*a):
        raise RuntimeError("HTTP 500")

    monkeypatch.setattr(env.gl, "pipeline_status", boom)
    assert env.step().state == State.AWAITING_CI
    assert len(env.kinds("error")) == 1


def test_auth_error_propagates(env, monkeypatch):
    env.approve()

    def boom(*a):
        raise AuthError("bad")

    monkeypatch.setattr(env.gl, "get_mr", boom)
    with pytest.raises(AuthError):
        env.step()


def test_binary_change_escalates(env):
    (env.wt / "blob.bin").write_bytes(bytes(range(256)))
    wtm.commit(env.wt, "add blob")
    env.bless()
    env.approve()
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []
    assert any("binary file change" in e["reason"] for e in env.kinds("transition"))


@pytest.mark.parametrize("empty", ["", None])
def test_missing_token_blocks_push(env, empty):
    env.approve()
    out = env.step(token=lambda: empty)
    assert out.state == State.APPROVED and env.kinds("push") == []
    assert "GitLab token missing — run mr-agent setup" in env.kinds("error")[0]["error"]


def test_approve_empty_reply_non_code_change_raises(env):
    env.item.plan.kind = "question"
    env.item.plan.draft_reply = ""
    with pytest.raises(ValueError):
        delivery.approve(env.store, env.item, None, env.wt)
    assert env.item.state == State.AWAITING_APPROVAL


def test_error_redacts_encoded_forms(env, monkeypatch):
    import base64
    env.approve()
    enc = base64.b64encode(TOKEN.encode()).decode()

    def boom(argv, *a, **kw):
        raise subprocess.CalledProcessError(1, argv, stderr=f"leak {enc} and {TOKEN.encode().hex()}")

    monkeypatch.setattr(delivery.subprocess, "run", boom)
    env.step()
    err = str(env.kinds("error")[0])
    assert enc not in err and TOKEN.encode().hex() not in err


def test_push_env_strips_git_trace(env, monkeypatch):
    env.approve()
    monkeypatch.setattr(env.gl, "git_env", lambda: {"GIT_TRACE": "1", "GIT_TRACE_CURL": "1",
                                                     "GIT_CURL_VERBOSE": "1", "KEEP": "1"})
    seen = {}
    real = subprocess.run

    def spy(argv, *a, **kw):
        if "push" in argv:
            seen.update(kw["env"])
        return real(argv, *a, **kw)

    monkeypatch.setattr(delivery.subprocess, "run", spy)
    env.step()
    assert seen.get("KEEP") == "1" and not any(k.startswith("GIT_TRACE") or k == "GIT_CURL_VERBOSE" for k in seen)


def test_git_calls_disable_fsmonitor(env, monkeypatch):
    env.approve()
    argvs = []
    real = subprocess.run
    monkeypatch.setattr(delivery.subprocess, "run", lambda argv, *a, **kw: (
        argvs.append(list(argv)) if kw.get("cwd") else None, real(argv, *a, **kw))[1])
    env.step()
    assert argvs and all("core.fsmonitor=false" in a for a in argvs)


def test_approve_binds_to_item_commit_not_head(env):
    own = env.item.commit_sha
    (env.wt / "other.txt").write_text("someone else's stacked commit\n")
    wtm.commit(env.wt, "other item")
    item = env.approve()
    assert item.approved_sha == own != git(env.wt, "rev-parse", "HEAD")
    assert env.step().state == State.AWAITING_CI
    assert git(env.remote, "rev-parse", "refs/heads/feature/x") == own


def test_approve_requires_commit_sha(env):
    env.item.commit_sha = None
    with pytest.raises(ValueError):
        delivery.approve(env.store, env.item, None, env.wt)
    assert env.item.state == State.AWAITING_APPROVAL


def test_approve_rejects_commit_not_in_head_history(env):
    git(env.wt, "checkout", "-q", "-b", "side", env.base)
    (env.wt / "s.txt").write_text("s\n")
    stray = wtm.commit(env.wt, "stray")
    git(env.wt, "checkout", "-q", "mr-agent/1-7")
    env.item.commit_sha = stray
    with pytest.raises(ValueError):
        delivery.approve(env.store, env.item, None, env.wt)
    assert env.item.state == State.AWAITING_APPROVAL


def test_no_pipeline_without_push_audit_fails_closed(env):
    env.approve()
    env.store.transition(env.item, State.DELIVERED, "x")
    env.store.transition(env.item, State.AWAITING_CI, "x")  # no push audit exists
    assert env.step(now=time.time() + 10_000).state == State.AWAITING_CI
    assert env.gl.calls == []
    assert [e["recovered"] for e in env.kinds("push")] == [True]
    # the grace period restarted at the recovered push audit; once it is over there is still no pipeline: no CI result
    assert env.step(now=time.time() + 200).state == State.ESCALATED


def test_error_redacts_short_secret_literal(env, monkeypatch):
    env.approve()

    def boom(argv, *a, **kw):
        raise subprocess.CalledProcessError(1, argv, stderr="bad credentials abc12")

    monkeypatch.setattr(delivery.subprocess, "run", boom)
    env.step(token=lambda: "abc12")
    assert "abc12" not in str(env.kinds("error")[0])


# --- reply-only items (question, or the user chose to just reply): no commit, no push, no CI ---

def make_question(env):
    git(env.wt, "reset", "-q", "--hard", env.base)
    env.item.plan.kind, env.item.plan.category = "question", Category.answer_question
    env.item.commit_sha = None
    env.store.save(env.item)


def test_reply_only_approve_binds_no_commit(env):
    make_question(env)
    item = env.approve()
    assert item.state == State.APPROVED and item.approved_sha is None
    assert item.diff_hash == delivery.sha256("") and item.reply_text == DRAFT + SIGNATURE


def test_reply_only_delivers_reply_and_resolve_without_push(env):
    make_question(env)
    env.approve()
    assert env.step().state == State.DONE
    assert [c[0] for c in env.gl.calls] == ["reply", "resolve"]
    assert env.kinds("push") == [] and git(env.remote, "rev-parse", "refs/heads/feature/x") == env.base
    assert [e["to"] for e in env.kinds("transition") if e["item"] == env.item.id][-2:] == ["DELIVERED", "DONE"]


def test_reply_only_by_user_choice_for_code_change(env):
    env.item.commit_sha = None
    item = delivery.approve(env.store, env.item, "Will not change this, see the design doc.", env.wt,
                            reply_only=True)
    assert item.approved_sha is None
    assert env.step().state == State.DONE and env.kinds("push") == []


def test_reply_only_empty_reply_raises(env):
    with pytest.raises(ValueError):
        delivery.approve(env.store, env.item, "  ", env.wt, reply_only=True)


def test_reply_only_respects_pause_and_reply_limit(env):
    make_question(env)
    env.approve()
    env.store.set_flag("paused", "manual")
    assert env.step().state == State.APPROVED
    env.store.conn.execute("DELETE FROM flags")
    for _ in range(30):
        env.store.audit("reply", {"item": 0})
    assert env.step().state == State.APPROVED
    assert env.store.get_flag("paused") == "limit:reply_per_day" and env.gl.calls == []


def test_reply_only_reply_violation_escalates(env):
    make_question(env)
    env.approve("ping @someone")
    assert env.step().state == State.ESCALATED and env.gl.calls == []


def test_reply_only_secret_in_reply_escalates(env):
    make_question(env)
    env.approve(f"use {TOKEN}")
    assert env.step().state == State.ESCALATED and env.gl.calls == []


def test_approved_without_sha_but_with_diff_requires_reapproval(env):
    env.approve()
    env.item.approved_sha = None  # a code approval must never be delivered as reply-only
    env.store.save(env.item)
    assert env.step().state == State.AWAITING_APPROVAL and env.gl.calls == []


def test_push_without_worktree_keeps_state_and_audits(env):
    env.approve()
    env.item = delivery.deliver_step(env.gl, env.store, env.item, env.cfg, None, None, token_provider=provider)
    assert env.item.state == State.APPROVED and env.kinds("push") == []
    assert "needs the worktree" in env.kinds("error")[0]["error"]


def test_ci_step_works_without_worktree(env):
    env.approve()
    env.step()
    env.gl.set_pipeline(env.item.approved_sha, "success")
    env.item = delivery.deliver_step(env.gl, env.store, env.item, env.cfg, None, None, token_provider=provider)
    assert env.item.state == State.DONE


def test_reply_only_resumed_in_delivered_goes_done_without_ci(env):
    make_question(env)
    env.approve()
    env.item.state = State.DELIVERED  # crash between the DELIVERED and DONE transitions
    env.store.save(env.item)
    assert env.step().state == State.DONE
    assert env.gl.calls == [] and env.kinds("push") == []
    row = env.store.conn.execute("SELECT ci_green_first_try FROM trust_evidence WHERE item_id=?",
                                 (env.item.id,)).fetchone()
    assert row["ci_green_first_try"] is None


# --- I4: trust evidence ---

def _demotes(env, reason):
    return [e for e in env.kinds("trust_demote") if e["reason"] == reason]


def test_edited_reply_demotes_and_notifies(env):
    trust._set_level(env.store, "null_check", 2, 1.0, "test", {})
    seen = []
    delivery.approve(env.store, env.item, "Different wording.", env.wt, notify=seen.append)
    assert len(_demotes(env, "edited")) == 1 and trust.level(env.store, "null_check") == 1
    assert seen == ["trust: null_check demoted to L1 (edited)"]


def test_unchanged_approval_does_not_demote(env):
    env.approve()
    assert env.kinds("trust_demote") == []


def test_reply_only_on_code_item_is_a_rejected_diff(env):
    trust._set_level(env.store, "null_check", 3, 1.0, "test", {})
    seen = []
    item = delivery.approve(env.store, env.item, None, env.wt, reply_only=True, notify=seen.append)
    row = env.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?",
                                 (item.id,)).fetchone()
    assert row[0] == 0
    assert len(_demotes(env, "diff_rejected")) == 1 and len(env.kinds("trust_demote")) == 1
    assert seen == ["trust: null_check demoted to L2 (diff_rejected)"]


def test_ci_failed_demotion_is_notified(env):
    env.approve()
    env.step()
    env.gl.set_pipeline(git(env.wt, "rev-parse", "HEAD"), "failed")
    seen = []
    env.item = delivery.deliver_step(env.gl, env.store, env.item, env.cfg, env.wt, None,
                                     token_provider=provider, notify=seen.append)
    assert seen == ["trust: null_check demoted to L1 (ci_failed)"]


def test_reply_only_items_write_no_ci_evidence(env):
    make_question(env)
    env.approve()
    assert env.step().state == State.DONE
    row = env.store.conn.execute("SELECT ci_green_first_try FROM trust_evidence WHERE item_id=?",
                                 (env.item.id,)).fetchone()
    assert row[0] is None  # a reply has no CI: not evidence of a green pipeline



# --- trust evidence source ---

def _source(env):
    return env.store.conn.execute("SELECT source FROM trust_evidence WHERE item_id=?", (env.item.id,)).fetchone()[0]


def test_approve_records_a_human_source_by_default(env):
    env.approve()
    assert _source(env) == "human"


def test_approve_can_record_an_automatic_source(env):
    env.item = delivery.approve(env.store, env.item, None, env.wt, source="auto")
    assert _source(env) == "auto"


# --- a pushed item that was escalated for lack of CI ---

def test_replying_to_an_escalated_pushed_item_is_not_a_rejected_diff(env):
    env.approve()
    env.step()
    assert env.step(now=time.time() + 200).state == State.ESCALATED  # pushed, but no CI result
    for to in (State.TRIAGED, State.PLANNED, State.IMPLEMENTING, State.VALIDATING, State.AWAITING_APPROVAL):
        env.store.transition(env.item, to, "test: what `mr-agent reply` does")
    item = delivery.approve(env.store, env.item, None, env.wt, reply_only=True)
    assert item.state == State.APPROVED
    row = env.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert row[0] == 1  # the commit was accepted (it is on the branch): not "the diff was rejected"
    assert env.kinds("trust_demote") == [] or all(e["reason"] != "diff_rejected" for e in env.kinds("trust_demote"))


def test_replying_instead_of_an_unpushed_diff_is_still_a_rejection(env):
    item = delivery.approve(env.store, env.item, None, env.wt, reply_only=True)
    row = env.store.conn.execute("SELECT approved_unchanged FROM trust_evidence WHERE item_id=?", (item.id,)).fetchone()
    assert row[0] == 0 and any(e["reason"] == "diff_rejected" for e in env.kinds("trust_demote"))


def test_token_limit_pause_lifts_on_a_new_day(env):
    from mr_agent.delivery import lift_expired_limit_pause
    env.store.add_usage(5_000_000, day="2000-01-01")           # yesterday's spend: not today's
    env.store.set_flag("paused", "limit:tokens_per_day")
    assert lift_expired_limit_pause(env.store, env.cfg) is True
    assert env.store.get_flag("paused") == ""
    assert [e for e in env.store.audit_log() if e["kind"] == "resume"][-1]["auto"] is True


def test_limit_pause_stays_while_limit_is_still_reached(env):
    from mr_agent.delivery import lift_expired_limit_pause
    env.store.add_usage(5_000_000)
    env.store.set_flag("paused", "limit:tokens_per_day")
    assert lift_expired_limit_pause(env.store, env.cfg) is False
    assert env.store.get_flag("paused") == "limit:tokens_per_day"


def test_user_pause_is_never_lifted_automatically(env):
    from mr_agent.delivery import lift_expired_limit_pause
    env.store.set_flag("paused", "user")
    assert lift_expired_limit_pause(env.store, env.cfg) is False
    assert env.store.get_flag("paused") == "user"
