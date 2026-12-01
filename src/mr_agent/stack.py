"""The MR worktree's commit stack (controller ruling R20): which item owns which unpushed commit.

Each code item owns one commit whose parent is its base_sha. The stack is origin/<source_branch> followed by
the live items' commits, each on top of the previous one. `reconcile_stack` is the single authority that makes the
worktree match that model at the start of every MR pass; `discard_commit` drops one item's commit for the CLI.
Commits are never rebased or dropped one by one: anything above a broken link is reset away and its items are
planned again from scratch (TRIAGED, reason "stack_reset").
"""
from __future__ import annotations

from pathlib import Path

from mr_agent import worktree as wtm
from mr_agent.models import TERMINAL, MergeRequest, State, WorkItem
from mr_agent.store import Store

PUSHED_STATES = {State.DELIVERED, State.AWAITING_CI}  # CI follow-up, reply and resolve need no worktree
UPSTREAM = "@{upstream}"


def is_pushed(store: Store, wt: Path, sha: str, upstream: str) -> bool:
    """True if sha is on the remote branch or mr-agent's audit log records pushing it."""
    if any(e["kind"] == "push" and e.get("sha") == sha for e in store.audit_log()):
        return True
    return wtm.is_ancestor(wt, sha, upstream)


def _mr_items(store: Store, project_id: int, mr_iid: int) -> list[WorkItem]:
    return [i for i in store.list() if (i.project_id, i.mr_iid) == (project_id, mr_iid)]


def _unpushed(store: Store, wt: Path, items: list[WorkItem], upstream: str) -> list[WorkItem]:
    """Non-terminal items that own a commit that was never pushed."""
    return [i for i in items if i.state not in TERMINAL | PUSHED_STATES and i.commit_sha
            and not is_pushed(store, wt, i.commit_sha, upstream)]


def _retriage(store: Store, item: WorkItem) -> None:
    item.commit_sha = item.approved_sha = None
    item.base_sha = ""
    store.transition(item, State.TRIAGED, "stack_reset")


def reconcile_stack(store: Store, mr: MergeRequest, wt: Path) -> None:
    """Make the worktree HEAD the tip of the longest valid chain origin -> live item commits.

    A link is valid when the item's commit exists, its only parent is the previous tip and its base_sha equals
    that tip. The chain is followed by these links (not by item id: a retried item may sit above a later one).
    HEAD is reset to the chain tip (dropping orphan or foreign commits) and every live item outside the chain
    goes back to TRIAGED. If upstream rewrote history (origin is not an ancestor of HEAD) nothing of the old stack
    is kept. Pushed items (DELIVERED/AWAITING_CI, or a commit on origin / in the push audit) are never touched."""
    upstream = f"origin/{mr.source_branch}"
    origin, old_head = wtm.rev_parse(wt, upstream), wtm.head(wt)
    live = _unpushed(store, wt, _mr_items(store, mr.project_id, mr.iid), upstream)
    tip, chain = origin, []
    if wtm.is_ancestor(wt, origin, old_head):
        pending = list(live)
        while nxt := next((i for i in pending
                           if i.base_sha == tip and wtm.parents(wt, i.commit_sha) == [tip]), None):
            chain.append(nxt)
            pending.remove(nxt)
            tip = nxt.commit_sha
    beyond = [i for i in live if i not in chain]
    if old_head == tip and not beyond:
        return
    wtm.reset_to(wt, tip)
    for item in beyond:
        _retriage(store, item)
    store.audit("stack_reconciled", {"project": mr.project_id, "mr": mr.iid, "old_head": old_head, "head": tip,
                                     "retriaged": [i.id for i in beyond]})


def discard_commit(store: Store, item: WorkItem, wt: Path) -> str | None:
    """Drop item's unpushed commit: reset the worktree to its base_sha and re-triage every other unpushed item
    whose commit is no longer in the history. A pushed commit is never discarded. Returns a warning or None."""
    if not item.commit_sha:
        return None
    if not wt.exists():
        return f"the worktree {wt} is missing; it will be rebuilt on the next pass."
    if is_pushed(store, wt, item.commit_sha, UPSTREAM):
        return None
    if wtm.is_ancestor(wt, item.commit_sha, "HEAD"):
        if not item.base_sha or not wtm.is_ancestor(wt, item.base_sha, "HEAD"):
            return (f"could not reset the worktree {wt} to {item.base_sha[:10] or '?'}; "
                    "check it by hand before approving other items of this MR.")
        wtm.reset_to(wt, item.base_sha)
    item.commit_sha = None
    store.save(item)
    for other in _unpushed(store, wt, _mr_items(store, item.project_id, item.mr_iid), UPSTREAM):
        if other.id != item.id and not wtm.is_ancestor(wt, other.commit_sha, "HEAD"):
            _retriage(store, other)
    return None
