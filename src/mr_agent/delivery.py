"""Guarded Delivery (spec §5.6, §5.13 items 2, 3, 6, 7, 8): approve -> push -> wait for CI -> reply -> resolve.

This is the only code that talks to GitLab on the user's behalf. Every step is idempotent and driven by the
item's saved state, so a crash resumes where it stopped. GitLab/git failures leave the item in its state with an
audit "error" entry (retried on the next loop); auth errors propagate.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

from mr_agent import credentials, trust, worktree as wtm
from mr_agent.config import Config
from mr_agent.gitlab.base import AuthError, GitLabClient
from mr_agent.guards.diff_checks import SIGNATURE, finalize_reply, reply_violations
from mr_agent.guards.secret_scan import added_lines, delivery_secrets, secret_scan
from mr_agent.models import MergeRequest, State, WorkItem
from mr_agent.store import InvalidTransition, Store

_FORBIDDEN_PUSH_ARGS = {"-f", "-d", "--force", "--delete", "--mirror", "--prune"}


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _mr_key(item: WorkItem) -> str:
    return f"{item.project_id}!{item.mr_iid}"


def approve(store: Store, item: WorkItem, reply_text: str | None, diff: str) -> WorkItem:
    """Record what the human approved: the final reply and the exact diff. `reply_text` None keeps the draft."""
    draft = finalize_reply(item.plan.draft_reply if item.plan else "")
    final = draft if reply_text is None else finalize_reply(reply_text)
    item.reply_text = final
    item.reply_hash = sha256(final)
    item.diff_hash = sha256(diff)
    store.transition(item, State.APPROVED, "approved")
    category = item.category or (item.plan.category if item.plan else None)
    trust.record(store, item.id, str(category or "other"), approved_unchanged=final == draft, mr_key=_mr_key(item))
    return item


def _assert_ff_only_argv(argv: list[str]) -> None:
    for a in argv:
        if a in _FORBIDDEN_PUSH_ARGS or a.startswith("--force") or a.startswith(("+", ":")):
            raise ValueError(f"refusing non fast-forward git push argument {a!r}")


def _git(wt: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=wt, check=True, capture_output=True, text=True).stdout


def _push(gl: GitLabClient, wt: Path, project_id: int, branch: str) -> None:
    argv = ["git", "-c", "core.hooksPath=/dev/null", "push", gl.push_url(project_id), f"HEAD:refs/heads/{branch}"]
    _assert_ff_only_argv(argv)
    subprocess.run(argv, cwd=wt, env={**os.environ, **gl.git_env()}, check=True, capture_output=True, text=True)


def _default_token(cfg: Config) -> Callable[[], str]:
    return lambda: credentials.get_token(cfg.gitlab_url) or ""


def _escalate(store: Store, item: WorkItem, reasons: list[str]) -> WorkItem:
    return store.transition(item, State.ESCALATED, "; ".join(reasons))


def _pause_if_over(store: Store, cfg: Config, *names: str) -> bool:
    """Set paused=limit:<name> for the first exceeded limit among `names`; True if paused."""
    lim = cfg.limits
    over = {
        "usd_per_day": lambda: store.cost_today() >= lim.usd_per_day,
        "push_per_hour": lambda: store.count_events("push", 3600) >= lim.push_per_hour,
        "reply_per_day": lambda: store.count_events("reply", 86400) >= lim.reply_per_day,
    }
    for name in names:
        if over[name]():
            store.set_flag("paused", f"limit:{name}")
            return True
    return False


def _mr_guard(gl: GitLabClient, cfg: Config, item: WorkItem, mr: MergeRequest, me_id: int) -> list[str]:
    """Reasons the MR must not be touched (spec item 8). Empty list = fine."""
    reasons = []
    protected, default = gl.branch_info(item.project_id, mr.source_branch)
    if default or protected:
        reasons.append(f"source branch {mr.source_branch!r} is {'default' if default else 'protected'}")
    if cfg.only_own_mrs and mr.author_id != me_id:
        reasons.append("MR author is not the current user")
    return reasons


def _reply_problems(item: WorkItem, secrets: list[str]) -> list[str]:
    text = item.reply_text or ""
    problems = reply_violations(text.removesuffix(SIGNATURE))
    problems += [f"reply: {v}" for v in secret_scan([text], secrets)]
    return problems


def deliver_step(gl: GitLabClient, store: Store, item: WorkItem, cfg: Config, wt: Path, now: float | None,
                 token_provider: Callable[[], str] | None = None) -> WorkItem:
    """Advance one item by one delivery step. See module docstring for the failure contract."""
    if item.state not in (State.APPROVED, State.DELIVERED, State.AWAITING_CI) or store.get_flag("paused"):
        return item
    token_provider = token_provider or _default_token(cfg)
    try:
        if item.state == State.APPROVED:
            if not token_provider():
                store.audit("error", {"item": item.id, "state": item.state.value,
                                      "error": "GitLab token missing — run mr-agent setup"})
                return item
            return _push_step(gl, store, item, cfg, wt, token_provider)
        if item.state == State.DELIVERED:
            return store.transition(item, State.AWAITING_CI, "awaiting_ci")
        return _ci_step(gl, store, item, cfg, wt, now, token_provider)
    except (AuthError, InvalidTransition):
        raise
    except Exception as e:  # GitLab/git failure: keep the state, retry on the next loop
        msg = str(getattr(e, "stderr", None) or e)
        for secret in delivery_secrets(token_provider()):
            msg = msg.replace(secret, "[redacted]")
        store.audit("error", {"item": item.id, "state": item.state.value, "error": msg[:500]})
        return item


def _push_step(gl, store, item, cfg, wt, token_provider) -> WorkItem:
    if _pause_if_over(store, cfg, "usd_per_day", "push_per_hour"):
        return item
    mr = gl.get_mr(item.project_id, item.mr_iid)
    if mr.state != "opened":
        return store.transition(item, State.SKIPPED, f"mr_{mr.state}")
    if reasons := _mr_guard(gl, cfg, item, mr, gl.current_user().id):
        return _escalate(store, item, reasons)

    head = _git(wt, "rev-parse", "HEAD").strip()
    already_pushed = mr.sha == head
    if not already_pushed and mr.sha != item.base_sha:
        return store.transition(item, State.TRIAGED, "remote_moved")

    # What is approved is what is sent (item 3): exact reply, exact diff, nothing uncommitted.
    clean = not _git(wt, "status", "--porcelain").strip()
    is_descendant = subprocess.run(["git", "merge-base", "--is-ancestor", item.base_sha, "HEAD"], cwd=wt,
                                   capture_output=True).returncode == 0
    if not (clean and is_descendant and sha256(item.reply_text or "") == item.reply_hash):
        return store.transition(item, State.AWAITING_APPROVAL, "approval_mismatch")
    diff = wtm.diff_since(wt, item.base_sha)[0]
    if sha256(diff) != item.diff_hash:
        return store.transition(item, State.AWAITING_APPROVAL, "approval_mismatch")

    secrets = delivery_secrets(token_provider())
    messages = _git(wt, "log", "--format=%B", f"{item.base_sha}..HEAD")
    problems = ["binary file change — review manually"] if "GIT binary patch" in diff else []
    problems += [f"diff: {v}" for v in secret_scan([added_lines(diff)], secrets)]
    problems += [f"commit message: {v}" for v in secret_scan([messages], secrets)]
    problems += _reply_problems(item, secrets)
    if problems:
        return _escalate(store, item, problems)

    if not already_pushed:
        _push(gl, wt, item.project_id, mr.source_branch)
        store.audit("push", {"item": item.id, "branch": mr.source_branch, "sha": head})
    item.commit_sha = head
    store.transition(item, State.DELIVERED, "pushed")
    return store.transition(item, State.AWAITING_CI, "awaiting_ci")


def _ci_step(gl, store, item, cfg, wt, now, token_provider) -> WorkItem:
    if _pause_if_over(store, cfg, "usd_per_day"):
        return item
    sha = item.commit_sha or _git(wt, "rev-parse", "HEAD").strip()
    status = gl.pipeline_status(item.project_id, sha)
    if status in ("failed", "canceled"):
        trust.mark(store, item.id, "ci_green_first_try", False)
        trust.demote(store, str(item.category or "other"), "ci_failed", now)
        return _escalate(store, item, [f"ci_failed ({status})"])
    if status not in (None, "success"):
        return item  # running / pending / anything unfinished: wait

    mr = gl.get_mr(item.project_id, item.mr_iid)
    if mr.state != "opened":
        return store.transition(item, State.SKIPPED, f"mr_{mr.state}")
    trust.mark(store, item.id, "ci_green_first_try", True)
    problems = _reply_problems(item, delivery_secrets(token_provider()))
    if sha256(item.reply_text or "") != item.reply_hash:
        problems.append("reply changed after approval")
    if problems:
        return _escalate(store, item, problems)

    me = gl.current_user()
    discussion = next((d for d in gl.list_discussions(item.project_id, item.mr_iid) if d.id == item.discussion_id), None)
    if discussion is None:
        return store.transition(item, State.SKIPPED, "discussion_gone")
    sent = any(n.author.id == me.id and (n.body == item.reply_text or sha256(n.body) == item.reply_hash)
               for n in discussion.notes)
    if not sent:
        if _pause_if_over(store, cfg, "reply_per_day"):
            return item
        note_id = gl.reply(item.project_id, item.mr_iid, item.discussion_id, item.reply_text)
        store.audit("reply", {"item": item.id, "discussion": item.discussion_id, "note": note_id})
    gl.resolve(item.project_id, item.mr_iid, item.discussion_id)
    return store.transition(item, State.DONE, "delivered")
