import subprocess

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

    def make_item(self, content="def add(a, b):\n    return (a or 0) + (b or 0)\n", message="fix: handle None"):
        (self.wt / "calc.py").write_text(content)
        sha = wtm.commit(self.wt, message)
        diff = wtm.diff_since(self.wt, self.base)[0]
        s = self.store
        item = s.upsert_item(1, 7, "d1", 101, base_sha=self.base)
        for st in (State.TRIAGED, State.PLANNED, State.IMPLEMENTING, State.VALIDATING, State.AWAITING_APPROVAL):
            s.transition(item, st, "test")
        item.plan = Plan("code_change", Category.null_check, False, "s", [], ["calc.py"], DRAFT)
        item.category = Category.null_check
        item.commit_sha = sha
        s.save(item)
        self.diff = diff
        return item

    def approve(self, reply=None):
        self.item = delivery.approve(self.store, self.item, reply, self.diff)
        return self.item

    def step(self, **kw):
        self.item = delivery.deliver_step(self.gl, self.store, self.item, self.cfg, self.wt, None,
                                          token_provider=provider, **kw)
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
    assert item.reply_hash == delivery.sha256(item.reply_text) and item.diff_hash == delivery.sha256(env.diff)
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


def test_no_pipeline_counts_as_green(env):
    env.approve()
    env.step()
    assert env.step().state == State.DONE
    assert env.store.conn.execute("SELECT ci_green_first_try FROM trust_evidence").fetchone()[0] == 1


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


def test_diff_mismatch_requires_reapproval(env):
    env.approve()
    (env.wt / "calc.py").write_text("sneaky = 1\n")  # uncommitted change after approval
    assert env.step().state == State.AWAITING_APPROVAL
    assert env.kinds("push") == []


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
    env.approve()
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
    assert argv[argv.index("push") + 1:] == [str(env.remote), "HEAD:refs/heads/feature/x"]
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


def test_cost_limit_pauses(env):
    env.approve()
    env.store.add_cost(25.0)
    assert env.step().state == State.APPROVED
    assert env.store.get_flag("paused") == "limit:usd_per_day"


def test_reply_rate_limit_pauses(env):
    env.approve()
    env.step()
    for _ in range(30):
        env.store.audit("reply", {"item": 0})
    assert env.step().state == State.AWAITING_CI
    assert env.store.get_flag("paused") == "limit:reply_per_day"
    assert env.gl.calls == []


def test_resume_after_crash_mid_delivery(env):
    env.approve()
    env.step()
    assert env.step().state == State.DONE  # no pipeline -> proceeds
    assert len(env.kinds("push")) == 1 and [c[0] for c in env.gl.calls] == ["reply", "resolve"]


def test_resume_after_crash_between_reply_and_resolve(env):
    env.approve()
    env.step()
    env.gl.reply(1, 7, "d1", env.item.reply_text)  # reply landed, process died before resolve
    env.gl.calls.clear()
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
    env2 = env
    (env2.wt / "x.txt").write_text("x\n")
    wtm.commit(env2.wt, f"fix thing {TOKEN}")
    env2.diff = wtm.diff_since(env2.wt, env2.base)[0]
    env2.approve()
    before = git(env2.remote, "rev-parse", "refs/heads/feature/x")
    out = env2.step()
    assert out.state == State.ESCALATED
    assert git(env2.remote, "rev-parse", "refs/heads/feature/x") == before
    assert all(TOKEN not in str(e) for e in env2.store.audit_log())


def test_secret_in_diff_escalates(env):
    (env.wt / "cfg.py").write_text(f"T = '{TOKEN}'\n")
    wtm.commit(env.wt, "add cfg")
    env.diff = wtm.diff_since(env.wt, env.base)[0]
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
    env.diff = wtm.diff_since(env.wt, env.base)[0]
    env.approve()
    assert env.step().state == State.ESCALATED
    assert env.kinds("push") == []
    assert any("binary file change" in e["reason"] for e in env.kinds("transition"))


@pytest.mark.parametrize("empty", ["", None])
def test_missing_token_blocks_push(env, empty):
    env.approve()
    out = delivery.deliver_step(env.gl, env.store, env.item, env.cfg, env.wt, None, token_provider=lambda: empty)
    assert out.state == State.APPROVED and env.kinds("push") == []
    assert "GitLab token missing — run mr-agent setup" in env.kinds("error")[0]["error"]
