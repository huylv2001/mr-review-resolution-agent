"""Skip notices (spec 2026-12-01-skip-notices-design.md): a short reason on a thread the agent did not act on.

Cases: a comment dropped by `ignore_authors`/`skip_patterns`, `mr-agent skip`, `mr-agent reject`, and an optional
suggestion or unclear comment that is escalated. Rows are queued in the `notices` table (once per thread, kind and
reference) and posted by `deliver_notices` in the scheduler pass. Texts are fixed templates plus the user's own note,
never model output, and they pass the same checks as any reply.
"""
from __future__ import annotations

from typing import Any

from mr_agent.gitlab.base import AuthError
from mr_agent.guards.diff_checks import finalize_reply, reply_violations
from mr_agent.guards.secret_scan import secret_scan

MAX_ATTEMPTS = 3


def notice_text(kind: str, detail: str = "", pushed: bool = False) -> str:
    """The signed reply for a notice of `kind`; `detail` is the rule (filtered) or the user's reason. `pushed`: the item's
    commit is already on the branch, so "nothing was changed" would be false."""
    detail = detail.strip()
    unchanged = ("The change that was already pushed stays on the branch." if pushed else "Nothing was changed.")
    if kind == "filtered":
        body = (f"Not handled by mr-agent: {detail} (a rule in its configuration). Nothing was changed. "
                "Reopen this thread if it still needs attention.")
    elif kind == "skipped":
        body = (f"Skipped by the MR author: {detail}. {unchanged}" if detail else
                f"Not handled by mr-agent: this comment was left to a person. {unchanged}")
    elif kind == "rejected":
        body = (f"The proposed change was rejected by the MR author: {detail}. {unchanged}" if detail else
                f"mr-agent's proposed change was rejected by the MR author. {unchanged}")
    elif kind == "agent_skipped":
        body = f"Skipped by mr-agent after reading the comment and the code: {detail}. Nothing was changed. Reopen this thread if you disagree."
    elif kind == "escalated":
        body = ("mr-agent did not change anything for this comment: it reads as an optional suggestion or an "
                "unclear request, so it is waiting for the MR author to decide.")
    else:
        raise ValueError(f"unknown notice kind {kind!r}")
    return finalize_reply(body)


def notice_problems(text: str, secrets: list[str]) -> list[str]:
    """Why `text` must not be posted (an @mention, a deadline promise, too long, a secret); empty if it may."""
    return reply_violations(text) + [f"secret: {v}" for v in secret_scan([text], secrets)]


def _safe_secrets(ctx: Any) -> list[str]:
    try:
        return ctx.secrets()
    except Exception:
        return []


def deliver_notices(ctx: Any, mr: Any) -> None:
    """Post the pending notices of one MR. Not while paused; at most `limits.reply_per_day` replies a day (shared with
    normal replies); only into threads that still exist and are still open; never twice."""
    cfg, store = ctx.cfg, ctx.store
    if not cfg.skip_notices or store.get_flag("paused"):
        return
    pending = store.notices_pending(mr.project_id, mr.iid)
    if not pending:
        return
    me = ctx.gl.current_user()
    discussions = {d.id: d for d in ctx.gl.list_discussions(mr.project_id, mr.iid)}
    secrets = _safe_secrets(ctx)
    for n in pending:
        d = discussions.get(n["discussion_id"])
        if d is None or d.resolved:
            store.notice_finish(n["id"], "moot", "the thread is gone or already resolved")
            continue
        if (problems := notice_problems(n["text"], secrets)):
            why = "; ".join(problems)
            store.notice_finish(n["id"], "blocked", why)
            ctx.notify(f"mr-agent: a notice for !{mr.iid} thread {n['discussion_id']} was blocked: {why}")
            continue
        try:
            if not any(note.author.id == me.id and note.body == n["text"] for note in d.notes):
                if store.count_events("reply", 86400) >= cfg.limits.reply_per_day:
                    return  # try again tomorrow; the rest wait too
                note_id = ctx.gl.reply(mr.project_id, mr.iid, n["discussion_id"], n["text"])
                store.audit("reply", {"notice": n["id"], "discussion": n["discussion_id"], "note": note_id})
            if n["resolve"]:
                ctx.gl.resolve(mr.project_id, mr.iid, n["discussion_id"])
        except AuthError:
            raise
        except Exception as e:  # GitLab hiccup: retried on the next pass, then given up once
            if store.notice_attempt(n["id"]) >= MAX_ATTEMPTS:
                store.notice_finish(n["id"], "failed", f"{type(e).__name__}: {e}"[:300])
                ctx.notify(f"mr-agent: could not post the notice on !{mr.iid} thread {n['discussion_id']}: "
                           f"{type(e).__name__}")
            continue
        store.notice_finish(n["id"], "posted")
