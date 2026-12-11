"""Guarded Delivery (spec §5.6, §5.13 items 2, 3, 6, 7, 8): approve -> push -> wait for CI -> reply -> resolve.

This is the only code that talks to GitLab on the user's behalf. Every step is idempotent and driven by the
item's saved state, so a crash resumes where it stopped. GitLab/git failures leave the item in its state with an
audit "error" entry (retried on the next loop); auth errors propagate.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from mr_agent import credentials, trust, worktree as wtm
from mr_agent.config import Config
from mr_agent.gitlab.base import AuthError, GitLabClient
from mr_agent.guards.diff_checks import SIGNATURE, finalize_reply, reply_violations
from mr_agent.guards.secret_scan import MIN_SECRET_LEN, added_lines, delivery_secrets, secret_forms, secret_scan
from mr_agent.models import MergeRequest, State, WorkItem
from mr_agent.owner import owner_id
from mr_agent.store import InvalidTransition, Store

_FORBIDDEN_PUSH_ARGS = {"-f", "-d", "--force", "--delete", "--mirror", "--prune"}
_GIT = ["git", "-c", "core.fsmonitor=false"]
_PATCH_OPTS = ["--binary", "--no-renames", "--no-ext-diff", "--no-textconv"]
NO_PIPELINE_GRACE_S = 180


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _mr_key(item: WorkItem) -> str:
    return f"{item.project_id}!{item.mr_iid}"


_NO_DIFF_HASH = hashlib.sha256(b"").hexdigest()


def approve(store: Store, item: WorkItem, reply_text: str | None, wt: Path, reply_only: bool = False,
            notify: Callable[[str], None] | None = None, source: str = "human") -> WorkItem:
    """Record what the human approved: the final reply and the item's own validated commit.

    `source` is "human" for an approval by the user and "auto" for an automatic delivery (trust evidence only).

    `reply_text` None keeps the draft. The diff hash covers base_sha..approved_sha, commit to commit.
    Reply-only items (a non code_change plan, or `reply_only=True` when the user chose to just reply) approve no
    commit: approved_sha None and the empty-diff hash; delivery then only replies and resolves.
    Trust evidence: an edited reply is not "approved unchanged" and demotes the category ("edited"); replying
    instead of a planned code change rejects the diff ("diff_rejected", one demotion even if the text was edited).
    """
    draft = finalize_reply(item.plan.draft_reply if item.plan else "")
    final = draft if reply_text is None else finalize_reply(reply_text)
    # Replying instead of a planned diff rejects the diff, unless the commit is already on the branch (it was pushed and
    # then escalated, for example for lack of CI): then the user only resolves the thread by hand.
    diff_rejected = (reply_only and item.plan is not None and item.plan.kind == "code_change"
                     and _push_audited(store, item) is None)
    reply_only = reply_only or (item.plan is not None and item.plan.kind != "code_change")
    if not final.removesuffix(SIGNATURE).strip() and (reply_only or item.plan is None):
        raise ValueError("cannot approve an empty reply for a reply-only item")
    if reply_only:
        item.approved_sha, item.diff_hash = None, _NO_DIFF_HASH
    else:
        if not item.commit_sha or not _is_ancestor(wt, item.commit_sha, "HEAD"):
            raise ValueError("item has no validated commit in the worktree history")
        item.approved_sha = item.commit_sha  # the item's own commit, never HEAD (it may carry another item's)
        item.diff_hash = sha256(wtm.diff_range(wt, item.base_sha, item.approved_sha))
    item.reply_text = final
    item.reply_hash = sha256(final)
    store.transition(item, State.APPROVED, "approved")
    category = str(item.category or (item.plan.category if item.plan else None) or "other")
    edited = final != draft
    trust.record(store, item.id, category, approved_unchanged=not (edited or diff_rejected), mr_key=_mr_key(item),
                 source=source)
    if diff_rejected or edited:
        trust.demote(store, category, "diff_rejected" if diff_rejected else "edited", notify=notify)
    return item


def _assert_ff_only_argv(argv: list[str]) -> None:
    for a in argv:
        if a in _FORBIDDEN_PUSH_ARGS or a.startswith("--force") or a.startswith(("+", ":")):
            raise ValueError(f"refusing non fast-forward git push argument {a!r}")


def _git(wt: Path, *args: str) -> str:
    return subprocess.run([*_GIT, *args], cwd=wt, check=True, capture_output=True, text=True).stdout


def _is_ancestor(wt: Path, a: str, b: str) -> bool:
    return subprocess.run([*_GIT, "merge-base", "--is-ancestor", a, b], cwd=wt, capture_output=True).returncode == 0


def _push(gl: GitLabClient, wt: Path, project_id: int, branch: str, sha: str) -> None:
    """Push exactly `sha` (never HEAD) as a fast-forward of the source branch."""
    argv = [*_GIT, "-c", "core.hooksPath=/dev/null", "push", gl.push_url(project_id), f"{sha}:refs/heads/{branch}"]
    _assert_ff_only_argv(argv)
    env = {k: v for k, v in {**os.environ, **gl.git_env()}.items()
           if not (k.startswith("GIT_TRACE") or k == "GIT_CURL_VERBOSE")}
    subprocess.run(argv, cwd=wt, env=env, check=True, capture_output=True, text=True)


def _scan_commits(wt: Path, base: str, sha: str, secrets: list[str]) -> list[str]:
    """Scan every commit in base..sha: added patch lines, message, author/committer. Merges and binaries escalate."""
    problems = []
    if _git(wt, "rev-list", "--merges", f"{base}..{sha}").strip():
        problems.append("merge commit in range — review manually")
    for c in _git(wt, "rev-list", "--reverse", f"{base}..{sha}").split():
        patch = _git(wt, "show", *_PATCH_OPTS, "--format=", c)
        if "GIT binary patch" in patch:
            problems.append(f"commit {c[:8]}: binary file change — review manually")
        texts = {"diff": added_lines(patch), "message": _git(wt, "show", "-s", "--format=%B", c),
                 "author/committer": _git(wt, "show", "-s", "--format=%an%n%ae%n%cn%n%ce", c)}
        for what, text in texts.items():
            problems += [f"commit {c[:8]} {what}: {v}" for v in secret_scan([text], secrets)]
    return problems


def redact(msg: str, secrets: list[str]) -> str:
    for secret in secrets:
        forms = secret_forms(secret).values() if len(secret) >= MIN_SECRET_LEN else [secret]
        for form in forms:
            msg = msg.replace(form, "[redacted]")
    return msg


def _default_token(cfg: Config) -> Callable[[], str]:
    return lambda: credentials.get_token(cfg.gitlab_url) or ""


def _escalate(store: Store, item: WorkItem, reasons: list[str]) -> WorkItem:
    return store.transition(item, State.ESCALATED, "; ".join(reasons))


def _limit_checks(store: Store, cfg: Config) -> dict[str, Callable[[], bool]]:
    lim = cfg.limits
    return {
        "tokens_per_day": lambda: store.tokens_today() >= lim.tokens_per_day,
        "push_per_hour": lambda: store.count_events("push", 3600) >= lim.push_per_hour,
        "reply_per_day": lambda: store.count_events("reply", 86400) >= lim.reply_per_day,
    }


def _pause_if_over(store: Store, cfg: Config, *names: str) -> bool:
    """Set paused=limit:<name> for the first exceeded limit among `names`; True if paused."""
    over = _limit_checks(store, cfg)
    for name in names:
        if over[name]():
            store.set_flag("paused", f"limit:{name}")
            return True
    return False


def lift_expired_limit_pause(store: Store, cfg: Config) -> bool:
    """A pause set by a usage limit ends by itself once that limit is no longer reached (a new day, an hour later).
    A pause set by the user (`pause`) is never lifted here. True if a pause was lifted."""
    flag = store.get_flag("paused") or ""
    name = flag.removeprefix("limit:") if flag.startswith("limit:") else ""
    check = _limit_checks(store, cfg).get(name)
    if check is None or check():
        return False
    store.set_flag("paused", "")
    store.audit("resume", {"was": flag, "auto": True})
    return True


def _mr_guard(gl: GitLabClient, cfg: Config, item: WorkItem, mr: MergeRequest, me_id: int) -> list[str]:
    return mr_guard(gl, cfg, mr, me_id)


def mr_guard(gl: GitLabClient, cfg: Config, mr: MergeRequest, me_id: int) -> list[str]:
    """Reasons the MR must not be touched (spec item 8). Empty list = fine."""
    reasons = []
    protected, default = gl.branch_info(mr.project_id, mr.source_branch)
    if default or protected:
        reasons.append(f"source branch {mr.source_branch!r} is {'default' if default else 'protected'}")
    if cfg.only_own_mrs and mr.author_id != me_id:
        reasons.append("MR author is not the configured owner")
    return reasons


def _reply_problems(item: WorkItem, secrets: list[str]) -> list[str]:
    text = item.reply_text or ""
    problems = reply_violations(text.removesuffix(SIGNATURE))
    problems += [f"reply: {v}" for v in secret_scan([text], secrets)]
    return problems


def deliver_step(gl: GitLabClient, store: Store, item: WorkItem, cfg: Config, wt: Path | None, now: float | None,
                 token_provider: Callable[[], str] | None = None,
                 notify: Callable[[str], None] | None = None) -> WorkItem:
    """Advance one item by one delivery step. See module docstring for the failure contract.

    `wt` is only used to push an APPROVED code item; DELIVERED/AWAITING_CI steps accept None.
    `notify` receives trust demotion messages."""
    if item.state not in (State.APPROVED, State.DELIVERED, State.AWAITING_CI) or store.get_flag("paused"):
        return item
    token = (token_provider or _default_token(cfg))()
    secrets = delivery_secrets(token)
    try:
        if item.state == State.APPROVED:
            if not token:
                store.audit("error", {"item": item.id, "state": item.state.value,
                                      "error": "GitLab token missing — run mr-agent setup"})
                return item
            if item.approved_sha is None:
                return _reply_only_step(gl, store, item, cfg, secrets)
            if wt is None:
                raise ValueError("pushing an approved commit needs the worktree")
            return _push_step(gl, store, item, cfg, wt, secrets)
        if item.state == State.DELIVERED:
            if item.approved_sha is None:  # reply-only: DELIVERED is set only after reply and resolve, no CI
                return store.transition(item, State.DONE, "delivered")
            return store.transition(item, State.AWAITING_CI, "awaiting_ci")
        return _ci_step(gl, store, item, cfg, now, secrets, notify)
    except (AuthError, InvalidTransition):
        raise
    except Exception as e:  # GitLab/git failure: keep the state, retry on the next loop
        msg = redact(str(getattr(e, "stderr", None) or e), secrets)
        store.audit("error", {"item": item.id, "state": item.state.value, "error": msg[:500]})
        return item


def _push_audited(store: Store, item: WorkItem) -> dict | None:
    return next((e for e in reversed(store.audit_log())
                 if e["kind"] == "push" and e.get("item") == item.id and e.get("sha") == item.commit_sha), None)


def _push_step(gl, store, item, cfg, wt, secrets) -> WorkItem:
    if _pause_if_over(store, cfg, "tokens_per_day", "push_per_hour"):
        return item
    mr = gl.get_mr(item.project_id, item.mr_iid)
    if mr.state != "opened":
        return store.transition(item, State.SKIPPED, f"mr_{mr.state}")
    if mr.source_project_id != mr.project_id:
        return _escalate(store, item, ["fork MR not supported"])
    if reasons := _mr_guard(gl, cfg, item, mr, owner_id(gl, cfg)):
        return _escalate(store, item, reasons)

    sha = item.approved_sha
    already_pushed = bool(sha) and mr.sha == sha
    if not already_pushed and mr.sha != item.base_sha:
        return store.transition(item, State.TRIAGED, "remote_moved")

    # What is approved is what is sent (item 3): the exact commits, the exact reply, nothing rewritten since.
    approved_ok = (bool(sha) and _is_ancestor(wt, item.base_sha, sha) and _is_ancestor(wt, sha, "HEAD")
                   and sha256(item.reply_text or "") == item.reply_hash
                   and sha256(wtm.diff_range(wt, item.base_sha, sha)) == item.diff_hash)
    if not approved_ok:
        return store.transition(item, State.AWAITING_APPROVAL, "approval_mismatch")

    problems = _scan_commits(wt, item.base_sha, sha, secrets) + _reply_problems(item, secrets)
    if problems:
        return _escalate(store, item, problems)

    item.commit_sha = sha
    if not already_pushed:
        _push(gl, wt, item.project_id, mr.source_branch, sha)
    if _push_audited(store, item) is None:  # also covers a crash between push and its audit entry
        store.audit("push", {"item": item.id, "branch": mr.source_branch, "sha": sha, "recovered": already_pushed})
    store.transition(item, State.DELIVERED, "pushed")
    return store.transition(item, State.AWAITING_CI, "awaiting_ci")


def _ci_required(cfg: Config, project_id: int) -> bool:
    project = cfg.projects.get(project_id)
    return True if project is None else project.ci_required


NO_CI_REASON = "no CI result for the pushed commit (no pipeline ran or it was skipped); check it by hand"


def _ci_step(gl, store, item, cfg, now, secrets, notify=None) -> WorkItem:
    if _pause_if_over(store, cfg, "tokens_per_day"):
        return item
    status = gl.pipeline_status(item.project_id, item.commit_sha)
    if status in ("failed", "canceled"):
        trust.mark(store, item.id, "ci_green_first_try", False)
        trust.demote(store, str(item.category or "other"), "ci_failed", now, notify=notify)
        return _escalate(store, item, [f"ci_failed ({status})"])
    if status == "manual":
        return _escalate(store, item, ["CI needs manual action"])
    green = False
    if status is None:  # the pipeline may simply not exist yet right after the push
        pushed = _push_audited(store, item)
        if pushed is None:  # fail closed: start the grace period now instead of trusting a missing pipeline
            store.audit("push", {"item": item.id, "branch": None, "sha": item.commit_sha, "recovered": True})
            return item
        if (time.time() if now is None else now) - pushed["ts"] < NO_PIPELINE_GRACE_S:
            return item
        # still no pipeline after the grace period: there is no CI result
    elif status == "skipped":
        pass  # the jobs were skipped: no CI result either
    elif status == "success":
        green = True
    else:
        return item  # running / pending / anything unfinished: wait

    mr = gl.get_mr(item.project_id, item.mr_iid)
    if mr.state != "opened":
        return store.transition(item, State.SKIPPED, f"mr_{mr.state}")
    if green:
        trust.mark(store, item.id, "ci_green_first_try", True)
    elif _ci_required(cfg, item.project_id):
        return _escalate(store, item, [NO_CI_REASON])  # never reported as green; the evidence stays unknown (NULL)
    if (stopped := _reply_and_resolve(gl, store, item, cfg, secrets)) is not None:
        return stopped
    return store.transition(item, State.DONE, "delivered")


def _reply_only_step(gl, store, item, cfg, secrets) -> WorkItem:
    """APPROVED reply-only item: same guards as a code item, minus push and CI. APPROVED -> DELIVERED -> DONE."""
    if item.diff_hash != _NO_DIFF_HASH:  # a code approval that lost its sha must never go out as a bare reply
        return store.transition(item, State.AWAITING_APPROVAL, "approval_mismatch")
    if _pause_if_over(store, cfg, "tokens_per_day"):
        return item
    mr = gl.get_mr(item.project_id, item.mr_iid)
    if mr.state != "opened":
        return store.transition(item, State.SKIPPED, f"mr_{mr.state}")
    if reasons := _mr_guard(gl, cfg, item, mr, owner_id(gl, cfg)):
        return _escalate(store, item, reasons)
    if (stopped := _reply_and_resolve(gl, store, item, cfg, secrets)) is not None:
        return stopped
    store.transition(item, State.DELIVERED, "replied")
    return store.transition(item, State.DONE, "delivered")


def _reply_and_resolve(gl, store, item, cfg, secrets) -> WorkItem | None:
    """Post the approved reply (once) and resolve the thread. Returns the item if it stopped early, else None."""
    problems = _reply_problems(item, secrets)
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
    return None
